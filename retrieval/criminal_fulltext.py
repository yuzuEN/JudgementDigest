"""
刑事相似判決的判決全文（遮名後），給刑事判決導讀用。存成檢索資料夾 cases.sqlite 的 full_text 表。

    python -m retrieval.criminal_fulltext --raw <未遮名原文.sqlite> \
        [--src artifacts/retrieval_criminal_v1] [--out artifacts/retrieval_criminal_v2]

--raw 是沒遮名的原文包，表 full_text_raw(row, jid, text, criminals, defendant, defendant_agent, plaintiff_agent,
party_roles)，row 和 --src 的 cases.row 相同。--src 的 cases 表與 index.joblib 原樣複製，只換 full_text。

遮名只用當事人欄位（和民事 retrieval.build 一樣在建資料時遮一次，網站讀資料時不再猜）：
  - 被告：criminals（資料集）與 defendant 欄 →【被告】，多人時【被告1】【被告2】
  - 自訴人：party_roles 的「自訴人：…」→【自訴人】
  - 辯護人、自訴代理人：defendant_agent、plaintiff_agent →【代理人】
  - 身分證字號、電話、電子郵件、地址等用 mask() 的規則
不用稱謂、姓氏表或人名辨識猜第三人：以前的規則把「被害人施用海洛因」的「施用海」當成名字，整篇都換掉。
沒有欄位的被害人、證人、告訴人會留著（法院公開時已經遮過的「林○○」「A女」維持原樣）；公訴人、法官、書記官不遮。
"""
import argparse
import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import config
from retrieval.masking import _role_tags, mask

NAME = "retrieval_criminal_v2"
SOURCE_NAME = "retrieval_criminal_v1"

# 當事人欄位：多人以「；」「、」等分隔；「王 韡」這種字中間有空白的名字不能在空白處切開
_SPLIT = re.compile(r"[；;、,，]+")
# 代理人欄位可能帶稱謂：「自訴代理人 宋明政」「被告兼下一人；陳晁遠」
_AGENT_ROLE = re.compile(r"^(?:(?:告訴|自訴|訴訟|法定|選任|指定|義務)?(?:代理人|辯護人)|被告兼下一人|律師)[\s　]*")
_ROLE_WORD = re.compile(r"原告|被告|代理人|辯護人|自訴人|告訴人|上訴人|聲請人|公訴人|檢察官|下一人")
_PRIVATE_PROSECUTOR = re.compile(r"自訴人：([^；]+)")
_GAP = r"[ 　]*\n?[ 　]*"
# 當事人欄位偶爾只剩姓（解析錯誤：「王」），這時改用判決開頭當事人欄的「被 告 王居財」補全名
_HEADER_DEFENDANT = re.compile(r"^被[ 　]*告[ 　]+(\S{2,4})[ 　]*$", re.M)        # 判決原文固定寬度換行：名字可能被切開（陳小\n華），或寫成「王 韡」


def _names(field: Optional[str], strip_role: bool = False) -> List[str]:
    out = []
    for raw in _SPLIT.split(field or ""):
        name = raw.strip()
        if strip_role:
            name = _AGENT_ROLE.sub("", name).strip()
        name = re.sub(r"律師$", "", name).strip()
        if not name or "○" in name or "〇" in name or _ROLE_WORD.search(name):
            continue
        if len(re.sub(r"\s", "", name)) >= 2:
            out.append(name)
    return out


def party_lists(row: Dict) -> Dict[str, List[str]]:
    """原文包的一列 → {"被告": [...], "自訴人": [...], "代理人": [...]}（保序、去重；同一人以第一個角色為準）。"""
    criminals = json.loads(row.get("criminals") or "[]")
    defendants = _names("；".join(criminals)) + _names(row.get("defendant"))
    surnames = {n.strip() for n in criminals + _SPLIT.split(row.get("defendant") or "") if len(n.strip()) == 1}
    if surnames and row.get("text"):
        head = row["text"][:2000]
        defendants += [n for n in _HEADER_DEFENDANT.findall(head) if n[0] in surnames and "○" not in n]
    groups = {
        "被告": defendants,
        "自訴人": [n for m in _PRIVATE_PROSECUTOR.finditer(row.get("party_roles") or "") for n in _names(m.group(1))],
        "代理人": _names(row.get("defendant_agent"), True) + _names(row.get("plaintiff_agent"), True),
    }
    seen, out = set(), {}
    for role, names in groups.items():
        keep = []
        for n in names:
            key = re.sub(r"\s", "", n)
            if key and key not in seen:
                seen.add(key)
                keep.append(key)
        out[role] = keep
    return out


