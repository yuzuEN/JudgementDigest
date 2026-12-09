"""
用 CKIP 的人名辨識，找出刑事判決全文裡的人名，給 retrieval.criminal_fulltext 遮第三人（被害人、證人、告訴人等）。

只在建檢索資料前跑一次；網站與部署不需要這個模型。環境和 retrieval.ner 相同（torch、ckip-transformers，另建 .venv-ner）：

    .venv-ner/bin/python -m retrieval.ner_criminal --raw <未遮名原文包.sqlite> --out data_masking/ner_criminal_v1.jsonl \
        [--device mps|cuda:0|cpu] [--limit 500]

輸出每行一件：{"jid": "...", "row": 0, "names": ["王大明", ...]}，以 jid 對應原文包。可以中斷，重跑會略過已有的 jid。
names 是模型標成 PERSON 的原始結果；遮名前 retrieval.criminal_fulltext 會再用 masking.usable_person_names 篩過，
並排除當事人。設定沿用民事（retrieval.ner）：use_delim=True 先在標點切句、max_length=64、GPU 時用 fp16。
"""
import argparse
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional

MAX_LENGTH = 64


def read_names(path: Path) -> Dict[str, List[str]]:
    """讀這支程式的輸出：{jid: 人名}。"""
    out = {}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    out[r["jid"]] = [re.sub(r"\s", "", n) for n in r["names"] if re.sub(r"\s", "", n)]
    return out


def person_names(tokens) -> List[str]:
    # 判決原文固定寬度換行，辨識結果會帶換行（「林\n文豪」）：去掉名字裡的空白
    return sorted({w for t in tokens if t.ner == "PERSON" and (w := re.sub(r"\s", "", t.word))})


def run(raw: Path, out: Path, device: str = "mps", model: str = "bert-base", batch_size: int = 128,
        chunk: int = 100, limit: Optional[int] = None) -> Path:
    import torch
    from ckip_transformers.nlp import CkipNerChunker   # 只有這個指令需要，import 放這裡

    done = set(read_names(out))
    with closing(sqlite3.connect(f"file:{raw}?mode=ro", uri=True)) as con:
        rows = [(r, j) for r, j in con.execute("SELECT row, jid FROM full_text_raw ORDER BY row") if j not in done]
        if limit is not None:
            rows = rows[:limit]
        print(f"要辨識 {len(rows):,} 件（已有 {len(done):,} 件）", flush=True)
        if not rows:
            return out
        dev = torch.device(device)
        ner = CkipNerChunker(model=model, device=dev)
        if dev.type != "cpu":
            ner.model.half()
        out.parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        with open(out, "a", encoding="utf-8") as f:
            for start in range(0, len(rows), chunk):
                part = rows[start:start + chunk]
                texts = [con.execute("SELECT text FROM full_text_raw WHERE row = ?", (r,)).fetchone()[0] or ""
                         for r, _ in part]
                tokens = ner(texts, batch_size=batch_size, max_length=MAX_LENGTH, use_delim=True, show_progress=False)
                for (row, jid), t in zip(part, tokens):
                    f.write(json.dumps({"jid": jid, "row": row, "names": person_names(t)}, ensure_ascii=False) + "\n")
                f.flush()
                n = min(start + chunk, len(rows))
                rate = n / (time.time() - started)
                print(f"  {n:,} / {len(rows):,}，每秒 {rate:.2f} 件，約剩 {(len(rows) - n) / rate / 60:.0f} 分鐘", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser(description="用 CKIP 找出刑事判決全文裡的人名，給 retrieval.criminal_fulltext 遮名")
    ap.add_argument("--raw", required=True, type=Path, help="未遮名原文包（表 full_text_raw）")
    ap.add_argument("--out", required=True, type=Path, help="輸出的 .jsonl（已經有的 jid 會略過）")
    ap.add_argument("--device", default="mps", help="mps（Apple）、cuda:0 或 cpu")
    ap.add_argument("--model", default="bert-base", help="CKIP 模型：bert-base（預設，較準）或 albert-tiny（較快）")
    ap.add_argument("--batch-size", type=int, default=128)
    ap.add_argument("--limit", type=int, help="只跑前幾件（測速用）")
    a = ap.parse_args()
    print(f"已存到 {run(a.raw, a.out, a.device, a.model, a.batch_size, limit=a.limit)}")


if __name__ == "__main__":
    main()
