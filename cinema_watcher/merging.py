"""跨数据源合并：同一场次被官网与猫眼同时报出时，只算一场。

canonical key = 归一化片名 + 开场时间（分钟）+ 影厅标识 + 版本大类
- 影厅标识：优先提取「N号」（同一影院内厅号唯一），写法差异如
  金逸「8号激光IMAX厅(儿童需购票)」vs 猫眼「8号IMAX激光厅」都能对齐；
  无厅号时用去掉括号备注的归一化厅名。
- 版本大类只取 IMAX / CINITY / 3D / 2D，避免「IMAX2D IMAX厅」vs
  「IMAX2D」、「2D VIP厅」vs「2D」这类标注差异导致对不齐；
  语言标注差异（中文 vs 国语等）不进 key。
"""
from __future__ import annotations

import copy
import re

from .matching import normalize
from .models import Showtime, ShowtimeStatus

_HALL_NO = re.compile(r"(\d+)\s*号")
_PAREN = re.compile(r"[（(][^）)]*[）)]")
# 厅名尾部备注，如猫眼「…IMAX厅(激光)-儿童需购票」vs 万达官网「…IMAX厅(激光)」
_HALL_NOTE = re.compile(r"[-—·\s]*(?:儿童需购票|儿童票|需购票)\s*$")
# 片名尾部版本后缀，如「复仇者联盟5（IMAX 2D）」
_TITLE_SUFFIX = re.compile(
    r"[（(][^）)]*(?:imax|3d|2d|杜比|cinity|巨幕|4d|4k)[^）)]*[）)]\s*$",
    re.IGNORECASE)


def _title_key(title: str) -> str:
    return normalize(_TITLE_SUFFIX.sub("", title or ""))


def _hall_key(hall_name: str) -> str:
    m = _HALL_NO.search(hall_name or "")
    if m:
        return f"hall{int(m.group(1))}"
    name = _HALL_NOTE.sub("", _PAREN.sub("", hall_name or ""))
    return "hallname:" + normalize(name)


def _version_class(version: str) -> str:
    v = normalize(version)
    if "imax" in v:
        return "imax"
    if "cinity" in v:
        return "cinity"
    if "3d" in v:
        return "3d"
    if "2d" in v:
        return "2d"
    return v  # 其他版本原样归一；空版本为 ""，合并时作通配


def canonical_key(s: Showtime) -> str:
    return "|".join([
        _title_key(s.movie_title),
        s.start_time.strftime("%Y-%m-%dT%H:%M"),
        _hall_key(s.hall_name),
        _version_class(s.version),
    ])


def _group_key(s: Showtime) -> str:
    """不含版本大类的分组键；组内再按版本大类细分（空版本作通配）。"""
    return "|".join([
        _title_key(s.movie_title),
        s.start_time.strftime("%Y-%m-%dT%H:%M"),
        _hall_key(s.hall_name),
    ])


_STATUS_RANK = {
    ShowtimeStatus.ON_SALE: 0,
    ShowtimeStatus.NOT_ON_SALE: 1,
    ShowtimeStatus.UNKNOWN: 2,
    ShowtimeStatus.SOLD_OUT: 3,
}


def _info_score(s: Showtime) -> tuple:
    """信息完整度：合并时优先保留信息更全的一条（如官网有价格）。"""
    return (
        0 if s.status == ShowtimeStatus.ON_SALE else 1,
        0 if s.seat_map_ref else 1,  # 优先带座位图引用的源（区域信息）
        0 if s.price is not None else 1,
        0 if s.seats_available is not None else 1,
        0 if s.booking_url else 1,
        0 if s.language else 1,
        -len(s.hall_name or ""),
    )


def _ensure_sources(s: Showtime) -> list[dict]:
    if s.sources:
        return s.sources
    return [{
        "source_id": f"{s.provider}:{s.cinema_id}",
        "provider": s.provider,
        "label": s.provider,
        "cinema_id": s.cinema_id,
        "cinema_name": s.cinema_name,
        "booking_url": s.booking_url,
        "showtime_id": s.showtime_id,
        "status": s.status.value,
    }]


def _merge_group(group: list[Showtime]) -> Showtime:
    ordered = sorted(group, key=_info_score)
    primary = copy.copy(ordered[0])
    # 用其他源补齐缺失字段
    for other in ordered[1:]:
        if primary.price is None:
            primary.price = other.price
        if primary.seats_available is None:
            primary.seats_available = other.seats_available
            primary.seats_total = other.seats_total
        if not primary.language:
            primary.language = other.language
        if not primary.version:
            primary.version = other.version
        if not primary.booking_url:
            primary.booking_url = other.booking_url
        if not primary.movie_id:
            primary.movie_id = other.movie_id
        if not primary.seat_map_ref and other.seat_map_ref:
            primary.seat_map_ref = dict(other.seat_map_ref)
    # 合并状态取「最好」的一个（任一源可购即视为可购）；
    # 各源原始状态保留在 sources 里，触发判断按源进行。
    primary.status = min((s.status for s in group),
                         key=lambda st: _STATUS_RANK[st])
    # 来源列表：按输入顺序（即配置里 sources 的顺序）去重保留
    seen: set[str] = set()
    sources: list[dict] = []
    for s in group:
        for src in _ensure_sources(s):
            if src["source_id"] not in seen:
                seen.add(src["source_id"])
                sources.append(src)
    primary.sources = sources
    return primary


def merge_showtimes(showtimes: list[Showtime]) -> list[Showtime]:
    """把多源场次按 canonical key 合并；同源重复场次也会被合并。"""
    groups: dict[str, list[Showtime]] = {}
    order: list[str] = []
    for s in showtimes:
        key = _group_key(s)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(s)

    merged: list[Showtime] = []
    for key in order:
        group = groups[key]
        # 组内按版本大类细分；空版本场次并入第一个非空版本组（通配）
        by_version: dict[str, list[Showtime]] = {}
        v_order: list[str] = []
        for s in group:
            vc = _version_class(s.version)
            if vc not in by_version:
                by_version[vc] = []
                v_order.append(vc)
            by_version[vc].append(s)
        if "" in by_version and len(by_version) > 1:
            first = next(v for v in v_order if v)
            by_version[first].extend(by_version.pop(""))
            v_order.remove("")
        for vc in v_order:
            merged.append(_merge_group(by_version[vc]))
    merged.sort(key=lambda s: (s.start_time, s.hall_name))
    return merged
