"""
類案判決參考平台的 API 伺服器。

    uvicorn backend.main:app --reload            # 在 repo 根目錄執行；文件在 http://127.0.0.1:8000/docs

所有路徑都在 /api 底下。刑事模型、LLM 追問、段落功能標註還沒完成的部分先回傳示例資料或規則式的結果，
回應裡的 mock、source、labeler 會說明是哪一種，前端據此標示「示例資料」。
"""
import logging
import re
from typing import Optional

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from backend import followup, llm, schemas
from backend.civil_service import CivilService
from backend.criminal_service import CriminalService
from backend.llm.limits import UsageLimiter
from backend.llm.tasks import followup_questions, rewrite_claim
from backend.live_reasoning import LiveReasoning, live_dir_for, share_limits
from backend.quality import looks_like_dispute
from backend.settings import Settings
from retrieval.masking import TAGS, mask


logger = logging.getLogger(__name__)


def client_ip(request: Request) -> str:
    """nginx 會設定 X-Real-IP。後端只在 Docker 內網，外面的人碰不到，所以可以相信這個標頭。"""
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


_DEVICE_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def client_key(request: Request) -> str:
    """計次用的使用者代號。公開試用時大家掃 QR code 從手機連進來：
    - 同一個 Wi-Fi 的手機對外常常是同一個 IP；經過 Cloudflare Tunnel 時，nginx 看到的 IP 全都是通道本身
    所以優先用前端存在瀏覽器裡的裝置代號（X-Device-Id），其次是 Cloudflare 轉來的真實 IP，最後才是 X-Real-IP。
    裝置代號可以被偽造，所以另外有全站每天的上限與花費上限擋著（backend/live_reasoning.py）。"""
    device = request.headers.get("x-device-id", "")
    if _DEVICE_RE.match(device):
        return f"device:{device}"
    return request.headers.get("cf-connecting-ip") or client_ip(request)


