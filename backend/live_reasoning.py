"""
判決導讀「法院怎麼認定」的當場標註（民事、刑事各一個 LiveReasoning，domain 區分）。

預先標好的只有 annotation_guide_v1 的幾件 demo 判決（backend/reasoning.py）。其他判決在使用者打開導讀時才標：

    1. 前端打開導讀頁，guide 回傳 reasoning_status：done（有標註）／none（還沒標）／pending（標註中）／failed
    2. none 或 failed → 前端 POST /judgments/civil/{id}/reasoning 開始標註，之後每幾秒 GET 同一個路徑查進度
    3. 背景工作照抽查時的流程做，結果才會和抽查的數字一致：
         annotation.guide_batch.build   把整篇法院判斷段切成論點單位（和抽樣同一套 structure.units）
         annotation/annotate 的 prompt  民事 SYSTEM_CIVIL（目前 p6.3）、同一個模型、同一個解析（parse_response）
         annotation.guide_batch.export  每個單位取多輪的多數決、只留通過引文驗證的、EV 要通過規則十
       每個單位標 runs 輪（預設 3，和抽查的多數決相同），所有呼叫平行送出
    4. 結果存在 live_dir（要可寫入；docker-compose 的 artifacts 是唯讀）：
         annotation.sqlite  論點單位、每一輪的原始回應、jobs（每件判決的狀態與花費）
         guide.sqlite       export 的結果，格式和 annotation_guide_v1/guide.sqlite 相同，reasoning.for_case 直接讀

公開試用時的上限（API 是公開的，任何人都能觸發呼叫）：
  - 每個使用者（裝置代號，見 main.client_key）每小時最多開始 per_device_hour 件；全站每天最多 per_day 件
  - 每天的估算花費到 usd_per_day 就不再開始新的標註（已經在標的會做完）
  - 同一件判決同時只會有一個背景工作；已經標好的直接讀快取，不再花錢
  - 同時最多 case_workers 件、call_workers 個 API 呼叫，避免後端卡住或撞到速率限制
次數記在記憶體（同 llm/limits.py），花費記在 jobs 表，重啟後當天的花費仍會算進去。

刑事（domain="criminal"，2026-12）：
  - 單位是判決導讀段落（criminal_guides.segment）裡可以標的段落，整段一個單位，和刑事抽查同一種單位
    （annotation.guide_batch.build_criminal → sample_criminal.eligible）
  - prompt 用 SYSTEM_CRIMINAL（凍結的 p6.8c，手冊 v0.14c）；export 的位置是導讀段落序號＋段落內的位置
  - 快取放在 live_dir/criminal/，和民事分開；刑事原文包（full_text）重建、分段程式改過之後要整個刪掉重標
  - 次數上限、每天的花費上限和民事共用（main.create_app 用 share_limits 接起來），不會因為分兩邊而加倍
"""
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from annotation.annotate import DOMAINS, INSERT, MODEL, PRICE, parse_response
from annotation.guide_batch import build, build_criminal, export
from annotation.prompts_v6 import USER_TEMPLATE
from annotation.sample import SCHEMA
from backend.llm.limits import UsageLimiter

logger = logging.getLogger(__name__)

TAIPEI = timezone(timedelta(hours=8))
MAX_TOKENS = 4000            # 同 annotate.py 的預設
ANNOTATOR = f"live:{MODEL}"

JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    case_id        INTEGER PRIMARY KEY,
    status         TEXT,     -- pending／done／failed
    prompt_version TEXT,
    units          INTEGER,
    cost           REAL,     -- 估算花費（美元），算法同 annotate.py
    day            TEXT,     -- 開始標註的日期（台北時間），算每天的花費
    started_at     TEXT,
    finished_at    TEXT,
    error          TEXT
);
"""


def usage_cost(usage) -> float:
    """API 回應的 usage → 估算花費（美元），和 annotate.py 同一個算法。"""
    return (usage.input_tokens * PRICE["input"]
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * PRICE["cache_write"]
            + (getattr(usage, "cache_read_input_tokens", 0) or 0) * PRICE["cache_read"]
            + usage.output_tokens * PRICE["output"]) / 1e6


CRIMINAL_SUBDIR = "criminal"


def live_dir_for(live_dir: Path, domain: str) -> Path:
    """民事的快取直接放在 live_dir（和第一版相同，已標好的不用搬）；刑事放在 live_dir/criminal/。"""
    return Path(live_dir) if domain == "civil" else Path(live_dir) / CRIMINAL_SUBDIR


class LiveReasoning:
    def __init__(self, live_dir: Path, cases_db: Optional[Path], *, domain: str = "civil", runs: int = 3,
                 per_day: int = 150, per_device_hour: int = 10, usd_per_day: float = 20.0, case_workers: int = 3,
                 call_workers: int = 8, client=None, clock: Callable[[], float] = time.time):
        """client：anthropic.Anthropic() 或測試用的假 client；None 時有 ANTHROPIC_API_KEY 就自己建立。
        domain：civil（cases_db 是 retrieval_civil 的 cases.sqlite）／criminal（網站讀的刑事檢索資料夾，retrieval.criminal.serving_dir，目前是 retrieval_criminal_v2）。"""
        self.domain = domain
        cfg = DOMAINS[domain]
        self.system, self.manual_version, self.prompt_version = cfg["system"], cfg["manual_version"], cfg["prompt_version"]
        self.live_dir, self.cases_db = Path(live_dir), cases_db
        self.ann_db, self.guide_db = self.live_dir / "annotation.sqlite", self.live_dir / "guide.sqlite"
        self.runs, self.usd_per_day, self.clock = runs, usd_per_day, clock
        self.limit = UsageLimiter(per_device_hour, per_day, clock=clock)
        self.client = client
        if self.client is None and os.environ.get("ANTHROPIC_API_KEY"):
            import anthropic
            self.client = anthropic.Anthropic()
        self._lock = threading.Lock()          # 狀態與資料庫寫入
        self._jobs = ThreadPoolExecutor(max_workers=case_workers, thread_name_prefix="live-case")
        self._calls = ThreadPoolExecutor(max_workers=call_workers, thread_name_prefix="live-call")
        self._futures = []
        self._peers = []                       # 共用花費上限的另一個 LiveReasoning（share_limits）
        if self.enabled:
            self.live_dir.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.ann_db)) as con:
                con.executescript(SCHEMA + JOBS_SCHEMA)
                # 上次程序結束時還在標的，當作失敗；使用者再打開時會補標（已經標好的單位不會重標）
                con.execute("UPDATE jobs SET status = 'failed', error = '伺服器重新啟動' WHERE status = 'pending'")
                con.commit()

    @property
    def enabled(self) -> bool:
        return self.client is not None and self.cases_db is not None and Path(self.cases_db).exists()

    # ── 狀態 ──
    def status(self, case_id: int) -> str:
        """done／pending／failed／none；功能沒開時是 unavailable。"""
        if not self.enabled:
            return "unavailable"
        with closing(sqlite3.connect(self.ann_db)) as con:
            row = con.execute("SELECT status FROM jobs WHERE case_id = ?", (case_id,)).fetchone()
        return row[0] if row else "none"

    def _spent_own(self) -> float:
        if not self.enabled:
            return 0.0
        day = datetime.fromtimestamp(self.clock(), TAIPEI).strftime("%Y-%m-%d")
        with closing(sqlite3.connect(self.ann_db)) as con:
            return con.execute("SELECT COALESCE(SUM(cost), 0) FROM jobs WHERE day = ?", (day,)).fetchone()[0]

    def spent_today(self) -> float:
        """今天的估算花費；和 share_limits 接起來的另一邊（民事／刑事）合計。"""
        return self._spent_own() + sum(p._spent_own() for p in self._peers)

    def request(self, case_id: int, who: str) -> str:
        """開始標註一件判決。回傳 done／pending／limited／budget／unavailable。"""
        if not self.enabled:
            return "unavailable"
        with self._lock:
            current = self.status(case_id)
            if current in ("done", "pending"):
                return current
            if self.spent_today() >= self.usd_per_day:
                return "budget"
            if not self.limit.allow(who):
                return "limited"
            now = datetime.fromtimestamp(self.clock(), TAIPEI)
            with closing(sqlite3.connect(self.ann_db)) as con:
                con.execute("INSERT OR REPLACE INTO jobs (case_id, status, prompt_version, units, cost, day, started_at) "
                            "VALUES (?, 'pending', ?, 0, COALESCE((SELECT cost FROM jobs WHERE case_id = ?), 0), ?, ?)",
                            (case_id, self.prompt_version, case_id, now.strftime("%Y-%m-%d"), now.isoformat(timespec="seconds")))
                con.commit()
        self._futures.append(self._jobs.submit(self._run_safely, case_id))
        return "pending"

    # ── 背景工作 ──
    def _run_safely(self, case_id: int) -> None:
        try:
            self._run(case_id)
        except Exception as e:   # 任何錯誤都記下來，不讓背景執行緒默默死掉
            logger.exception("當場標註失敗：case %s", case_id)
            self._finish(case_id, "failed", 0.0, f"{type(e).__name__}: {e}"[:300])

    def _run(self, case_id: int) -> None:
        with self._lock:
            builder = build if self.domain == "civil" else build_criminal
            built = builder(self.cases_db, self.ann_db, [case_id])
        if case_id in built["missing"]:
            self._finish(case_id, "failed", 0.0, "找不到這件判決的法院判斷段" if self.domain == "civil" else "找不到這件判決的全文")
            return
        with closing(sqlite3.connect(self.ann_db)) as con:
            units = con.execute("SELECT sample_id, prev_text, para_text, next_text FROM paragraphs "
                                "WHERE case_id = ? ORDER BY para_idx", (case_id,)).fetchall()
            done = {(r[0], r[1]) for r in con.execute(
                "SELECT DISTINCT a.sample_id, a.run_no FROM annotations a JOIN paragraphs p ON p.sample_id = a.sample_id "
                "WHERE p.case_id = ? AND a.prompt_version = ?", (case_id, self.prompt_version))}
        todo = [(u, run) for u in units for run in range(1, self.runs + 1) if (u[0], run) not in done]
        futures = [self._calls.submit(self._annotate_unit, *u, run) for u, run in todo]
        cost, failed = 0.0, 0
        for f in futures:
            ok, c = f.result()
            cost += c
            failed += not ok
        if failed:
            self._finish(case_id, "failed", cost, f"{failed}/{len(todo)} 個呼叫失敗，再打開一次會補標", units=len(units))
            return
        with self._lock:
            tmp = self.guide_db.with_suffix(".tmp")
            export(self.ann_db, tmp, self.prompt_version, domain=self.domain)
            os.replace(tmp, self.guide_db)      # 換檔是原子的，讀的人不會讀到寫一半的檔案
        self._finish(case_id, "done", cost, None, units=len(units))

    def _annotate_unit(self, sample_id: int, prev: str, para: str, nxt: str, run: int) -> tuple:
        """呼叫一次 API 並寫入標註。回傳 (成功與否, 花費)。重試 3 次，同 annotate.py。"""
        for attempt in range(3):
            try:
                resp = self.client.messages.create(
                    model=MODEL, max_tokens=MAX_TOKENS,
                    system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
                    messages=[{"role": "user", "content": USER_TEMPLATE.format(prev=prev, target=para, next=nxt)}])
                break
            except Exception as e:  # 網路、速率限制等，稍等重試
                logger.warning("當場標註重試 %s（sample %s）：%s", attempt + 1, sample_id, e)
                time.sleep(2 ** attempt)
        else:
            return False, 0.0
        cost = usage_cost(resp.usage)
        raw = "".join(b.text for b in resp.content if b.type == "text").strip()
        rows = parse_response(raw, para, domain=self.domain)
        now = datetime.now().isoformat()
        with self._lock, closing(sqlite3.connect(self.ann_db)) as con:
            con.executemany(INSERT, [(sample_id, ANNOTATOR, run, lab, pol, q, conf, v, sub, self.manual_version,
                                      self.prompt_version, raw, now) for lab, pol, q, conf, v, sub in rows])
            con.commit()
        return rows[0][0] != "PARSE_ERROR", cost

    def _finish(self, case_id: int, status: str, cost: float, error: Optional[str], units: int = 0) -> None:
        with self._lock, closing(sqlite3.connect(self.ann_db)) as con:
            con.execute("UPDATE jobs SET status = ?, cost = cost + ?, units = ?, error = ?, finished_at = ? WHERE case_id = ?",
                        (status, cost, units, error, datetime.now(TAIPEI).isoformat(timespec="seconds"), case_id))
            con.commit()

    def summary(self) -> Dict:
        """給管理用：今天標了幾件、花了多少。"""
        if not self.enabled:
            return {"enabled": False}
        with closing(sqlite3.connect(self.ann_db)) as con:
            by = dict(con.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
            total = con.execute("SELECT COALESCE(SUM(cost), 0) FROM jobs").fetchone()[0]
        return {"enabled": True, "domain": self.domain, "jobs": by, "spent_today": round(self.spent_today(), 4),
                "spent_total": round(total, 4), "usd_per_day": self.usd_per_day, "runs": self.runs,
                "prompt_version": self.prompt_version}

    def drain(self) -> None:
        """測試與暖機用：等目前所有背景工作做完。"""
        while self._futures:
            self._futures.pop(0).result()


def share_limits(a: "LiveReasoning", b: "LiveReasoning") -> None:
    """民事、刑事共用同一組上限：每支手機每小時、全站每天的件數，以及每天的花費（兩邊合計）。"""
    b.limit = a.limit
    a._peers.append(b)
    b._peers.append(a)
