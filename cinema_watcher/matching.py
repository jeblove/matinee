from __future__ import annotations

import re
import unicodedata

from .config import Watch
from .models import Showtime

_PUNCT = re.compile(r"[\s\-_·:：,，.。!！?？'\"“”‘’()（）\[\]【】/\\|]+")


def normalize(text: str) -> str:
    """统一全半角、大小写，去掉空白与标点，方便比对片名/版本/语言。"""
    return _PUNCT.sub("", unicodedata.normalize("NFKC", text or "")).casefold()


def _contains_any(haystack: str, keywords: list[str]) -> bool:
    h = normalize(haystack)
    return any(normalize(k) and normalize(k) in h for k in keywords)


# 语言同义词组：各数据源标注不一致（万达「英文」/猫眼「英语」、
# 国语/普通话…），用户填任一写法都应命中。注意「中文」与「国语」
# 在金逸是两种不同标注，不合并。
_LANGUAGE_SYNONYMS = [
    ("英语", "英文", "english"),
    ("国语", "普通话"),
    ("粤语", "广东话"),
    ("日语", "日文"),
    ("韩语", "韩文"),
    ("法语", "法文"),
    ("德语", "德文"),
    ("俄语", "俄文"),
    ("西班牙语", "西语"),
    ("泰语", "泰文"),
]


def _expand_language_keywords(keywords: list[str]) -> list[str]:
    expanded = list(keywords)
    for keyword in keywords:
        nk = normalize(keyword)
        for group in _LANGUAGE_SYNONYMS:
            if nk in {normalize(g) for g in group}:
                expanded += [g for g in group if g not in expanded]
    return expanded


def _contains_language(haystack: str, keywords: list[str]) -> bool:
    return _contains_any(haystack, _expand_language_keywords(keywords))


def movie_matches(watch: Watch, showtime: Showtime) -> bool:
    title = showtime.movie_title or ""
    if _contains_any(title, watch.movie.exclude_keywords):
        return False
    candidates = [watch.movie.title, *watch.movie.aliases]
    mode = watch.movie.match_mode
    if mode == "regex":
        return any(re.search(p, title, re.IGNORECASE) for p in candidates)
    if mode == "exact":
        return normalize(title) in {normalize(c) for c in candidates}
    # contains: 官网片名包含目标名，或目标名包含官网片名（官网常省略副标题）
    nt = normalize(title)
    return any(normalize(c) in nt or (len(nt) >= 2 and nt in normalize(c))
               for c in candidates if normalize(c))


def showtime_matches(watch: Watch, s: Showtime) -> bool:
    if not (watch.start <= s.start_time <= watch.end):
        return False
    if not movie_matches(watch, s):
        return False
    # 版本/语言/影厅：字段优先，provider 没拆出字段时回退到原始文本里找
    if watch.version_keywords and not (
            _contains_any(s.version, watch.version_keywords)
            or _contains_any(s.raw_text, watch.version_keywords)):
        return False
    if watch.language_keywords and not (
            _contains_language(s.language, watch.language_keywords)
            or _contains_language(s.raw_text, watch.language_keywords)):
        return False
    if watch.exclude_version_keywords and _contains_any(
            s.version or s.raw_text, watch.exclude_version_keywords):
        return False
    if watch.exclude_language_keywords and _contains_language(
            s.language or s.raw_text, watch.exclude_language_keywords):
        return False
    if watch.hall_keywords and not _contains_any(s.hall_name, watch.hall_keywords):
        return False
    if s.price is not None:
        if watch.min_price is not None and s.price < watch.min_price:
            return False
        if watch.max_price is not None and s.price > watch.max_price:
            return False
    return True
