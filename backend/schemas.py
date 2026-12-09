"""API 的輸入輸出格式。前端的 frontend/src/api/types.ts 和這裡一一對應，改了要一起改。"""
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

CaseType = Literal["civil", "criminal", "unsure"]
DefendantType = Literal["person", "company", "government"]
Role = Literal["plaintiff", "defendant"]          # 民事：使用者是原告（要告人）還是被告（被告了）


class Health(BaseModel):
    status: str
    civil: Literal["model", "mock"]
    criminal: Literal["model", "mock"]          # 罪名、法條、刑度、相似判決
    criminal_sentence: Optional[Literal["electra", "svm"]] = None   # 刑度用哪個模型（刑事是示例資料時為 null）
    followup: Literal["rules", "llm"]
    model: Optional[str] = None
    defense: Literal["model", "fallback", "mock"] = Field(
        default="fallback", description="民事被告端：model＝有被告端模型；fallback＝沒有，被告的查詢改用原告端模型")
    defense_search: bool = Field(default=False, description="民事被告端：有答辯索引，被告寫的答辯也用來找相似判決")
    amount: Literal["model", "similar", "mock"] = Field(
        default="similar", description="民事金額範圍：model＝有可用的獲償比例模型（個別案件仍可能退回相似判決）；similar＝只用相似判決")


class Option(BaseModel):
    value: str
    n: int = 0


class MidGroup(BaseModel):
    category: str
    mids: List[Option]


class EvidenceOption(BaseModel):
    key: str
    label: str


class Options(BaseModel):
    mid_groups: List[MidGroup]
    courts: List[str]
    evidence: List[EvidenceOption]
    mock: bool


class MaskRequest(BaseModel):
    text: str = Field(max_length=20000)
    names: List[str] = Field(default_factory=list, description="使用者要另外遮的名字")


class MaskedSpan(BaseModel):
    start: int
    end: int
    kind: str
    label: str


class MaskResponse(BaseModel):
    masked_text: str
    spans: List[MaskedSpan]


class FollowupRequest(BaseModel):
    case_type: CaseType = "civil"
    role: Role = "plaintiff"
    mid: Optional[str] = None
    text: str = Field(default="", max_length=20000)
    allow_llm: bool = Field(default=False, description="使用者看過說明並按下按鈕才是 true；預設不傳給外部服務")


class Question(BaseModel):
    id: str
    text: str
    why: str
    skip_if: Optional[str] = None      # 描述符合這個規則時不用問（正規表達式）


class FollowupResponse(BaseModel):
    questions: List[Question]
    source: Literal["rules", "llm"]
    llm_available: bool = False
    llm_vendor: Optional[str] = Field(default=None, description="LLM 廠商名稱，前端的資料使用說明會寫出內容傳給誰")
    fallback: Optional[Literal["not_dispute", "error", "limited"]] = None   # 要求用 LLM 卻改用固定題庫的原因


class RewriteRequest(BaseModel):
    case_type: CaseType = "civil"
    role: Role = "plaintiff"
    mid: Optional[str] = None
    text: str = Field(min_length=1, max_length=20000, description="遮名後的案情描述")
    allow_llm: bool = Field(default=False, description="使用者看過說明並按下按鈕才是 true")


class RewriteResponse(BaseModel):
    text: Optional[str] = None
    source: Literal["llm", "none"]
    added_numbers: List[str] = Field(default_factory=list, description="改寫裡有、描述裡沒有的數字，要提醒使用者確認")
    fallback: Optional[Literal["no_llm", "not_dispute", "error", "limited"]] = None


class CivilInput(BaseModel):
    text: str = Field(min_length=1, max_length=20000,
                      description="遮名後的案情描述；被告時是對方的主張，自己的答辯接在 DEFENSE_MARKER 那一行後面")
    role: Role = "plaintiff"
    search_text: Optional[str] = Field(default=None, max_length=20000, description="使用者確認過的改寫，只用來搜尋相似判決")
    mid: Optional[str] = Field(default=None, description="案由中類，例：侵權：交通事故")
    court: Optional[str] = Field(default=None, description="法院簡稱，例：臺北；不知道就留空")
    plaintiff_has_lawyer: Optional[bool] = None
    defendant_has_lawyer: Optional[bool] = Field(default=None, description="被告有沒有請律師（使用者是被告時問自己）")
    defendant_type: Optional[DefendantType] = Field(default=None, description="被告是個人、公司或機關（使用者是被告時就是自己）")
    claimed_amount: Optional[int] = Field(default=None, ge=0)
    evidence: List[str] = Field(default_factory=list, description="使用者有的證據（options.evidence 的 key）")


class ModelInfo(BaseModel):
    name: str
    description: str
    win_precision: Optional[float] = None
    win_recall: Optional[float] = None
    lose_precision: Optional[float] = None
    lose_recall: Optional[float] = None
    ece: Optional[float] = None