def create_app(settings: Optional[Settings] = None, live_client=None) -> FastAPI:
    """live_client：測試用的假 Claude client（當場標註）；None 時有 ANTHROPIC_API_KEY 就用真的。"""
    settings = settings or Settings.from_env()
    civil = CivilService(settings.artifacts_dir, force_mock=settings.mode == "mock")
    criminal = CriminalService(settings.artifacts_dir, force_mock=settings.mode == "mock")       # 罪名、法條、刑度、相似判決
    llm_client = llm.create_client(settings.llm_provider, settings.llm_model, settings.llm_api_key)
    llm_limit = UsageLimiter(settings.llm_per_ip_hour, settings.llm_per_day)
    services = {"civil": civil, "criminal": criminal}
    if settings.live_reasoning:
        for domain, service in services.items():
            if service.mock:
                continue
            service.live = LiveReasoning(live_dir_for(settings.live_dir, domain), service.db_path, domain=domain,
                                         runs=settings.live_runs, per_day=settings.live_per_day,
                                         per_device_hour=settings.live_per_user_hour,
                                         usd_per_day=settings.live_usd_per_day, client=live_client)
            if not service.live.enabled:
                name = "民事" if domain == "civil" else "刑事"
                logger.warning("JD_LIVE_REASONING 開了，但沒有 ANTHROPIC_API_KEY 或%s檢索庫，%s的當場標註不會啟用", name, name)
        if civil.live is not None and criminal.live is not None:
            share_limits(civil.live, criminal.live)     # 手機、全站、花費的上限民刑合計
    app = FastAPI(title="類案判決參考平台 API", version="0.1.0",
                  description="刑事及民事類案判決參考平台。結果是「類似案件如果打到判決」的統計參考，不是法律意見。")
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-Device-Id"])
    api = APIRouter(prefix="/api")

    @api.get("/health", response_model=schemas.Health)
    def health():
        return {"status": "ok", "civil": "mock" if civil.mock else "model", "criminal": "mock" if criminal.mock else "model",
                "criminal_sentence": None if criminal.mock else ("electra" if criminal.term.available else "svm"),
                "followup": "llm" if llm_client else "rules", "model": None if civil.mock else civil.meta["name"],
                "amount": civil.amount_source, "defense": civil.defense_source,
                "defense_search": civil.defense_index is not None}

    @api.get("/meta/options", response_model=schemas.Options)
    def options():
        """問卷的選項：糾紛類型（案由中類，依大類分組）、法院、證據。"""
        return civil.options()

    @api.post("/intake/mask", response_model=schemas.MaskResponse)
    def mask_text(req: schemas.MaskRequest):
        """遮掉身分證字號、電話、電子郵件、地址、車牌，以及使用者指定的名字。送到任何外部服務之前都要先經過這裡。"""
        text, spans = mask(req.text, req.names)
        return {"masked_text": text,
                "spans": [{"start": s.start, "end": s.end, "kind": s.kind, "label": TAGS[s.kind]} for s in spans]}

    @api.post("/intake/followup", response_model=schemas.FollowupResponse)
    def ask_followup(req: schemas.FollowupRequest, request: Request):
        """
        追問描述裡缺少的事實。預設用固定題庫，文字不離開伺服器。
        只有 allow_llm（使用者加好姓名、同意之後自己按按鈕）才傳給 LLM；失敗或內容不像法律糾紛時退回固定題庫。
        """
        available = llm_client is not None
        fallback = None
        if req.allow_llm and available and not looks_like_dispute(req.text):
            fallback = "not_dispute"
        elif req.allow_llm and available and not llm_limit.allow(client_key(request)):
            fallback = "limited"
        elif req.allow_llm and available:
            try:
                return {"questions": followup_questions(llm_client, req.case_type, req.mid, req.text, role=req.role),
                        "source": "llm",
                        "llm_available": True, "llm_vendor": llm_client.vendor}
            except llm.LLMError as e:
                logger.warning("LLM 追問失敗，改用固定題庫：%s", e)
                fallback = "error"
        return {"questions": followup.questions(req.case_type, req.mid, req.text, role=req.role), "source": "rules",
                "llm_available": available, "llm_vendor": llm_client.vendor if available else None, "fallback": fallback}

    @api.post("/intake/rewrite", response_model=schemas.RewriteResponse)
    def rewrite(req: schemas.RewriteRequest, request: Request):
        """
        把描述改寫成判決書的寫法，給使用者確認後用來搜尋相似判決。
        只有 allow_llm 才傳給 LLM；不能用時回傳 source: none，前端改用原本的描述搜尋。
        """
        if not req.allow_llm or llm_client is None:
            return {"source": "none", "fallback": "no_llm"}
        if not looks_like_dispute(req.text):
            return {"source": "none", "fallback": "not_dispute"}
        if not llm_limit.allow(client_key(request)):
            return {"source": "none", "fallback": "limited"}
        try:
            return {**rewrite_claim(llm_client, req.mid, req.text, req.case_type, role=req.role), "source": "llm"}
        except llm.LLMError as e:
            logger.warning("LLM 改寫失敗，改用原本的描述：%s", e)
            return {"source": "none", "fallback": "error"}

    @api.post("/civil/predict", response_model=schemas.CivilPrediction)
    def civil_predict(req: schemas.CivilInput):
        return civil.predict(req)

    @api.post("/civil/report", response_model=schemas.CivilReport)
    def civil_report(req: schemas.CivilInput):
        """結果頁需要的全部內容：勝訴機率、金額範圍、相似判決、證據對照、常見抗辯。"""
        return civil.report(req)

    @api.post("/criminal/predict", response_model=schemas.CriminalReport)
    def criminal_predict(req: schemas.CriminalInput):
        """
        刑事：罪名、法條、刑度分布、相似判決。
        模型 artifacts/criminal_v1（TF-IDF＋SVM）、檢索 artifacts/retrieval_criminal_v2（沒有時 v1）；沒有模型時回傳示例資料（mock）。
        刑度在 charges[].sentence（6 區間，含拘役、罰金）：有 artifacts/criminal_term 時用法律 ELECTRA，沒有時用 SVM。
        """
        return criminal.report(req.text)

    @api.post("/retrieval/search", response_model=schemas.SearchResponse)
    def search(req: schemas.SearchRequest):
        civil_cases = civil.search(req.text, req.mid, req.k) if req.type in ("civil", "both") else []
        criminal_cases = criminal.search(req.text, req.k) if req.type in ("criminal", "both") else []
        return {"civil": civil_cases, "criminal": criminal_cases,
                "mock": (civil.mock and req.type != "criminal") or (criminal.mock and req.type != "civil")}

    @api.get("/judgments/{source}/{case_id}/guide", response_model=schemas.Guide)
    def guide(source: str, case_id: int):
        """判決導讀：民事段落功能標示；刑事原始判決欄位。"""
        if source == "civil":
            result = civil.guide(case_id)
        elif source == "criminal":
            result = criminal.guide(case_id)
        else:
            raise HTTPException(404, "source 只能是 civil 或 criminal")
        if result is None:
            raise HTTPException(404, "找不到這件判決")
        return result

    def live_service(source: str):
        if source not in services:
            raise HTTPException(404, "source 只能是 civil 或 criminal")
        return services[source]

    @api.get("/judgments/{source}/{case_id}/reasoning", response_model=schemas.LiveReasoningResponse)
    def reasoning_status(source: str, case_id: int):
        """當場標註的進度：前端在 pending 時每幾秒查一次，done 時一併回傳結果。"""
        result = live_service(source).live_reasoning(case_id)
        if result is None:
            raise HTTPException(404, "找不到這件判決")
        return result

    @api.post("/judgments/{source}/{case_id}/reasoning", response_model=schemas.LiveReasoningResponse)
    def reasoning_start(source: str, case_id: int, request: Request):
        """開始當場標註「法院怎麼認定」。已經標好、正在標的不會重複呼叫；超過上限回傳 limited 或 budget。"""
        result = live_service(source).live_reasoning(case_id, client_key(request))
        if result is None:
            raise HTTPException(404, "找不到這件判決")
        return result

    @api.get("/admin/live")
    def live_summary():
        """當場標註今天標了幾件、花了多少（只回傳統計，沒有個資）。spent_today 是民刑合計。"""
        return {domain: (s.live.summary() if s.live else {"enabled": False}) for domain, s in services.items()}

    app.include_router(api)
    app.state.live = civil.live            # 測試用
    app.state.live_criminal = criminal.live
    return app


_app = None


def __getattr__(name):
    # uvicorn 取 backend.main:app 時才建立（讀模型要幾秒）；測試只 import create_app，不會讀到正式的模型檔
    global _app
    if name == "app":
        if _app is None:
            try:
                _app = create_app()
            except AttributeError as e:
                # uvicorn 把這裡的 AttributeError 當成「模組裡沒有 app」，真正的原因會被蓋掉
                raise RuntimeError(f"建立 app 失敗：{e}") from e
        return _app
    raise AttributeError(name)
