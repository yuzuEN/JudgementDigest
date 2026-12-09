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

加 --ner（retrieval.ner_criminal 的 CKIP 人名辨識結果，以 jid 對應）時，另外把辨識到、不是當事人的人名換成【關係人】
（多人時編號），輸出到 retrieval_criminal_v2_ckip。owner 的原則是「寧可少遮也不要誤遮」，篩得比民事保守：
先過民事的 masking.usable_person_names，再只留 3 個字、第一個字是姓（四個字的只收複姓與「黎氏映雪」這種越南名字）、不含毒品或法律用語、
而且在全部判決裡出現不超過 MAX_DF 件的名字（一般詞會出現在很多件，第三人的名字很少重複）；
前兩個字是一般詞開頭的（「周遭如」：「周遭」常見、卻很少是人名的開頭）也不遮。
兩個字的辨識結果一律不遮。仍然不用稱謂或姓氏表從內文猜名字。
"""
import argparse
import collections
import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import config
from retrieval.masking import _COMPOUND_SURNAMES, _YI_SURNAMES, _role_tags, by_appearance, mask, usable_person_names
from retrieval.ner_criminal import read_names

NAME = "retrieval_criminal_v2"
NAME_CKIP = "retrieval_criminal_v2_ckip"
SOURCE_NAME = "retrieval_criminal_v1"
# 人名辨識的名字在全部判決（原文）裡出現超過這麼多件就不遮：一般詞、藥名會出現在很多件
MAX_DF = 20
# 名字的前兩個字在全部判決出現的件數，是「人名辨識找到以它開頭的名字」件數的這麼多倍以上，就是一般詞開頭：
# 「周遭」1,477 件、辨識成名字只有 2 件（「併使周遭如附表」→「周遭如」）；真名的開頭「陳建」2,150／2,075 件
COMMON_PREFIX_RATIO, COMMON_PREFIX_MIN_DF = 5, 20
# 這些字出現在辨識結果裡就不是人名（藥名、罪名、程序用語、機關）
_NOT_THIRD_PARTY = re.compile(
    r"毒品|海洛|安非|非他|甲基|愷他|凱他|他命|大麻|嗎啡|古柯|搖頭|施用|施打|販賣|轉讓|持有|吸食|注射|"
    r"被告|法院|法官|檢察|判決|裁定|徒刑|罰金|拘役|緩刑|刑法|條例|公司|分局|派出所|警察|員警|證人|被害|告訴|"
    r"簡易|審判|程序|陳述|供述|筆錄|鑑定|自白|犯罪|共犯|累犯|竊盜|詐欺|洗錢|傷害|酒駕|駕駛|車輛|機車|"
    r"(?:大哥|大姐|大姊|小姐|先生|太太|老師|阿姨|老闆|哥哥|姐姐|姊姊)$")     # 「楊大哥」是稱呼，不是名字

# 人名辨識的名字第二、三個字是這些虛詞時，多半是名字黏了後面的字（「白鈞賀所騎乘」→「賀所騎」、
# 「核被告于浩所為」→「于浩所」、「吳有因而人車倒地」→「吳有因」），真名很少這樣寫，一律不遮
_GLUED_SECOND = set("所於")
_GLUED_THIRD = set("所係及因與而對將向")

# 司法人員：名字緊接在職稱後面（「法 官 李依達」「書記官 蕭妙如」「檢察官黃彥翔提起公訴」），換成職稱標籤，不當【關係人】
OFFICER_TITLES = (("審判長", "法官"), ("受命法官", "法官"), ("陪席法官", "法官"), ("法官", "法官"),
                  ("司法事務官", "司法事務官"), ("檢察事務官", "檢察事務官"), ("檢察官", "檢察官"),
                  ("書記官", "書記官"), ("通譯", "通譯"))
_TITLE_ROLE = dict(OFFICER_TITLES)
_SP = r"[ 　\n]*"
_TITLE_RE = "|".join(_SP.join(t) for t, _ in sorted(OFFICER_TITLES, key=lambda x: -len(x[0])))
# 署名區的一行：「嘉義簡易庭 法 官 李依達」「書記官 蕭妙如」；這附近沒緊接職稱的人名辨識名字當【司法人員】
_SIGNATURE_LINE = re.compile(r"(?m)^[^\n]{0,20}(?:法[ 　]*官|書[ 　]*記[ 　]*官|審[ 　]*判[ 　]*長)[ 　]+\S")
# 不靠人名辨識、照判決的固定格式找司法人員（人名辨識常漏掉署名區的名字）：
#   署名行「法 官 張瑞德」「書記官 鄭瓊琳」「審判長法 官 胡堅勤」：職稱後面空白，名字後面是行尾、空白或下一個職稱
#   「本案經檢察官黃彥翔提起公訴，檢察官毛麗雅到庭執行職務」
# 只收三、四個字的名字（兩個字的全文取代容易換到一般詞）
_HAN3 = r"([一-鿿㐀-䶿]{3,4})"
# 署名行的名字可能每個字中間有空白（「書 記 官 苗 益 槐」）
_HAN3_SPACED = r"([一-鿿㐀-䶿](?:[ 　]?[一-鿿㐀-䶿]){2,3})"
_SIGNED = re.compile(r"(?m)^[^\n]{0,20}?((?:審[ 　]*判[ 　]*長)?(?:法[ 　]*官|書[ 　]*記[ 　]*官|通[ 　]*譯))[ 　]+"
                     + _HAN3_SPACED + r"(?=[ 　]*(?:\n|$|法[ 　]*官|書[ 　]*記[ 　]*官))")
_PROSECUTOR_SENTENCE = re.compile(r"檢察官" + _HAN3 + r"(?=提起公訴|聲請簡易判決|聲請以簡易判決|追加起訴|提起自訴|到庭執行職務|偵查起訴)")
OFFICER_ROLES = ("法官", "司法事務官", "檢察事務官", "檢察官", "書記官", "通譯", "司法人員")

# 誤遮規則表（進 git，可人工維護）：fix（錯誤切分 → 正確名字）與 exclude（不是人名，不遮），可限定某件判決的 jid
FIXES_PATH = Path(__file__).with_name("ner_fixes.tsv")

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


def mask_by_parties(text: str, parties: Dict[str, List[str]], others: Iterable[str] = (),
                    officers: Optional[Dict[str, List[str]]] = None) -> str:
    """當事人欄位裡的名字換成角色標籤；officers（{職稱: 名字}，見 officer_names）換成【法官】【書記官】…；
    others（人名辨識找到的第三人，依出現順序）換成【關係人】。其餘個資用 mask() 的規則。名字中間可以有換行或空白。"""
    text = text or ""
    party_tags = {}
    for role in ("被告", "自訴人", "代理人"):
        for name, tag in _role_tags(parties.get(role, []), role).items():
            party_tags.setdefault(name, tag)
    for role in OFFICER_ROLES:
        for name, tag in _role_tags((officers or {}).get(role, []), role).items():
            party_tags.setdefault(name, tag)
    other_tags = {n: t for n, t in _role_tags(others, "關係人").items() if n not in party_tags}
    # 先換當事人與司法人員，換成私用區的記號，再換第三人：人名辨識的名字不能切進當事人的名字
    # （「賭金歸林妙賢所有」：先換「金歸林」會留下「賭【關係人】妙賢」，被告的名露出、「金」被吃掉）
    order = list(party_tags)
    text = _replace(text, {n: f"\ue000{k}\ue001" for k, n in enumerate(order)})
    text = _replace(text, other_tags)
    text = re.sub("\ue000([0-9]+)\ue001", lambda m: party_tags[order[int(m.group(1))]], text)
    return mask(text)[0]


def _replace(text: str, tags: Dict[str, str]) -> str:
    if not tags:
        return text
    names = sorted(tags, key=len, reverse=True)       # 長的先比對：「王小明」不會先被「王小」吃掉
    pattern = re.compile("|".join(_GAP.join(map(re.escape, n)) for n in names))
    return pattern.sub(lambda m: tags[re.sub(r"\s", "", m.group())], text)


def _copy_cases(src: Path, out: Path) -> int:
    with closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as s, closing(sqlite3.connect(out)) as o:
        schema = s.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cases'").fetchone()[0]
        o.execute(schema)
        cols = [r[1] for r in s.execute("PRAGMA table_info(cases)")]
        rows = s.execute(f"SELECT {','.join(cols)} FROM cases ORDER BY row").fetchall()
        o.executemany(f"INSERT INTO cases VALUES ({','.join('?' * len(cols))})", rows)
        o.commit()
        return len(rows)


def candidate_names(names: Iterable[str]) -> List[str]:
    """人名辨識的結果裡，保守地可以當第三人名字的（還沒看出現件數）。
    民事的 usable_person_names 不給 rare_two_char、common_words：兩個字的、名字中間有「伊」的都不收。"""
    return [n for n in usable_person_names(names, set(), None)
            if (len(n) == 3 and n[0] in _YI_SURNAMES or len(n) == 4 and _four_char_name(n))
            and not _NOT_THIRD_PARTY.search(n) and not _glued(n)]


def _glued(n: str) -> bool:
    return n[1] in _GLUED_SECOND or (len(n) == 3 and n[2] in _GLUED_THIRD)


def load_fixes(path: Path = FIXES_PATH) -> List[Dict[str, str]]:
    """讀誤遮規則表（tab 分隔，# 開頭是註解）：type、name、replacement、jid、note。"""
    rules = []
    if not path.exists():
        return rules
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        cols = (line.split("\t") + [""] * 5)[:5]
        if cols[0] == "type":
            continue
        kind, name, repl, jid, note = (c.strip() for c in cols)
        if kind not in ("fix", "exclude") or not name or (kind == "fix" and not repl):
            raise ValueError(f"{path} 的規則格式不對：{line!r}")
        rules.append({"type": kind, "name": name, "replacement": repl, "jid": jid, "note": note})
    return rules


