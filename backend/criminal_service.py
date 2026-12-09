"""
刑事：罪名、法條、刑度分布、相似判決。

模型（artifacts/criminal_v1）與檢索資料（artifacts/retrieval_criminal_v2，沒有時 retrieval_criminal_v1）在啟動時讀進記憶體。
沒有模型時整個刑事回傳示例資料（mock = true）；有模型、沒有檢索資料時 similar 是空清單，前端顯示「開發中」。
相似判決只在「含預測的第一個罪名」的判決裡找，這類判決太少時才放寬到全部。
每個罪名另外統計相似判決中含這個罪名的案件的宣告刑分布（similar_sentence），和模型推估並列。
刑事判決導讀：檢索庫的 guides 表存全文的分段與段落標示（主文、犯罪事實、證據…）；沒有全文時只有摘要與司法院原文網址。

刑度（charges[].sentence，6 區間，含拘役、罰金）：有 artifacts/criminal_term（法律 ELECTRA）時用 ELECTRA，
沒有或沒裝 torch 時用罪名模型（SVM）自己的刑度。整個案件一份分布，每個罪名附同一份。
ELECTRA 在檔案下半部（CriminalTermService）。
"""
import json
import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from backend import mock
from backend import reasoning as reasoning_store
from criminal.models import lay_terms, service as model_service
from retrieval import criminal as retrieval_criminal, criminal_guides
from retrieval.engine import TfidfIndex

N_SHOWN = 10
N_CANDIDATES = 40         # 列表從這麼多件裡挑（要去掉摘要開頭相同的制式判決）
DUPLICATE_PREFIX = 40
MIN_SAME_CHARGE = 10      # 含這個罪名的判決少於這個數時，改在全部判決中找
N_SENTENCE_STATS = 50     # 每個罪名的宣告刑分布：取最相似、含這個罪名、有單一宣告刑的這麼多件
MIN_SENTENCE_STATS = 10   # 少於這個數不顯示（件數太少，比例沒有意義）


