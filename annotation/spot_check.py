"""
v0.5 的驗證（沒有法律專業人員時的做法，見手冊第七節）：

  export  1. 模型三次的自身一致性
          2. 隨機樣本中各標籤的比例（多數決）
          3. 各標籤的「引文錨定率」：引文是否含該標籤的動作用語（規則 10，程式自動檢查）
          4. CONCL 的方向和判決結果（cases.outcome）比對（v0.5 新增，程式自動檢查）：
               判決敗訴，卻標了「有理由」或「一部有理由」 → 衝突
               判決勝訴，卻標了「無理由」或「一部有理由」 → 注意
             這只是提示：「有理由」可能指反訴或被告的抗辯，一定要人工確認
          5. 輸出抽查表：RULE、SUB、CONCL、EV、PROC、DAM、EXP 各挑最多 n 段「模型標了該標籤」的單位，
             由人工判斷：(a) 標籤是否符合手冊 (b) 引文是不是包含完成該動作的用語
  score   讀回填好的抽查表：各標籤的精確度、引文正確率（95% Wilson 信賴區間），
          以及程式的引文檢查與人工判斷的一致程度

抽查只能估「精確度」（模型標出來的對不對），不能估「召回率」（模型漏標多少）。

用法：
    python -m annotation.spot_check export            # → artifacts/annotation_civil_v7/抽查表_v0.9.xlsx
    python -m annotation.spot_check score             # 讀回填好的抽查表
"""
import argparse
import collections
import itertools
import math
import random
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config  # noqa: E402
from annotation.cues import CUES, INTEREST_SERVICE, quote_anchored  # noqa: E402
from annotation.annotate import DOMAINS, detect_domain, resolve_quote  # noqa: E402
from annotation.quotes import why_not_found  # noqa: E402
from annotation.prompts_v6 import MANUAL_VERSION, PROMPT_VERSION  # noqa: E402
from annotation.sample import OUT_NAME  # noqa: E402

OUT_DIR = config.ARTIFACTS_DIR / OUT_NAME
SHEET_NAME = f"抽查表_{MANUAL_VERSION}.xlsx"
CHECK_LABELS = ("RULE", "SUB", "CONCL", "EV", "PROC", "DAM", "EXP")
# 刑事（sample_criminal.py 抽的）：量刑 SENT 和證據能力 ADM 取代 CONCL、DAM；第一次抽查，每類都完整抽 --n 個
CHECK_LABELS_CRIMINAL = ("RULE", "SUB", "SENT", "EV", "PROC", "ADM", "EXP")
# 每個標籤優先從哪一批抽：稀有的從加抽批，常見的從隨機批
PREFER_BATCH = {"RULE": "random", "SUB": "enriched:SUB", "CONCL": "random", "EV": "random", "PROC": "random",
                "DAM": "enriched:DAM", "EXP": "enriched:EXP"}
# v0.6：規則沒改的標籤只做回歸檢查（每類 10 個），確認沒有變差；其他照 --n 完整抽查
# v0.7：EV、EXP 規則有改、SUB 會接收原本多標的 EV → 抽滿；PROC 只補爭點效，和 RULE、CONCL、DAM 一樣做回歸
# v0.8：同 v0.7（EV、EXP、SUB 抽滿）；DAM 的方向、PROC 的送達與引文在回歸頁一併檢查
# v0.9：網站有顯示的 CONCL、DAM 改抽 17 個（全對時 95% 下界 0.816，才能說達標；10 個全對也只有 0.722）；
#       RULE、PROC 網站不顯示，維持 10 個，只看有沒有變差
REGRESSION = {"RULE": 10, "CONCL": 17, "DAM": 17, "PROC": 10}
# v0.9：民事 PROC 的回歸頁幾乎都是假執行、訴訟費用的套語（v0.8：10 筆裡 9 筆），新規則（送達、訴之聲明、爭點效、逾時提出）驗證不到。
# 引文符合 ROUTINE_PROC 的算例行；回歸頁先放最多 PROC_NONROUTINE 筆非例行的，其餘照原本的順序。
ROUTINE_PROC = re.compile(r"假執行|擔保|訴訟費用|失所(?:依附|附麗|依據|依憑)")
PROC_NONROUTINE = 3
WIN = ("勝訴", "確認勝訴")
LOSE = ("敗訴",)
VERDICTS = ("符合", "不符合", "不確定")
QUOTE_VERDICTS = ("正確", "錯誤")
HEADERS = ["sample_id", "批次", "標籤", "傾向／方向", "引文", "完整範圍", "待標段落", "線索", "引文錨定（自動）",
           "判決結果比對", "判定", "引文判定", "備註", "套語"]