def mask_by_parties(text: str, parties: Dict[str, List[str]]) -> str:
    """只把當事人欄位裡的名字換成角色標籤，其餘個資用 mask() 的規則。名字中間可以有換行或空白。"""
    text = text or ""
    tags = {}
    for role in ("被告", "自訴人", "代理人"):
        for name, tag in _role_tags(parties.get(role, []), role).items():
            tags.setdefault(name, tag)
    if tags:
        names = sorted(tags, key=len, reverse=True)       # 長的先比對：「王小明」不會先被「王小」吃掉
        pattern = re.compile("|".join(_GAP.join(map(re.escape, n)) for n in names))
        text = pattern.sub(lambda m: tags[re.sub(r"\s", "", m.group())], text)
    return mask(text)[0]


def _copy_cases(src: Path, out: Path) -> int:
    with closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as s, closing(sqlite3.connect(out)) as o:
        schema = s.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cases'").fetchone()[0]
        o.execute(schema)
        cols = [r[1] for r in s.execute("PRAGMA table_info(cases)")]
        rows = s.execute(f"SELECT {','.join(cols)} FROM cases ORDER BY row").fetchall()
        o.executemany(f"INSERT INTO cases VALUES ({','.join('?' * len(cols))})", rows)
        o.commit()
        return len(rows)


def build(raw: Path, src: Path, out: Path) -> Dict:
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} 已經有檔案，不覆蓋；換一個 --out 或先移走")
    out.mkdir(parents=True, exist_ok=True)
    db = out / "cases.sqlite"
    n_cases = _copy_cases(src / "cases.sqlite", db)
    with closing(sqlite3.connect(f"file:{raw}?mode=ro", uri=True)) as r, closing(sqlite3.connect(db)) as o:
        r.row_factory = sqlite3.Row
        rows = {row for (row,) in o.execute("SELECT row FROM cases")}
        o.execute("CREATE TABLE full_text (row INTEGER PRIMARY KEY, text TEXT)")
        batch, n = [], 0
        for row in r.execute("SELECT row, text, criminals, defendant, defendant_agent, plaintiff_agent, party_roles "
                             "FROM full_text_raw ORDER BY row"):
            if row["row"] not in rows:
                continue
            batch.append((row["row"], mask_by_parties(row["text"], party_lists(dict(row)))))
            n += 1
            if len(batch) >= 2000:
                o.executemany("INSERT INTO full_text VALUES (?, ?)", batch)
                batch = []
        o.executemany("INSERT INTO full_text VALUES (?, ?)", batch)
        o.commit()
    shutil.copy2(src / "index.joblib", out / "index.joblib")
    meta = json.loads((src / "meta.json").read_text(encoding="utf-8"))
    meta.update({"name": NAME, "full_text_built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "full_text": {"n_cases": n, "source": f"未遮名原文包（{raw.name}），cases 與 index 沿用 {SOURCE_NAME}",
                               "masking": "只用當事人欄位：被告（criminals、defendant）→【被告】、自訴人→【自訴人】、"
                                          "辯護人與代理人→【代理人】；不猜第三人"}})
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "README.md").write_text(
        f"# {NAME}：刑事相似判決檢索（全文只依當事人欄位遮名）\n\n"
        f"- `cases` 表與 `index.joblib` 和 `{SOURCE_NAME}` 相同（{n_cases:,} 件）\n"
        f"- `full_text` 用未遮名原文包重建（{n:,} 件），程式 `python -m retrieval.criminal_fulltext`\n"
        "- 遮名只用當事人欄位：被告→【被告】、自訴人→【自訴人】、辯護人與代理人→【代理人】，"
        "多人時編號；身分證、電話、地址等照 mask() 的規則\n"
        "- 不猜第三人（被害人、證人、告訴人沒有欄位，會留著；法院公開時已經遮過的維持原樣）\n"
        "- 內含判決內容，repo 一定要維持私人\n", encoding="utf-8")
    return {"cases": n_cases, "full_text": n, "out": str(out)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", type=Path, required=True, help="未遮名原文包（表 full_text_raw）")
    ap.add_argument("--src", type=Path, default=None, help=f"沿用 cases 與 index 的資料夾（預設 artifacts/{SOURCE_NAME}）")
    ap.add_argument("--out", type=Path, default=None, help=f"輸出資料夾（預設 artifacts/{NAME}，不能已有檔案）")
    a = ap.parse_args()
    base = Path(config.ARTIFACTS_DIR)
    print(build(a.raw, a.src or base / SOURCE_NAME, a.out or base / NAME))


if __name__ == "__main__":
    main()