class CriminalService:
    def __init__(self, artifacts_dir: Path, force_mock: bool = False):
        self.model = self.meta = self.index = None
        self.db_path: Optional[Path] = None
        self.live = None          # 當場標註「法院怎麼認定」（backend/live_reasoning.py，domain=criminal），main.create_app 依設定接上
        self.term = CriminalTermService(artifacts_dir, force_mock)
        if force_mock:
            return
        model_dir = model_service.artifact_dir(artifacts_dir)
        if (model_dir / "model.joblib").exists():
            self.model, self.meta = model_service.load(model_dir)
        retrieval_dir = retrieval_criminal.serving_dir(artifacts_dir)
        if (retrieval_dir / "index.joblib").exists():
            self.index = TfidfIndex.load(retrieval_dir / "index.joblib")
            self.db_path = retrieval_dir / "cases.sqlite"
            rows = self._query("SELECT charges, sentence FROM cases ORDER BY row")
            assert len(rows) == len(self.index), "刑事檢索索引和案件清單的件數不同，請重新執行 python -m retrieval.criminal"
            self.charges = [set(json.loads(r[0])) for r in rows]
            self.buckets = np.array([-1 if b is None else b for b in
                                     (model_service.bucket_of_text(r[1]) for r in rows)])

    @property
    def mock(self) -> bool:
        return self.model is None

    def _query(self, sql: str, params=()) -> List[sqlite3.Row]:
        with closing(sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            return con.execute(sql, params).fetchall()

    def model_info(self) -> Dict:
        m = self.meta.get("metrics", {})
        info = {"name": self.meta["name"], "description": "犯罪事實的 TF-IDF ＋ SVM（機率經過校正）",
                **{k: m.get(k) for k in ("n_test", "charge_top1", "bucket_accuracy", "bucket_within_one")}}
        if self.term.available:      # 刑度改用 ELECTRA：刑度的分數換成 ELECTRA 在 2025 年判決上的
            t = self.term.meta
            info.update(sentence_description="法律 ELECTRA", sentence_n_test=t.get("n_test"),
                        sentence_test="2025 年判決", bucket_accuracy=t.get("accuracy"), bucket_within_one=t.get("within_one"))
        return info

    @staticmethod
    def query(text: str) -> str:
        """使用者描述 → 模型與檢索的輸入：相容字形轉一般字，口語換成判決書用語（criminal/models/lay_terms.py）。"""
        return lay_terms.to_legal(model_service.normalize(text))

    def report(self, text: str) -> Dict:
        if self.mock:
            return mock.criminal_report()
        text = self.query(text)
        charges = self.model.predict(text)
        if self.term.available:
            sentence = [{"label": b, "share": p} for b, p in zip(model_service.BUCKETS, self.term.predict(text))]
            for c in charges:
                c["sentence"] = sentence
        sim = self.index.scores(text) if self.index is not None else None
        for c in charges:
            c.update(self.sentence_stats(sim, c["name"]))
            # 每個罪名各一組相似判決：使用者在罪名分頁選了別的罪名（例如模型把詐欺排在洗錢後面），
            # 相似判決分頁跟著換。相似度只算一次，每個罪名各篩一次。
            if self.index is not None:
                c["similar"] = self.similar(text, c["name"], sim=sim)
                c["search_scope"] = self.scope(c["name"])
        top = charges[0] if charges else None
        # 頂層的 similar、search_scope 是第一個罪名的那組（舊版前端只讀這裡）
        return {"charges": charges,
                "similar": top["similar"] if top and "similar" in top else self.similar(text, None, sim=sim),
                "n_corpus": len(self.index) if self.index is not None else None,
                "search_scope": (top or {}).get("search_scope") or (self.scope(None) if self.index is not None else None),
                "model": self.model_info(), "mock": False}

    def sentence_stats(self, sim: Optional[np.ndarray], charge: str) -> Dict:
        """相似判決中、含這個罪名的案件，宣告刑落在各區間的比例；件數太少時不給。"""
        if sim is None:
            return {}
        rows, _ = self.index.top(sim, N_SENTENCE_STATS,
                                 np.array([charge in c for c in self.charges]) & (self.buckets >= 0))
        if len(rows) < MIN_SENTENCE_STATS:
            return {}
        counts = np.bincount(self.buckets[rows], minlength=len(model_service.BUCKETS))
        return {"similar_sentence": [{"label": b, "share": float(n / len(rows))}
                                     for b, n in zip(model_service.BUCKETS, counts)], "n_similar": int(len(rows))}

    def search(self, text: str, k: int) -> List[Dict]:
        if self.mock:
            return mock.criminal_report()["similar"][:k]
        text = self.query(text)
        return self.similar(text, self.model.predict(text)[0]["name"], k)

    def _allowed(self, charge: Optional[str]) -> Optional[np.ndarray]:
        """含這個罪名的案件；太少時不限罪名。"""
        allowed = np.array([charge in c for c in self.charges]) if charge else None
        return None if allowed is None or allowed.sum() < MIN_SAME_CHARGE else allowed

    def scope(self, charge: Optional[str]) -> Dict:
        """相似判決是在哪個範圍裡找的：含最可能罪名的案件（夠多時）或全部案件。"""
        allowed = self._allowed(charge)
        return {"charge": None, "n": len(self.index)} if allowed is None else {"charge": charge, "n": int(allowed.sum())}

    def similar(self, text: str, charge: Optional[str], n: int = N_SHOWN, sim: Optional[np.ndarray] = None) -> List[Dict]:
        """text：換成判決用語的查詢。"""
        if self.index is None:
            return []
        sim = self.index.scores(text) if sim is None else sim
        allowed = self._allowed(charge)
        rows, sims = self.index.top(sim, N_CANDIDATES, allowed)
        if len(rows) == 0:
            return []
        marks = ",".join("?" * len(rows))
        found = {r["row"]: r for r in self._query(f"SELECT * FROM cases WHERE row IN ({marks})", [int(x) for x in rows])}
        out, seen = [], set()
        for row, s in zip(rows, sims):
            r = found[int(row)]
            if r["summary"][:DUPLICATE_PREFIX] in seen:
                continue
            seen.add(r["summary"][:DUPLICATE_PREFIX])
            out.append(self._case(r, float(s)))
            if len(out) == n:
                break
        return out


    def _case(self, r, similarity=0.0):
        # 列表預覽使用主文；不回退到可能漏名的舊犯罪事實摘要。
        full_text = ""
        if self._query("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'full_text'"):
            found = self._query("SELECT text FROM full_text WHERE row = ?", (r["row"],))
            if found:
                full_text = found[0]["text"] or ""
        paragraphs = criminal_guides.segment(full_text)
        verdict = "\n".join(p["text"] for p in paragraphs if p["function"] == "verdict" and not p["part"])
        summary = "主文：" + verdict if verdict else "未收錄主文，請查看判決原文。"
        # 應執行刑：從主文抽；只有一罪時就是那一罪的宣告刑；抽不到時（數罪但主文沒定應執行刑）留空。沒有主文時用資料集整理的刑。
        sentence = criminal_guides.executed_or_single(criminal_guides.sentences(paragraphs)) if verdict else r["sentence"]
        return {"source": "criminal", "case_id": r["id"], "case_number": r["case_number"], "court": r["court"],
                "year": r["year"], "mid": "、".join(json.loads(r["charges"])), "outcome": "有罪",
                "similarity": round(similarity, 3), "summary": summary, "sentence": sentence,
                "url": r["url"] or None}

    def guide(self, case_id: int) -> Optional[Dict]:
        """判決導讀：優先讀取遮名原文包的 full_text 表，依原順序分段；相容舊 guides 表。
        沒有全文的案件 criminal 是 null，前端只顯示摘要與司法院原文連結。"""
        if self.mock:
            cases = {c["case_id"]: c for c in mock.criminal_report()["similar"]}
            return mock.criminal_guide(cases[case_id]) if case_id in cases else None
        if self.db_path is None:
            return None
        rows = self._query("SELECT * FROM cases WHERE id = ?", (case_id,))
        if not rows:
            return None
        tables = {row["name"] for row in self._query("SELECT name FROM sqlite_master WHERE type = 'table'")}
        criminal = None
        if "full_text" in tables:
            # 原文包以索引 row 對應，API 的 case_id 則是 cases.id，兩者不能混用。
            text = self._query("SELECT text FROM full_text WHERE row = ?", (rows[0]["row"],))
            if text and (text[0]["text"] or "").strip():
                paragraphs = criminal_guides.segment(text[0]["text"])
                if paragraphs:
                    date = ""
                    jid = criminal_guides.judgment_id(rows[0]["url"])
                    parts = jid.split(",") if jid else []
                    if len(parts) == 6:
                        try:
                            date = datetime.strptime(parts[4], "%Y%m%d").date().isoformat()
                        except ValueError:
                            pass
                    criminal = {"source": "judgment", "judgment_date": date, "paragraphs": paragraphs}
        if criminal is None and "guides" in tables:
            found = next(iter(self._query("SELECT * FROM guides WHERE case_id = ?", (case_id,))), None)
            if found is not None and "paragraphs" in found.keys():
                criminal = {"source": found["source"], "judgment_date": found["judgment_date"],
                            "paragraphs": json.loads(found["paragraphs"])}
        reasoning, status = None, None
        if criminal is not None and criminal["source"] == "judgment":
            reasoning = self._reasoning(case_id, criminal["paragraphs"])
            status = "done" if reasoning else (self.live.status(case_id) if self.live else "unavailable")
            if status == "done" and reasoning is None:
                status = "empty"       # 標完了但沒有可顯示的項目（例如整件都是 NONE），前端不再重標
        return {"case": self._case(rows[0]), "paragraphs": [], "criminal": criminal, "reasoning": reasoning,
                "reasoning_status": status,
                "labeler": criminal_guides.LABELER if criminal else "summary-only", "mock": False}

    def _reasoning(self, case_id: int, paragraphs: List[Dict]) -> Optional[Dict]:
        """當場標註的快取（刑事沒有預先標好的判決）。"""
        if self.live is None or not self.live.enabled:
            return None
        return reasoning_store.for_paragraphs(self.live.guide_db, case_id, paragraphs)

    def live_reasoning(self, case_id: int, who: Optional[str] = None) -> Optional[Dict]:
        """當場標註：who 給了就開始標（POST），沒給只查狀態（GET）。找不到判決回傳 None；
        只有資料集節錄（沒有全文）的判決沒有可標的段落，回傳 unavailable。"""
        if self.mock or self.db_path is None:
            return None
        guide = self.guide(case_id)
        if guide is None:
            return None
        if guide["reasoning"] is not None:
            return {"status": "done", "reasoning": guide["reasoning"]}
        if self.live is None or guide["reasoning_status"] in (None, "unavailable"):
            return {"status": "unavailable", "reasoning": None}
        status = self.live.request(case_id, who) if who is not None else self.live.status(case_id)
        if status == "done":       # 標完了但沒有可顯示的項目
            status = "empty"
        return {"status": status, "reasoning": None}



# ════════════════════════════════════════════════════════════════════════════
# 刑度：法律 ELECTRA（有的話取代 SVM 的刑度分布）
#
# 模型檔放在 artifacts/criminal_term/（Kaggle term-bucket-future-seed42-20261110 的輸出）：
#     best.pt                  state_dict（encoder.*、mlp.*、head.*）
#     tokenizer/               斷詞器
#     encoder_config/          ELECTRA 設定，從這裡建 encoder，不連網下載
#     experiment_summary.json  訓練紀錄與 test（2025 年判決）的分數
# 6 個區間和 SVM 相同（拘役、罰金／1～6 個月／7～12 個月／1～3 年／3～10 年／10 年以上）。
# 沒有模型檔、或沒有裝 torch 時 available = False，刑度改用 SVM。
# ════════════════════════════════════════════════════════════════════════════
logger = logging.getLogger(__name__)

TERM_MODEL_DIR = "criminal_term"
TERM_MAX_LEN = 512
N_TERM_BUCKETS = 6

# 訓練資料裡地址、門牌是 ○ 與 0；網站遮名用【姓名】這類標記，模型沒看過。
# 送進模型前換成訓練資料裡的寫法。只影響模型輸入，顯示給使用者的文字不變。
_TO_TRAINING_STYLE = [
    (re.compile(r"【(?:姓名|關係人|原告|被告|自訴人|代理人)[0-9]*】"), "甲○○"),     # 判決多人時編號：【被告2】
    (re.compile(r"【地址】"), "○○市○○區○○路000號"),
    (re.compile(r"【電話】"), "0000000000"),
    (re.compile(r"【身分證字號】"), "Z000000000"),
    (re.compile(r"【電子郵件】"), "○○○"),
    (re.compile(r"【車牌】"), "000-0000"),     # 判決公開時車牌也是遮成這樣
    (re.compile(r"【出生日期】"), "00年0月00日生"),
]


def to_training_style(text: str) -> str:
    for pattern, repl in _TO_TRAINING_STYLE:
        text = pattern.sub(repl, text)
    return text


def term_test_scores(summary: Dict) -> Dict:
    """experiment_summary.json 的 test 混淆矩陣 → 件數、區間猜中、差一區以內。"""
    cm = (summary.get("evaluations", {}).get("test") or {}).get("confusion_matrix")
    if not cm:
        return {}
    n = sum(map(sum, cm))
    hit = sum(cm[i][i] for i in range(len(cm)))
    near = sum(cm[i][j] for i in range(len(cm)) for j in range(len(cm)) if abs(i - j) <= 1)
    return {"n_test": int(n), "accuracy": hit / n, "within_one": near / n}


class CriminalTermService:
    def __init__(self, artifacts_dir: Path, force_mock: bool = False):
        self.available = False
        self.meta: Dict = {}
        folder = Path(artifacts_dir) / TERM_MODEL_DIR
        if force_mock or not (folder / "best.pt").exists():
            return
        try:
            self._load(folder)
            self.available = True
        except ImportError as e:
            logger.warning("沒有裝 torch／transformers，刑度改用 SVM：%s", e)

    def _load(self, folder: Path) -> None:
        import torch
        from torch import nn
        from transformers import AutoTokenizer, ElectraConfig, ElectraModel

        torch.set_num_threads(max(1, min(4, torch.get_num_threads())))
        self._torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(folder / "tokenizer")

        class BucketModel(nn.Module):
            """和訓練程式的 ElectraBucket 相同（屬性名稱一樣，權重才對得上），dropout 在推論時不作用。"""
            def __init__(self, config):
                super().__init__()
                self.encoder = ElectraModel(config)
                self.mlp = nn.Sequential(nn.Linear(config.hidden_size, 512), nn.ReLU(), nn.Dropout(0.1),
                                         nn.Linear(512, 256), nn.ReLU(), nn.Dropout(0.1))
                self.head = nn.Linear(256, N_TERM_BUCKETS)

            def forward(self, input_ids, attention_mask):
                cls = self.encoder(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state[:, 0]
                return self.head(self.mlp(cls))

        model = BucketModel(ElectraConfig.from_pretrained(folder / "encoder_config"))
        state = torch.load(folder / "best.pt", map_location="cpu", weights_only=True)
        wanted = model.state_dict().keys()
        missing = [k for k in wanted if k not in state]
        if missing:
            raise ValueError(f"checkpoint 少了 {len(missing)} 個權重，例如 {missing[:3]}（是不是舊版的刑期模型？）")
        model.load_state_dict({k: state[k] for k in wanted})
        model.eval()
        self.model = model

        summary_path = folder / "experiment_summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
        self.meta = {"name": "legal-electra-bucket", "selected_epoch": summary.get("selected_epoch"),
                     **term_test_scores(summary)}

    def predict(self, text: str) -> List[float]:
        """6 個刑度區間的機率，加總為 1。"""
        torch = self._torch
        enc = self.tokenizer([to_training_style(text)], truncation=True, max_length=TERM_MAX_LEN, return_tensors="pt")
        with torch.inference_mode():
            logits = self.model(enc["input_ids"], enc["attention_mask"])[0]
        return [round(p, 4) for p in logits.float().softmax(-1).tolist()]