class CivilPrediction(BaseModel):
    win_probability: float
    signal: Literal["strong", "weak", "insufficient"]    # 結果頁的提示，規則見 quality.win_signal
    model: ModelInfo
    warnings: List[str]
    mock: bool


class AmountBucket(BaseModel):
    low: float
    high: float
    count: int


class AmountRange(BaseModel):
    source: Literal["model", "similar"] = Field(
        default="similar", description="model＝獲償比例模型推估；similar＝相似判決的分位數（沒有模型檔時）")
    scope: Literal["win", "partial_win"] = Field(
        default="win", description="partial_win＝只針對「一部勝訴」；win＝勝訴與一部勝訴")
    n_cases: Optional[int] = Field(default=None, description="buckets 背後的相似判決件數；沒有相似判決時是 null")
    ratio_low: float
    ratio_median: float
    ratio_high: float
    coverage: float
    claimed: Optional[int] = None
    amount_low: Optional[int] = None
    amount_median: Optional[int] = None
    amount_high: Optional[int] = None
    buckets: List[AmountBucket] = Field(default_factory=list, description="獲償比例每兩成一組的件數")
    n_wins: Optional[int] = Field(default=None, description="相似判決（對審、最多 30 件）裡勝訴與一部勝訴的件數")
    n_full_wins: Optional[int] = Field(default=None, description="其中全部勝訴（含確認勝訴）的件數")


class ReasoningQuote(BaseModel):
    """相似判決列表用的「法院怎麼認定」：不對段落，只有引文和它在判決裡的完整原文。"""
    label: str                           # CONCL、SUB、EV、DAM、EXP⋯⋯（annotation/論點標註手冊）
    polarity: Optional[str] = None
    basis: Optional[str] = None
    quote: str                           # 標註的引文（太長時是「開頭〔略〕結尾」）
    text: str                            # 引文在判決裡的完整原文


class SimilarCase(BaseModel):
    source: Literal["civil", "criminal"]
    case_id: int
    case_number: str
    court: str
    year: str
    mid: str
    outcome: str
    similarity: float
    summary: str
    claimed_amount: Optional[int] = None
    awarded_amount: Optional[int] = None
    sentence: Optional[str] = None
    default_judgment: bool = False      # 一造辯論：被告沒有到庭
    url: Optional[str] = None           # 司法院裁判書系統的原文網址（民事舊版檢索資料沒有時為 None）
    common: List[str] = []              # 民事：和使用者的情況相同的地方（同類糾紛、請求金額相近、都有的證據、同一法院），用結構化欄位比對
    reasoning: Optional[List[ReasoningQuote]] = None   # 民事：有標註的判決才有「法院怎麼認定」（backend/reasoning.py）


class EvidenceRow(BaseModel):
    key: str
    label: str
    share: float
    user_has: bool


class DefenseRow(BaseModel):
    key: str
    label: str
    description: str
    share: float
    user_has: bool = False                  # 被告：自己的答辯裡有提到這類說法
    lose_share: Optional[float] = None      # 提出這類說法的相似判決裡，原告敗訴的比例（件數太少時為 null）
    n_raised: int = 0                       # 提出這類說法的相似判決件數


class OutcomeCounts(BaseModel):
    total: int
    win: int
    partial: int
    lose: int


class SearchScope(BaseModel):
    """相似判決是在哪個範圍裡找的。"""
    n: int                              # 範圍內的判決件數
    mid: Optional[str] = None           # 民事：限定的案由（沒有限定時為 None）
    mid_inferred: bool = False          # 民事：案由是系統從描述判斷的（使用者沒選）
    defense_used: bool = False          # 民事被告：相似判決也比對了使用者寫的答辯（有答辯索引時）
    charge: Optional[str] = None        # 刑事：限定的罪名（模型最可能的罪名；沒有限定時為 None）


class CivilReport(BaseModel):
    role: Role = "plaintiff"
    prediction: CivilPrediction
    outcomes: OutcomeCounts
    default_cases: int = 0     # 最相似的 30 件（含一造辯論）裡，被告未到庭的件數
    amount_range: Optional[AmountRange]
    similar: List[SimilarCase]
    evidence: List[EvidenceRow]
    defenses: List[DefenseRow]
    n_compared: int
    n_corpus: Optional[int] = None      # 檢索語料的總件數
    search_scope: Optional[SearchScope] = None
    mock: bool


class SearchRequest(BaseModel):
    type: Literal["civil", "criminal", "both"] = "civil"
    text: str = Field(min_length=1, max_length=20000)
    mid: Optional[str] = None
    k: int = Field(default=10, ge=1, le=50)


class SearchResponse(BaseModel):
    civil: List[SimilarCase]
    criminal: List[SimilarCase]
    mock: bool