# v0.14c：「套語」欄讓抽查者標出幾乎逐字重複的固定寫法（販毒營利、人頭帳戶的預見可能性）。
# 這類段落判「符合」沒錯，但在加抽批裡很多，會讓精確度看起來比較高；score 另外列出排除套語後的精確度。
# 放在最後一欄，舊版（13 欄）的抽查表照樣讀得到。
FORMULAIC = ("是",)
COL = {h: i for i, h in enumerate(HEADERS)}
# 刑事：已達標、規則沒改的只抽 10 個做回歸檢查；規則有改的抽滿。
# v0.11c：PROC 抽滿，由 PROC_C4 加抽補上，驗證 C4（不受理 10/10）。
# v0.12c：EV、EXP、SUB 規則有改；SENT 在 v0.11c 達標、規則沒改 → 回歸；PROC 抽滿，放得進 PROC_302（免訴）的加抽
# v0.13c：EV（不另拆 EV）、SUB（結果套入要件）抽滿；PROC 抽滿，繼續累積免訴；EXP 不顯示、只做回歸；
#         SENT、RULE、ADM 回歸（ADM 只補一句抽象見解的規則）
# v0.14c：EV、SUB（主觀犯意 → EV）抽滿；EXP 補了兩個公式、加了套語欄 → 抽滿；PROC 抽滿（累積免訴）
REGRESSION_CRIMINAL = {"RULE": 10, "SENT": 10, "ADM": 10}


def pick_version(con: sqlite3.Connection, domain: str, wanted: str = None) -> tuple:
    """(手冊版本, prompt 版本)：有指定（--prompt-version）就用指定的；否則資料庫裡有該領域目前的 prompt 版本就用它；
    沒有就用最近一次標註的版本（例如刑事 v1 只有 p6.0；v3 同時有 p6.2c、p6.3c），一筆標註都沒有才用目前版本。"""
    current = DOMAINS[domain]["prompt_version"]
    found = [r[0] for r in con.execute("SELECT DISTINCT prompt_version FROM annotations")]
    latest = con.execute("SELECT prompt_version FROM annotations ORDER BY id DESC LIMIT 1").fetchone()
    version = wanted or (current if current in found or not latest else latest[0])
    row = con.execute("SELECT manual_version FROM annotations WHERE prompt_version = ? LIMIT 1", (version,)).fetchone()
    return (row[0] if row else DOMAINS[domain]["manual_version"]), version


def load_runs(con: sqlite3.Connection, prompt_version: str = PROMPT_VERSION) -> dict:
    """{sample_id: {run_no: {label: (polarity, quote)}}}；同一段同時有 NONE 和其他標籤時去掉 NONE。"""
    runs = collections.defaultdict(lambda: collections.defaultdict(dict))
    for sid, run, label, pol, quote in con.execute(
            "SELECT sample_id, run_no, label, polarity, quote FROM annotations WHERE prompt_version = ?",
            (prompt_version,)):
        runs[sid][run][label] = (pol, quote)
    for rr in runs.values():
        for labels in rr.values():
            if len(labels) > 1:
                labels.pop("NONE", None)
    return runs


def majority(rr: dict) -> set:
    """超過半數的 run 出現的標籤（三次就是至少兩次）。"""
    need = len(rr) // 2 + 1
    cnt = collections.Counter(l for labels in rr.values() for l in labels)
    m = {l for l, k in cnt.items() if k >= need}
    if len(m) > 1:
        m.discard("NONE")
    return m or {"NONE"}


