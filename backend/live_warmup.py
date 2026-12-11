"""
當場標註的暖機：上線前先把 demo 會點的判決標好，使用者打開導讀就有「法院怎麼認定」，不用等。

    python -m backend.live_warmup --case-ids 101,205,318        # 或 --ids-file ids.txt（一行一個 id）
    python -m backend.live_warmup --domain criminal --case-ids 3101,3205     # 刑事（預設民事）
    python -m backend.live_warmup --summary                     # 只看目前標了幾件、花了多少
    docker compose exec backend python -m backend.live_warmup --case-ids 101,205   # 在 Docker 裡跑

結果寫進當場標註的快取（JD_LIVE_DIR，預設 repo 根目錄的 live/；刑事在 live/criminal/），和網站用的是同一份。
需要 ANTHROPIC_API_KEY。已經標好的判決不會重標、不會再花錢。
每天的花費上限（JD_LIVE_USD_PER_DAY）照樣有效；每個使用者的上限不適用（暖機用自己的代號，上限放寬）。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # repo 根目錄（直接執行這個檔案時）

from annotation.guide_batch import parse_ids  # noqa: E402
from backend.live_reasoning import LiveReasoning, live_dir_for  # noqa: E402
from backend.settings import Settings  # noqa: E402
from retrieval import build as retrieval_build, criminal as retrieval_criminal  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="當場標註的暖機")
    ap.add_argument("--case-ids", default="", help="逗號或空白分隔，例如 101,205,318")
    ap.add_argument("--ids-file", type=Path, help="一行一個判決 id")
    ap.add_argument("--domain", choices=("civil", "criminal"), default="civil", help="民事（預設）或刑事")
    ap.add_argument("--summary", action="store_true", help="只印出目前的統計")
    args = ap.parse_args()

    settings = Settings.from_env()
    # 刑事要和網站讀同一個資料夾（serving_dir：有 retrieval_criminal_v2 就用它），否則暖機標的是舊版全文
    folder = (retrieval_build.artifact_dir(settings.artifacts_dir) if args.domain == "civil"
              else retrieval_criminal.serving_dir(settings.artifacts_dir))
    cases_db = folder / "cases.sqlite"
    live_dir = live_dir_for(settings.live_dir, args.domain)
    live = LiveReasoning(live_dir, cases_db, domain=args.domain, runs=settings.live_runs, per_day=10 ** 6,
                         per_device_hour=10 ** 6, usd_per_day=settings.live_usd_per_day)
    if not live.enabled:
        raise SystemExit(f"沒有啟用：請確認 ANTHROPIC_API_KEY 有設定、{cases_db} 存在")
    print(f"快取：{live_dir}　每單位 {settings.live_runs} 輪　每天花費上限 ${settings.live_usd_per_day}")
    if args.summary:
        print(json.dumps(live.summary(), ensure_ascii=False, indent=2))
        return

    ids = parse_ids(args.case_ids + " " + (args.ids_file.read_text(encoding="utf-8") if args.ids_file else ""))
    if not ids:
        raise SystemExit("請用 --case-ids 或 --ids-file 指定判決 id")
    for cid in ids:
        print(f"  {cid}：{live.request(cid, 'warmup')}")
    live.drain()
    for cid in ids:
        print(f"  {cid} → {live.status(cid)}")
    print(json.dumps(live.summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
