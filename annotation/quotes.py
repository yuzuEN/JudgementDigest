"""
引文還原：模型寫的引文 → 在原文裡的完整範圍。標註（annotate.py）、抽查（spot_check.py）
和後端的判決導讀（backend/reasoning.py）共用，所以獨立成不依賴 API 的小模組。

v0.6：引文超過 100 字時寫「開頭〔略〕結尾」（手冊 v0.6 規則三）。
刑事 v0.11c 抽查：比對前先把相容漢字換成一般漢字；SENT 的範圍上限 600 字；找不到時 why_not_found 說明原因。
"""

import unicodedata

from annotation.cues import MARK

__all__ = ["MARK", "MAX_SPAN", "MAX_SPAN_BY_LABEL", "MIN_HEAD", "MIN_TAIL", "fold", "resolve_quote", "why_not_found"]

MAX_SPAN = 400                    # 用〔略〕還原的範圍上限（字）：避免模型把整個單位框起來
# RULE：大前提常一次陳述好幾條法條。SENT：刑事的量刑理由常把§57 各款逐一寫出（v0.11c 抽查 9011 還原出 440 字）
MAX_SPAN_BY_LABEL = {"RULE": 800, "SENT": 600}

# 司法院的判決原文混有相容漢字（U+F900–U+FAFF、U+2F800–U+2FA1F，例如「行」U+FA08），模型會寫成一般漢字（U+884C），
# 肉眼一樣但比對不到（v0.11c 抽查 SUB 9027）。只換這兩個區段、而且只換成單一字元，字數不變，引文位置照樣可以對回原文
_FOLD = {cp: unicodedata.normalize("NFKC", chr(cp)) for r in ((0xF900, 0xFB00), (0x2F800, 0x2FA20)) for cp in range(*r)}
_FOLD = {cp: n for cp, n in _FOLD.items() if len(n) == 1 and n != chr(cp)}


def fold(text: str) -> str:
    """相容漢字 → 一般漢字；字數不變。"""
    return text.translate(_FOLD) if text else text
MIN_HEAD = 8                       # 開頭至少幾個字：開頭是往回找的，太短（例如「原告」）容易對到別處
MIN_TAIL = 4                       # 結尾至少幾個字：結尾先找、而且常是短結論（「並不可採」）


def resolve_quote(quote: str, para: str, label: str = None, min_head: int = MIN_HEAD, min_tail: int = MIN_TAIL):
    """
    引文在單位原文裡的完整範圍 (start, end)；找不到或不合法回傳 None。
      1. 整段比對：原文本來就含有省略號的引文，也會在這一步直接找到
      2. 有一個〔略〕：切成開頭、結尾。先找結尾，再往回找最靠近、而且在結尾之前結束的開頭，
         這樣切出來的是最短的範圍，不會把兩個請求混在一起；結尾出現好幾次時依序試
    """
    if not quote:
        return None
    quote, para = fold(quote), fold(para or "")
    i = para.find(quote)
    if i >= 0:
        return (i, i + len(quote))
    if quote.count(MARK) != 1:
        return None
    head, tail = (x.strip() for x in quote.split(MARK))
    if len(head) < min_head or len(tail) < min_tail:
        return None
    max_span = MAX_SPAN_BY_LABEL.get(label, MAX_SPAN)
    e = para.find(tail)
    while e >= 0:
        s = para.rfind(head, 0, e)
        if s >= 0 and e + len(tail) - s <= max_span:
            return (s, e + len(tail))
        e = para.find(tail, e + 1)
    return None


def why_not_found(quote: str, para: str, label: str = None, min_head: int = MIN_HEAD, min_tail: int = MIN_TAIL) -> str:
    """resolve_quote 找不到時的原因（抽查表用）；找得到回傳空字串。"""
    if not quote:
        return "沒有引文"
    if resolve_quote(quote, para, label, min_head, min_tail) is not None:
        return ""
    quote, para = fold(quote), fold(para or "")
    n = quote.count(MARK)
    if n == 0:
        return "原文裡沒有這段字（抄錯字或改寫）"
    if n > 1:
        return f"用了 {n} 個〔略〕（只能一個）"
    head, tail = (x.strip() for x in quote.split(MARK))
    if len(head) < min_head:
        return f"開頭只有 {len(head)} 字（至少 {min_head} 字）"
    if len(tail) < min_tail:
        return f"結尾只有 {len(tail)} 字（至少 {min_tail} 字）"
    if tail not in para:
        return "結尾不在原文裡（抄錯字或改寫）"
    if head not in para:
        return "開頭不在原文裡（抄錯字或改寫）"
    if para.rfind(head, 0, para.rfind(tail)) < 0:
        return "開頭出現在結尾之後"
    return f"範圍超過 {MAX_SPAN_BY_LABEL.get(label, MAX_SPAN)} 字上限"