def apply_fixes(names: Iterable[str], jid: str, rules: List[Dict[str, str]]) -> "tuple[List[str], set]":
    """套誤遮規則表：exclude 的名字拿掉；fix 的名字換成正確的名字。回傳（名字, fix 換上的名字）。
    fix 換上的名字是人工確認過的，之後不再經過出現件數等篩選（見 third_parties 的 forced）。"""
    out, forced = [], set()
    for n in names:
        rule = next((r for r in rules if r["name"] == n and r["jid"] in ("", jid)), None)
        if rule is None:
            out.append(n)
        elif rule["type"] == "fix":
            out.append(rule["replacement"])
            forced.add(rule["replacement"])
    return out, forced


def officer_names(text: str, names: Iterable[str], parties: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """人名辨識的名字裡，判決裡緊接在職稱後面的（「法 官 李依達」「檢察官黃彥翔」）→ {職稱: [名字]}；
    沒緊接職稱、但出現在署名區那一行附近的 →「司法人員」。當事人不算。"""
    party = [n for ns in parties.values() for n in ns]
    names = [n for n in dict.fromkeys(names) if not any(n in p or p in n for p in party)]
    found: Dict[str, str] = {}
    flat = re.sub(r"[ 　]*\n[ 　]*", "", text)
    structural = [(re.sub(r"[ 　]", "", m.group(2)), _TITLE_ROLE[re.sub(r"\s", "", m.group(1)).replace("審判長", "") or "法官"]) for m in _SIGNED.finditer(text)]
    structural += [(m.group(1), "檢察官") for m in _PROSECUTOR_SENTENCE.finditer(flat)]
    for n, role in structural:
        if "○" not in n and not any(n in p or p in n for p in party) and not _NOT_THIRD_PARTY.search(n):
            found.setdefault(n, role)
    for n in names:
        if n in found:
            continue
        m = re.search("(" + _TITLE_RE + ")" + _SP + _GAP.join(map(re.escape, n)), text)
        if m:
            found[n] = _TITLE_ROLE[re.sub(r"\s", "", m.group(1))]
    # 署名區：從署名那一行開頭到後面 60 字（同一行的其他名字、折到下一行的通譯等），不往前看，免得抓到本文最後一句的證人
    windows = [text[m.start():m.end() + 60] for m in _SIGNATURE_LINE.finditer(text)]
    for n in names:
        if n not in found and any(re.search(_GAP.join(map(re.escape, n)), w) for w in windows):
            found[n] = "司法人員"
    out: Dict[str, List[str]] = {}
    for n in by_appearance(list(found), text):
        out.setdefault(found[n], []).append(n)
    return out


def _four_char_name(n: str) -> bool:
    """四個字的辨識結果多半是三個字的名字黏了前後的字（「案經許王欽訴由」→「許王欽訴」、「與郭文忠達成和解」→「郭文忠達」），
    遮掉會吃掉句子裡的字。只收複姓（「歐陽芷伊」）和越南名字（「黎氏映雪」）；冠夫姓（「雷吳阿桂」）寧可不遮。"""
    return n[:2] in _COMPOUND_SURNAMES or (n[0] in _YI_SURNAMES and n[1] == "氏")


def name_document_frequency(names: Iterable[str], texts: Iterable[str]) -> Dict[str, int]:
    """每個名字出現在幾件判決（去掉換行後比對）。"""
    names = set(names)
    lengths = sorted({len(n) for n in names})
    df = dict.fromkeys(names, 0)
    for t in texts:
        t = re.sub(r"\s", "", t or "")
        for n in {t[i:i + k] for k in lengths for i in range(len(t) - k + 1)} & names:
            df[n] += 1
    return df


def allowed_names(cands: Iterable[str], df: Dict[str, int], prefix_name_docs: Dict[str, int]) -> set:
    """可以遮的名字：在全部判決出現不超過 MAX_DF 件，而且前兩個字不是一般詞的開頭（見 COMMON_PREFIX_RATIO）。
    df：名字與前兩個字在全部判決出現的件數；prefix_name_docs：人名辨識找到以某兩個字開頭的名字的件數。"""
    common = {b for b, k in prefix_name_docs.items()
              if df.get(b, 0) >= COMMON_PREFIX_MIN_DF and df.get(b, 0) >= COMMON_PREFIX_RATIO * k}
    return {n for n in cands if df.get(n, 0) <= MAX_DF and n[:2] not in common}


def third_parties(names: Iterable[str], text: str, parties: Dict[str, List[str]],
                  allowed: Optional[set] = None, forced: Iterable[str] = ()) -> List[str]:
    """人名辨識的結果 → 要換成【關係人】的名字（依在全文出現的順序）。
    當事人、當事人名字的一部分不算；allowed（出現件數不超過 MAX_DF 的名字）給了時只留裡面的。
    forced：誤遮規則表 fix 換上的名字，人工確認過，不經過篩選。"""
    names = list(names)
    forced = [n for n in forced if n in names]
    party = [n for ns in parties.values() for n in ns]
    kept = [n for n in candidate_names(names) if allowed is None or n in allowed] + forced
    kept = [n for n in dict.fromkeys(kept) if not any(n in p or p in n for p in party)]
    return by_appearance(kept, text, party)


def build(raw: Path, src: Path, out: Path, ner: Optional[Path] = None, fixes: Path = FIXES_PATH) -> Dict:
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} 已經有檔案，不覆蓋；換一個 --out 或先移走")
    out.mkdir(parents=True, exist_ok=True)
    db = out / "cases.sqlite"
    n_cases = _copy_cases(src / "cases.sqlite", db)
    found, allowed, n_others, n_officers = {}, None, 0, 0
    rules = load_fixes(fixes) if ner is not None else []
    if ner is not None:
        found = read_names(ner)
        fixed = {j: apply_fixes(v, j, rules) for j, v in found.items()}
        with closing(sqlite3.connect(f"file:{raw}?mode=ro", uri=True)) as r:
            missing = sum(1 for (j,) in r.execute("SELECT jid FROM full_text_raw") if j not in found)
            if missing:
                raise SystemExit(f"{ner} 少了 {missing:,} 件的人名辨識結果，先用 retrieval.ner_criminal 補跑")
            # 名字要看在全部判決裡出現幾件：一般詞、藥名會出現在很多件
            per_doc = [set(candidate_names(v)) for v, _ in fixed.values()]
            cands = set().union(*per_doc)
            prefixes = {n[:2] for n in cands}
            df = name_document_frequency(cands | prefixes, (t for (t,) in r.execute("SELECT text FROM full_text_raw")))
            allowed = allowed_names(cands, df, collections.Counter(p for v in per_doc for p in {n[:2] for n in v}))
    with closing(sqlite3.connect(f"file:{raw}?mode=ro", uri=True)) as r, closing(sqlite3.connect(db)) as o:
        r.row_factory = sqlite3.Row
        rows = {row for (row,) in o.execute("SELECT row FROM cases")}
        o.execute("CREATE TABLE full_text (row INTEGER PRIMARY KEY, text TEXT)")
        batch, n = [], 0
        for row in r.execute("SELECT row, jid, text, criminals, defendant, defendant_agent, plaintiff_agent, party_roles "
                             "FROM full_text_raw ORDER BY row"):
            if row["row"] not in rows:
                continue
            parties = party_lists(dict(row))
            officers, others = {}, []
            if ner is not None:
                names, forced = fixed[row["jid"]]
                # 司法人員不看出現件數（法官、書記官的名字會出現在很多件判決），只要緊接職稱或在署名區
                officers = officer_names(row["text"], candidate_names(names), parties)
                done = {n for ns in officers.values() for n in ns}
                others = [n for n in third_parties(names, row["text"], parties, allowed, forced) if n not in done]
            n_others += bool(others)
            n_officers += bool(officers)
            batch.append((row["row"], mask_by_parties(row["text"], parties, others, officers)))
            n += 1
            if len(batch) >= 2000:
                o.executemany("INSERT INTO full_text VALUES (?, ?)", batch)
                batch = []
        o.executemany("INSERT INTO full_text VALUES (?, ?)", batch)
        o.commit()
    shutil.copy2(src / "index.joblib", out / "index.joblib")
    meta = json.loads((src / "meta.json").read_text(encoding="utf-8"))
    name = NAME_CKIP if ner is not None else NAME
    masking = ("當事人欄位：被告（criminals、defendant）→【被告】、自訴人→【自訴人】、辯護人與代理人→【代理人】；"
               + (f"CKIP 人名辨識（{ner.name}）找到的其他人名→【關係人】（3–4 字、姓開頭、出現不超過 {MAX_DF} 件）"
                  if ner is not None else "不猜第三人"))
    meta.update({"name": name, "full_text_built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "full_text": {"n_cases": n, "n_cases_with_third_party": n_others, "n_cases_with_officers": n_officers,
                               "fix_rules": len(rules),
                               "source": f"未遮名原文包（{raw.name}），cases 與 index 沿用 {SOURCE_NAME}",
                               "masking": masking}})
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "README.md").write_text(
        f"# {name}：刑事相似判決檢索（全文{'依當事人欄位＋人名辨識' if ner is not None else '只依當事人欄位'}遮名）\n\n"
        f"- `cases` 表與 `index.joblib` 和 `{SOURCE_NAME}` 相同（{n_cases:,} 件）\n"
        f"- `full_text` 用未遮名原文包重建（{n:,} 件），程式 `python -m retrieval.criminal_fulltext`\n"
        "- 當事人欄位：被告→【被告】、自訴人→【自訴人】、辯護人與代理人→【代理人】，"
        "多人時編號；身分證、電話、地址等照 mask() 的規則\n"
        + ("- 第三人：CKIP 人名辨識找到、不是當事人的名字換成【關係人】（先過民事 usable_person_names，"
           f"再只留 3–4 字、姓開頭、不含毒品法律用語、在全部判決出現不超過 {MAX_DF} 件的），"
           f"{n_others:,} 件有；人名辨識漏掉的仍會留著\n"
           "- 司法人員：緊接職稱的名字換成【法官】【書記官】【檢察官】…，署名區其他的換成【司法人員】"
           f"（{n_officers:,} 件）；誤遮規則表 retrieval/ner_fixes.tsv（{len(rules)} 條）\n" if ner is not None else
           "- 不猜第三人（被害人、證人、告訴人沒有欄位，會留著；法院公開時已經遮過的維持原樣）\n") +
        "- 內含判決內容，repo 一定要維持私人\n", encoding="utf-8")
    return {"cases": n_cases, "full_text": n, "with_third_party": n_others, "with_officers": n_officers,
            "fix_rules": len(rules), "out": str(out)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", type=Path, required=True, help="未遮名原文包（表 full_text_raw）")
    ap.add_argument("--src", type=Path, default=None, help=f"沿用 cases 與 index 的資料夾（預設 artifacts/{SOURCE_NAME}）")
    ap.add_argument("--out", type=Path, default=None,
                    help=f"輸出資料夾（預設 artifacts/{NAME}，有 --ner 時 {NAME_CKIP}；不能已有檔案）")
    ap.add_argument("--ner", type=Path, default=None, help="retrieval.ner_criminal 的輸出（.jsonl）；給了才遮第三人")
    a = ap.parse_args()
    base = Path(config.ARTIFACTS_DIR)
    out = a.out or base / (NAME_CKIP if a.ner else NAME)
    print(build(a.raw, a.src or base / SOURCE_NAME, out, a.ner))


if __name__ == "__main__":
    main()