def first_quote(rr: dict, label: str) -> tuple:
    """多數決標籤在最早一次 run 的 (polarity, quote)。"""
    return next((rr[r][label] for r in sorted(rr) if label in rr[r]), (None, ""))


def concl_directions(con: sqlite3.Connection, prompt_version: str = PROMPT_VERSION) -> dict:
    """
    {sample_id: 多數決的 CONCL 方向集合}。
    一個單位可能有好幾筆 CONCL（本金有理由、利息一部有理由），load_runs 每個標籤只留一筆，
    所以這裡另外讀：某個方向在超過半數的 run 出現才算。
    """
    seen = collections.defaultdict(lambda: collections.defaultdict(set))   # sid -> 方向 -> {run}
    runs = collections.defaultdict(set)
    for sid, run, label, pol in con.execute(
            "SELECT sample_id, run_no, label, polarity FROM annotations WHERE prompt_version = ?",
            (prompt_version,)):
        runs[sid].add(run)
        if label == "CONCL" and pol:
            seen[sid][pol].add(run)
    return {sid: {d for d, rs in dirs.items() if len(rs) >= len(runs[sid]) // 2 + 1}
            for sid, dirs in seen.items()}


def outcome_flag(outcome, directions) -> str:
    """CONCL 方向和判決結果比對：衝突／注意／一致；沒有判決結果或沒有方向時回傳空字串。"""
    if not outcome or not directions:
        return ""
    if outcome in LOSE and directions & {"有理由", "一部有理由"}:
        return "衝突"
    if outcome in WIN and directions & {"無理由", "一部有理由"}:
        return "注意"
    return "一致"


def wilson(k: int, n: int, z: float = 1.96) -> tuple:
    """比例 k/n 的 Wilson 信賴區間。小樣本、比例接近 0 或 1 時比常態近似穩定。"""
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (centre - half, centre + half)


def export(db: Path, out: Path, n_per_label: int, seed: int, full: bool = False, prompt_version: str = None) -> None:
    """full：每類都抽滿 n_per_label（不做回歸檢查的減量）；prompt_version：指定要匯出的版本（預設見 pick_version）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    with closing(sqlite3.connect(db)) as con:   # Windows 不能刪除還開著的資料庫檔
        domain = detect_domain(con)
        criminal = domain == "criminal"
        manual_version, prompt_version = pick_version(con, domain, prompt_version)
        runs = load_runs(con, prompt_version)
        concl = concl_directions(con, prompt_version)
        paras = {r[0]: r[1:3] for r in con.execute("SELECT sample_id, batch, para_text FROM paragraphs")}
        outcomes = {r[0]: r[1] for r in con.execute("SELECT sample_id, outcome FROM paragraphs")}
        first_basis = {}
        for sid, sub in con.execute("SELECT sample_id, subtype FROM annotations WHERE label = 'EV' "
                                    "AND prompt_version = ? AND subtype IS NOT NULL ORDER BY run_no, id",
                                    (prompt_version,)):
            first_basis.setdefault(sid, sub)
    if not runs:
        print(f"還沒有 {prompt_version} 的標註結果。")
        return
    labels = CHECK_LABELS_CRIMINAL if criminal else CHECK_LABELS
    regression = {} if full else (REGRESSION_CRIMINAL if criminal else REGRESSION)
    sample_batch = "criminal-random" if criminal else "random"
    if criminal:
        print("== 刑事（判決導讀的證據、論罪科刑段落）==")
    print(f"手冊 {manual_version}、prompt {prompt_version}")

    # 1. 模型自身一致性
    run_ids = sorted({r for rr in runs.values() for r in rr})
    print("== 模型三次的一致性（標籤集合完全相同）==")
    for a, b in itertools.combinations(run_ids, 2):
        both = [s for s in runs if a in runs[s] and b in runs[s]]
        same = sum(set(runs[s][a]) == set(runs[s][b]) for s in both)
        print(f"  run{a} vs run{b}：{same}/{len(both)} = {same / max(len(both), 1):.1%}")

    # 2. 隨機樣本中的比例
    maj = {s: majority(rr) for s, rr in runs.items()}
    rand = [s for s in maj if paras.get(s, ("",))[0] == sample_batch]
    print(f"\n== 隨機樣本（{len(rand)} 段）中各標籤的比例（多數決）==")
    cnt = collections.Counter(l for s in rand for l in maj[s])
    for label, k in cnt.most_common():
        lo, hi = wilson(k, len(rand))
        print(f"  {label:<7} {k:>4} 段　{k / len(rand):6.1%}　95% CI [{lo:.1%}, {hi:.1%}]")

    # 3. 引文錨定率（全部樣本、多數決標籤）
    print("\n== 引文錨定率：引文含該標籤的動作用語（規則 10，程式自動檢查）==")
    for label in labels:
        checks = [quote_anchored(label, first_quote(runs[s], label)[1]) for s in maj if label in maj[s]]
        checks = [c for c in checks if c is not None]
        if checks:
            k = sum(checks)
            print(f"  {label:<5} {k}/{len(checks)} = {k / len(checks):.1%}")

    # 4. CONCL 方向和判決結果比對（全部樣本）
    flags = {s: outcome_flag(outcomes.get(s), concl.get(s, set())) for s in maj if "CONCL" in maj[s]}
    fc = collections.Counter(f for f in flags.values())
    if not criminal:   # 刑事沒有 CONCL
        print(f"\n== CONCL 方向和判決結果比對（{len(flags)} 個單位）==")
        print(f"  一致 {fc['一致']}　注意 {fc['注意']}　衝突 {fc['衝突']}　無法比對 {fc['']}")
        for s in sorted(k for k, f in flags.items() if f == "衝突"):
            print(f"  衝突 sample_id {s}：判決 {outcomes.get(s)}，CONCL 方向 {sorted(concl.get(s, set()))}")

    # 5. 抽查表
    rng = random.Random(seed)
    wb = Workbook()
    ws = wb.active
    ws.title = "填寫說明"
    for i, line in enumerate([
        f"抽查表（手冊 {manual_version}、prompt {prompt_version}）",
        "每一列是模型（三次多數決）標了某個標籤的論點單位。請依手冊的定義判斷兩件事：",
        "「判定」：這個標籤對不對？選 符合／不符合／不確定。不確定的請在備註寫原因。",
        "「引文判定」：只在判定為「符合」時填。引文有沒有包含完成該動作的用語（規則 10）？選 正確／錯誤。",
        "　例：EV 的引文應包含「堪信原告之主張為真實」這類評價，不能只有「業據提出借據等件為證」這類列舉。",
        "「引文錨定（自動）」是程式檢查引文有沒有動作用語，只是提示，請以你自己的判斷為準。",
        "「線索」欄：單位裡有沒有手冊列出的線索。有線索不代表一定對，沒線索也不代表一定錯。",
        "CONCL 是新標籤（請求判斷）：法院對請求下結論（為有理由、應予准許、應予駁回）。也請檢查「傾向／方向」對不對。",
        "「判決結果比對」只在 CONCL 頁有值：衝突＝判決敗訴卻標有理由；注意＝判決勝訴卻標無理由。可能是反訴或抗辯，請看原文。",
        "v0.6：引文超過 100 字時寫成「開頭〔略〕結尾」，「完整範圍」欄是程式還原的整段。引文判定請看完整範圍：結尾有沒有完成動作的用語。",
        "v0.6：EXP 改成看功能（以一般經驗、常情、社會通念為判斷依據），不限特定用語；只有明顯不是在講經驗法則的才判不符合。",
("刑事：SENT＝有寫出裁量理由的量刑、沒收、保安處分（審酌、衡酌、過苛、刑罰反應力薄弱⋯⋯）；"
         "必減、應沒收、沒寫理由就套用的「得」減、依法不能沒收（非被告所有、已發還、已滅失）→ SUB；累犯：構成 SUB、加重 SENT。"
         "ADM＝證據能力（傳聞法則、同意作為證據），"
         "和「可不可信」的 EV 分開。只說證人無恩怨、無構陷動機 → EV，不是 EXP；罪數公式、只有「悖於常情」標記詞 → 不是 EXP。"
         "法律效果段落裡只列出前案紀錄表、函文 → 不是 EV。"
         "EV 的傾向是有利被告／不利被告／中性。"
         "v0.9c：法律效果段落裡的事實來源句（業據⋯⋯陳明在卷）不是 EV；只泛稱§57、一切情狀的量刑套語不是 SENT；"
         "物的性質、生理知識是 UNC、邏輯矛盾是 EV，講「人」的一般經驗才是 EXP。"
         "v0.11c：鑑定數值套入法定標準是 SUB；保安處分的危險性判斷、必減免二選一有具體因素才是 SENT；"
         "法律要件的固定公式（罪數、加重結果犯的預見可能性、猥褻定義）不是 EXP；上訴教示是 NONE。"
         "v0.12c：計算結果套入法定標準是 SUB；緩刑段落只列要件事實來源不另標；EV 引文要取到評價句；"
         "EV 傾向：採信控方證人 → 不利被告；「衡諸常情」接法律名詞的定義（兇器、侮辱）是 SUB；"
         "針對特定被害人的情緒推理是 EV；市場行情是 UNC。"
         "v0.13c：同一段已標 SUB 或 SENT 時，只列事實來源、套入鑑定或身分文件結果、認定量刑因素（含§59、減免、自首段落）不另標 EV；"
         "在不同證據之間取捨、推出有爭議的事實（自首時是否已發覺）仍是 EV；只引用抽象見解、還沒套到本案證據不是 ADM。"
         "v0.14c：被告的故意、意圖、犯意從證據推出來 → EV，不另標 SUB（過失仍是 SUB）；"
         "恐嚇的「足使人心生畏懼」、相當因果關係的「依通常經驗法則，在一般情形下足致」是法律公式 → SUB，不是 EXP。"
         "EV、SUB、EXP、PROC 各抽 25 個（PROC 含免訴的加抽，可能抽不滿）；RULE、SENT、ADM 各 10 個（回歸檢查）。")
        if criminal else
        ("v0.7：列舉證據（有⋯⋯可參／可證／附卷可查）之後直接涵攝，沒有評價證據 → 只標 SUB 或 CONCL，不是 EV；"
         "「足認」「足證」後面接的是法律要件 → SUB。只隱含常理的證詞評價（所述對己不利）→ EV，不是 EXP；"
         "常理接法律評價（約定是否允當）→ 不是 EXP。爭點效 → PROC。CL 包含大法官解釋、憲法法庭判決。"
         "v0.8：證據或計算推出法律要件（違約、無資力）→ SUB；採信一方抗辯 → EV。判斷送達合不合法 → PROC；訴之聲明不是 PROC。"
         "出現「逾此部分之請求」→ DAM 方向是酌減（回歸頁請一併看方向）。"
         "EXP 照民事自己的規則判：只有標記詞（衡情、與常情有違）拿來推論事實仍算 EXP；"
         "常情後面接的是法律評價或法律主張（允當、由誰負擔、是否瑕疵）不算；講制度不算；不要套用刑事 C8。"
         "v0.9：常情的結論是法律要件或法律評價（貶損、過失、得以避免、顯失公平、合理）→ 不是 EXP；"
         "解釋契約、探求真意時用的常情 → 不是 EXP（解釋契約是 SUB）。列舉證據後接確認利益 → PROC；比對法規標準 → SUB、比對市場行情 → EV；"
         "評價證言可信度的 basis 是明示評價。引文必須是法院自己完成判斷的句子（不是判例原文、當事人主張、套語、列舉證據）。"
         "轉述不起訴處分 → NONE。"
         "SUB、EV、EXP 各抽 25 個；CONCL、DAM 各 17 個；RULE、PROC 各 10 個（回歸；PROC 先放至多 3 筆非假執行、非訴訟費用的段落）。"),
        "「套語」欄：幾乎逐字重複的固定寫法（例如販毒「衡情設若無利可圖」、人頭帳戶「一般人依其社會生活經驗⋯⋯當有所預見」），"
        "請選「是」；判定照常填。score 會另外列出排除套語後的精確度。",
        "EV 的「傾向／方向」後面括號是 basis（明示評價／依證據推論）。",
        "只判斷「標出來的對不對」，不用找漏標的。",
    ], start=1):
        ws.cell(i, 1, line).font = Font(bold=(i == 1), size=14 if i == 1 else 11)
    ws.column_dimensions["A"].width = 120

    widths = [10, 16, 8, 16, 36, 60, 80, 8, 12, 12, 10, 10, 30, 8]
    fill = PatternFill("solid", fgColor="FFDDDDDD")
    for label in labels:
        ws = wb.create_sheet(label)
        for j, (h, w) in enumerate(zip(HEADERS, widths), start=1):
            c = ws.cell(1, j, h)
            c.font, c.fill = Font(bold=True), fill
            ws.column_dimensions[get_column_letter(j)].width = w
        ws.freeze_panes = "A2"
        cand = [s for s in maj if label in maj[s]]
        prefer = sample_batch if criminal else PREFER_BATCH[label]
        pref = [s for s in cand if paras[s][0] == prefer]
        rest = [s for s in cand if paras[s][0] != prefer]
        rng.shuffle(pref)
        rng.shuffle(rest)
        order = pref + rest
        if label == "PROC" and not criminal and label in regression:
            unusual = [s for s in order if not ROUTINE_PROC.search(first_quote(runs[s], label)[1] or "")][:PROC_NONROUTINE]
            order = unusual + [s for s in order if s not in unusual]
        chosen = order[:regression.get(label, n_per_label)]
        for i, s in enumerate(sorted(chosen), start=2):
            batch, text = paras[s]
            pol, quote = first_quote(runs[s], label)
            if label == "CONCL":
                dirs = concl.get(s, set())
                pol = "、".join(sorted(dirs)) if dirs else pol
                versus = outcome_flag(outcomes.get(s), dirs)
                versus = f"{versus}（判決{outcomes.get(s)}）" if versus else ""
            else:
                versus = ""
            if label == "EV":
                basis = first_basis.get(s)
                pol = f"{pol}（{basis}）" if basis else pol
            if label == "PROC":
                hint = "利息起算" if INTEREST_SERVICE.search(text) else ""
            else:
                hint = "有" if label in CUES and CUES[label].search(text) else ("無" if label in CUES else "")
            anchored = quote_anchored(label, quote)
            anchored = "" if anchored is None else ("是" if anchored else "否")
            span = resolve_quote(quote, text, label) if quote else None
            full = text[span[0]:span[1]] if span else f"（找不到：{why_not_found(quote, text, label)}）"
            for j, v in enumerate([s, batch, label, pol, quote, full, text, hint, anchored, versus, None, None, None, None],
                                  start=1):
                ws.cell(i, j, v).alignment = Alignment(wrap_text=True, vertical="top")
            ws.row_dimensions[i].height = 110
        last = max(len(chosen) + 1, 2)
        cv, cq = get_column_letter(COL["判定"] + 1), get_column_letter(COL["引文判定"] + 1)
        dv = DataValidation(type="list", formula1='"' + ",".join(VERDICTS) + '"', allow_blank=True)
        dv.add(f"{cv}2:{cv}{last}")
        dq = DataValidation(type="list", formula1='"' + ",".join(QUOTE_VERDICTS) + '"', allow_blank=True)
        dq.add(f"{cq}2:{cq}{last}")
        cf = get_column_letter(COL["套語"] + 1)
        df = DataValidation(type="list", formula1='"' + ",".join(FORMULAIC) + '"', allow_blank=True)
        df.add(f"{cf}2:{cf}{last}")
        ws.add_data_validation(dv)
        ws.add_data_validation(dq)
        ws.add_data_validation(df)
        print(f"  抽查表 {label}：{len(chosen)} 段（模型標了 {len(cand)} 段）")

    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    print(f"\n已輸出 {out}")


def score(sheet: Path) -> None:
    from openpyxl import load_workbook
    wb = load_workbook(sheet, read_only=True)   # 唯讀模式會一直開著檔案，最後要 close
    print("== 精確度（模型標出來的，人工判定符合的比例；不確定與未填不計入）==")
    quote_rows = {}
    for label in [x for x in wb.sheetnames if x in CHECK_LABELS + CHECK_LABELS_CRIMINAL]:
        rows = [r for r in wb[label].iter_rows(min_row=2, values_only=True) if r and r[0] is not None]
        verdicts = [r[COL["判定"]] for r in rows]
        ok, bad, unsure = (sum(v == x for v in verdicts) for x in VERDICTS)
        blank = sum(v is None for v in verdicts)
        head = f"  {label:<5} 符合 {ok}／不符合 {bad}／不確定 {unsure}／未填 {blank}　"
        quote_rows[label] = [r for r in rows if r[COL["判定"]] == "符合"]
        n = ok + bad
        if n == 0:
            print(head + "尚未判定")
            continue
        lo, hi = wilson(ok, n)
        print(head + f"精確度 {ok / n:.4f}　95% CI [{lo:.4f}, {hi:.4f}]")
        # 套語欄（v0.14c 起；舊表沒有這一欄）：另外列出排除套語後的精確度，以及依批次分開的數字
        formulaic = [r for r in rows if len(r) > COL["套語"] and r[COL["套語"]] in FORMULAIC]
        if formulaic:
            rest = [r[COL["判定"]] for r in rows if r not in formulaic]
            ok2, n2 = sum(v == "符合" for v in rest), sum(v in ("符合", "不符合") for v in rest)
            if n2:
                lo2, hi2 = wilson(ok2, n2)
                print(f"  {'':<5} 排除套語 {len(formulaic)} 筆：{ok2}/{n2} = {ok2 / n2:.4f}　95% CI [{lo2:.4f}, {hi2:.4f}]")
        batches = sorted({r[COL["批次"]] for r in rows if r[COL["判定"]] in ("符合", "不符合")})
        if len(batches) > 1:
            parts = []
            for b in batches:
                vs = [r[COL["判定"]] for r in rows if r[COL["批次"]] == b]
                parts.append(f"{b} {sum(v == '符合' for v in vs)}/{sum(v in ('符合', '不符合') for v in vs)}")
            print(f"  {'':<5} 依批次：" + "、".join(parts))

    print("\n== 引文正確率（判定為符合者中，引文是完成該動作的那一句）==")
    for label, rows in quote_rows.items():
        judged = [r for r in rows if r[COL["引文判定"]] in QUOTE_VERDICTS]
        if not judged:
            continue
        k = sum(r[COL["引文判定"]] == "正確" for r in judged)
        lo, hi = wilson(k, len(judged))
        # 程式的自動檢查與人工判斷一致的比例：一致率高，之後就能用程式先篩可疑的引文
        auto = [(r[COL["引文錨定（自動）"]] == "是", r[COL["引文判定"]] == "正確")
                for r in judged if r[COL["引文錨定（自動）"]] in ("是", "否")]
        agree = f"　自動檢查與人工一致 {sum(a == b for a, b in auto)}/{len(auto)}" if auto else ""
        print(f"  {label:<5} {k}/{len(judged)} = {k / len(judged):.4f}　95% CI [{lo:.4f}, {hi:.4f}]{agree}")
    wb.close()


def main():
    ap = argparse.ArgumentParser(description=f"{MANUAL_VERSION} 線索抽查")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--db", type=Path, default=OUT_DIR / "annotation.sqlite")
    e.add_argument("--out", type=Path, default=OUT_DIR / SHEET_NAME)
    e.add_argument("--n", type=int, default=25, help="每個標籤最多抽幾段")
    e.add_argument("--seed", type=int, default=20261110)
    e.add_argument("--full", action="store_true", help="每類都抽滿 --n 個，不做回歸檢查的減量")
    e.add_argument("--prompt-version", default=None, help="同一個資料庫有好幾個版本時，指定要匯出哪一個（例如 p6.2c）")
    s = sub.add_parser("score")
    s.add_argument("--sheet", type=Path, default=OUT_DIR / SHEET_NAME)
    args = ap.parse_args()
    if args.cmd == "export":
        export(args.db, args.out, args.n, args.seed, args.full, args.prompt_version)
    else:
        score(args.sheet)


if __name__ == "__main__":
    main()