class CriminalInput(BaseModel):
    text: str = Field(min_length=1, max_length=20000, description="遮名後的犯罪事實描述")


class SentenceBucket(BaseModel):
    label: str
    share: float


class Charge(BaseModel):
    name: str
    law: str
    law_note: Optional[str] = None                        # 修法換條號時註明舊條號
    probability: float
    sentence: List[SentenceBucket]                        # 罪名模型推估的刑度分布（6 區間，含拘役、罰金）
    similar_sentence: Optional[List[SentenceBucket]] = None   # 相似判決中同罪名案件的宣告刑分布
    n_similar: Optional[int] = None                       # similar_sentence 用了幾件判決
    similar: List[SimilarCase] = []                       # 含這個罪名的相似判決（示例資料與沒有檢索資料時為空）
    search_scope: Optional[SearchScope] = None            # 這組相似判決是在哪個範圍裡找的


class CriminalModelInfo(BaseModel):
    name: str
    description: str
    n_test: Optional[int] = None
    charge_top1: Optional[float] = None                   # 第一個罪名猜中的比例
    bucket_accuracy: Optional[float] = None               # 刑度區間猜中的比例（刑度用 ELECTRA 時是 ELECTRA 的）
    bucket_within_one: Optional[float] = None             # 刑度區間差一格以內的比例
    sentence_description: Optional[str] = None            # 刑度另用別的模型時：模型名稱（例如「法律 ELECTRA」）
    sentence_n_test: Optional[int] = None                 # 刑度模型的測試件數
    sentence_test: Optional[str] = None                   # 刑度模型的測試資料（例如「2025 年判決」）


class CriminalReport(BaseModel):
    charges: List[Charge]
    similar: List[SimilarCase]
    model: Optional[CriminalModelInfo] = None
    n_corpus: Optional[int] = None      # 刑事檢索語料的總件數
    search_scope: Optional[SearchScope] = None
    mock: bool = Field(description="罪名、刑度與相似判決是否為示例資料")


class GuideParagraph(BaseModel):
    function: Literal["claim", "defense", "issue", "evidence", "court"]
    label: str
    text: str


class CriminalGuideParagraph(BaseModel):
    function: Literal["info", "verdict", "facts", "evidence", "court", "laws", "table", "other"]
    label: str
    text: str
    pre: bool = False                    # 保留原本的換行（法條全文、附表、當事人列表）
    part: Optional[str] = None           # 段落屬於附件時，例如「附件：起訴書」；資料集節錄是「資料集節錄」


class CriminalGuide(BaseModel):
    source: Literal["judgment", "dataset"]   # judgment：判決全文；dataset：只有資料集的犯罪事實
    judgment_date: str = ""
    paragraphs: List[CriminalGuideParagraph]


class ReasoningPart(BaseModel):
    """引文在某一個導讀段落裡要標的範圍（引文跨段時有好幾個）。"""
    paragraph: int
    start: int
    end: int


class ReasoningItem(BaseModel):
    """「法院怎麼認定」的一項：標籤、引文，以及它在導讀段落裡的位置（點了跳到該段並標出引文）。"""
    label: str                           # CONCL、SUB、EV、DAM、BOP⋯⋯（annotation/論點標註手冊）
    polarity: Optional[str] = None       # EV 傾向、DAM 方向、CONCL 方向
    basis: Optional[str] = None          # EV：明示評價／依證據推論
    quote: str                           # 標註的引文（太長時是「開頭〔略〕結尾」）
    paragraph: int                       # paragraphs 的序號（開頭所在的那一段）
    start: int                           # 在該段 text 裡的起訖位置
    end: int
    parts: List[ReasoningPart] = []      # 引文跨段時，每一段要標的範圍（第一個就是 paragraph/start/end）


class Reasoning(BaseModel):
    labeler: str                         # 例如 llm-p6.0
    manual_version: str
    items: List[ReasoningItem]


class LiveReasoningResponse(BaseModel):
    """POST／GET /judgments/civil/{case_id}/reasoning。status 多了 limited（使用者上限）、budget（今天的花費上限）。"""
    status: str
    reasoning: Optional[Reasoning] = None


class Guide(BaseModel):
    case: SimilarCase
    paragraphs: List[GuideParagraph]
    criminal: Optional[CriminalGuide] = None   # 刑事導讀（全文分段）；民事用 paragraphs
    reasoning: Optional[Reasoning] = None      # 「法院怎麼認定」：有標註的判決才有，沒有時是 null（刑事的 paragraph 對 criminal.paragraphs）
    # 當場標註的狀態（backend/live_reasoning.py）：done／none（還沒標，前端可以 POST 開始）／pending／failed（可以再試）／
    # empty（標完了但沒有可顯示的項目）／unavailable（功能沒開）。null：舊版後端，或沒有全文的刑事判決
    reasoning_status: Optional[str] = None
    labeler: str
    mock: bool
