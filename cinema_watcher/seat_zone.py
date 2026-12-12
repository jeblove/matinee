"""可选座位区域信息：用户圈一个矩形区域（如 "G14:I23"），通知时
携带该区域的座位情况。

语义（重要）：区域只是通知 enrichment，绝不是匹配/过滤/触发条件。
区域售完、座位图请求失败、数据源不支持座位图，场次都照常触发
通知，只是在通知里如实注明区域情况——用户可能退而求其次选
区域外的位置。

区域写法（对角坐标，排与座号都取 min/max 归一化）：
  "G14:I23" / "G14-I23" / "G14到I23" / "G14至I23"  -> G–I 排、14–23 号
  "G15:I9"                                          -> G–I 排、9–15 号
  {"from": "G14", "to": "I23"}                      -> 同上
  {"rows": ["G", "I"], "seats": [14, 23]}           -> 同上

快捷预设（按每个影厅座位图的实际布局比例动态计算，不写死排号）：
  "中间区" / "center"        排深约 50%–75% 的排 × 中央约 1/3 座号
  "后排中间区" / "back-center" 排深约 62.5%–87.5% 的排 × 中央约 1/3
  "前排区" / "front"         最前约 1/4 的排（全宽）
  "后排区" / "back"          最后约 1/4 的排（全宽）
  也可写 {"preset": "中间区"}。通知里会写清预设实际解析出的
  排/座号范围，如「目标区域 中间区（G–I排 14–23号）：可用 X/Y」。
座号口径由各 provider 的座位图决定（金逸为 seatCode 最后一段，
即官网座位图上显示的座号）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .models import Seat

_SEAT_RE = re.compile(r"^\s*([A-Za-z]+)\s*(\d+)\s*$")
_ZONE_RE = re.compile(
    r"^\s*([A-Za-z]+)\s*(\d+)\s*(?::|-|~|到|至|,)\s*([A-Za-z]+)\s*(\d+)\s*$")


def row_index(row: str) -> int:
    """排号字母 -> 序号（A=1, B=2, ..., Z=26, AA=27）。"""
    n = 0
    for ch in row.strip().upper():
        if not ("A" <= ch <= "Z"):
            raise ValueError(f"排号不合法: {row!r}（应为字母，如 G）")
        n = n * 26 + (ord(ch) - ord("A") + 1)
    if n == 0:
        raise ValueError(f"排号不合法: {row!r}（应为字母，如 G）")
    return n


# 预设定义：(排深比例下限, 上限, 是否只取中央约 1/3 座号)
_PRESETS: dict[str, tuple[float, float, bool]] = {
    "中间区": (0.50, 0.75, True),
    "后排中间区": (0.625, 0.875, True),
    "前排区": (0.0, 0.25, False),
    "后排区": (0.75, 1.0, False),
}
_PRESET_ALIASES = {
    "center": "中间区", "centre": "中间区", "middle": "中间区",
    "back-center": "后排中间区", "back_center": "后排中间区",
    "front": "前排区", "back": "后排区",
}
PRESET_NAMES = list(_PRESETS)


@dataclass(frozen=True)
class SeatZone:
    """矩形区域。坐标写法直接归一化为 row_from<=row_to（按字母序）、
    seat_from<=seat_to；预设写法 preset 非空、坐标为空，拿到座位图后
    用 resolve() 按该厅实际布局比例解析成具体坐标（解析结果仍带
    preset 名，通知里一并写清）。"""
    row_from: str = ""
    row_to: str = ""
    seat_from: int = 0
    seat_to: int = 0
    preset: str | None = None

    @property
    def is_preset(self) -> bool:
        return self.preset is not None and not self.row_from

    @property
    def label(self) -> str:
        if self.is_preset:
            return self.preset or ""
        rows = (f"{self.row_from}排" if self.row_from == self.row_to
                else f"{self.row_from}–{self.row_to}排")
        seats = (f"{self.seat_from}号" if self.seat_from == self.seat_to
                 else f"{self.seat_from}–{self.seat_to}号")
        concrete = f"{rows} {seats}"
        return f"{self.preset}（{concrete}）" if self.preset else concrete

    def resolve(self, seats: list[Seat]) -> "SeatZone":
        """预设 -> 按座位图实际布局比例算出的具体区域。

        排：按排深比例选排（排中心位置 (序号+0.5)/总排数 落在
        预设区间内的排）；座号：中间类预设取所选排座号范围的
        中央约 1/3，前/后排区取全宽。座位图为空或非预设时原样返回。
        例：12 排 A–L 的厅，「中间区」排深 50%–75% 选出 G–I 排，
        该三排座号 5–32 的中央 1/3 为 14–23 号。"""
        if not self.is_preset or not seats:
            return self
        row_lo, row_hi, center_cols = _PRESETS[self.preset or ""]
        rows = sorted({s.row for s in seats if s.row},
                      key=lambda r: row_index(r))
        if not rows:
            return self
        n = len(rows)
        picked = [r for i, r in enumerate(rows)
                  if row_lo <= (i + 0.5) / n <= row_hi] or [rows[n // 2]]
        numbers = [s.number for s in seats if s.row in picked]
        lo, hi = min(numbers), max(numbers)
        if center_cols and hi > lo:
            third = (hi - lo) / 3
            seat_from = round(lo + third)
            seat_to = round(hi - third)
        else:
            seat_from, seat_to = lo, hi
        return SeatZone(row_from=picked[0], row_to=picked[-1],
                        seat_from=seat_from, seat_to=max(seat_from, seat_to),
                        preset=self.preset)

    @property
    def center(self) -> tuple[float, float]:
        """区域中心（排序号, 座号），「最靠中间」按到它的距离排。"""
        return ((row_index(self.row_from) + row_index(self.row_to)) / 2,
                (self.seat_from + self.seat_to) / 2)

    def contains(self, seat: Seat) -> bool:
        try:
            r = row_index(seat.row)
        except ValueError:
            return False
        return (row_index(self.row_from) <= r <= row_index(self.row_to)
                and self.seat_from <= seat.number <= self.seat_to)

    def to_dict(self) -> dict[str, Any]:
        return {"preset": self.preset,
                "row_from": self.row_from or None,
                "row_to": self.row_to or None,
                "seat_from": self.seat_from or None,
                "seat_to": self.seat_to or None,
                "label": self.label}


def _zone_from_corners(r1: str, n1: int, r2: str, n2: int) -> SeatZone:
    r1, r2 = r1.strip().upper(), r2.strip().upper()
    row_index(r1)
    row_index(r2)
    if n1 < 1 or n2 < 1:
        raise ValueError(f"座号必须 >= 1，收到 {n1} / {n2}")
    row_from, row_to = (r1, r2) if row_index(r1) <= row_index(r2) else (r2, r1)
    return SeatZone(row_from=row_from, row_to=row_to,
                    seat_from=min(n1, n2), seat_to=max(n1, n2))


def _parse_corner(value: Any, where: str) -> tuple[str, int]:
    m = _SEAT_RE.match(str(value or ""))
    if not m:
        raise ValueError(
            f"{where} 座位坐标不合法: {value!r}（应形如 G14：排字母+座号）")
    return m.group(1), int(m.group(2))


def parse_seat_zone(value: Any, where: str = "seat_zone") -> SeatZone:
    """解析 seat_zone 配置（字符串对角坐标或对象），归一化后返回。
    不合法抛 ValueError，消息带字段位置方便定位。"""
    if isinstance(value, SeatZone):
        return value
    try:
        if isinstance(value, str):
            preset = _PRESET_ALIASES.get(value.strip().lower(),
                                         value.strip())
            if preset in _PRESETS:
                return SeatZone(preset=preset)
            m = _ZONE_RE.match(value)
            if m:
                return _zone_from_corners(m.group(1), int(m.group(2)),
                                          m.group(3), int(m.group(4)))
            single = _SEAT_RE.match(value)
            if single:  # 单座区域，如 "H18"
                return _zone_from_corners(single.group(1), int(single.group(2)),
                                          single.group(1), int(single.group(2)))
            raise ValueError(
                '应形如 "G14:I23"（对角坐标，也接受 G14-I23 / G14到I23），'
                f"或快捷预设 {'/'.join(PRESET_NAMES)}"
                "（英文别名 center/back-center/front/back）")
        if isinstance(value, dict):
            if "preset" in value:
                return parse_seat_zone(str(value["preset"]), where=where)
            if "from" in value or "to" in value:
                if "from" not in value or "to" not in value:
                    raise ValueError('对象写法需要同时有 "from" 和 "to"')
                r1, n1 = _parse_corner(value["from"], where)
                r2, n2 = _parse_corner(value["to"], where)
                return _zone_from_corners(r1, n1, r2, n2)
            if "rows" in value or "seats" in value:
                rows, seats = value.get("rows"), value.get("seats")
                if not (isinstance(rows, (list, tuple)) and len(rows) == 2
                        and isinstance(seats, (list, tuple)) and len(seats) == 2):
                    raise ValueError(
                        '对象写法 {"rows": ["G","I"], "seats": [14,23]} '
                        "需要 rows/seats 各两个值")
                return _zone_from_corners(str(rows[0]), int(seats[0]),
                                          str(rows[1]), int(seats[1]))
            raise ValueError(
                '对象写法应为 {"from": "G14", "to": "I23"} 或 '
                '{"rows": ["G","I"], "seats": [14,23]}')
        raise ValueError("应为字符串对角坐标或对象")
    except ValueError as e:
        raise ValueError(f"{where} 不合法: {value!r}（{e}）") from e


def _nearest(seats: list[Seat], zone: SeatZone, limit: int = 5) -> list[Seat]:
    """按到区域中心的距离排序（排距权重 x2：一排之差比一座之差更影响
    观影位置），去重后取前 limit 个。"""
    cr, cn = zone.center

    def dist(s: Seat) -> float:
        try:
            r = row_index(s.row)
        except ValueError:
            r = cr
        return abs(r - cr) * 2 + abs(s.number - cn)

    seen: set[str] = set()
    out: list[Seat] = []
    for s in sorted(seats, key=lambda s: (dist(s), s.row, s.number)):
        if s.label in seen:
            continue
        seen.add(s.label)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def summarize_zone(seats: list[Seat], zone: SeatZone) -> tuple[str, dict]:
    """把座位图 + 区域汇总成一行通知文本 + 结构化摘要。

    区域售完/不存在都如实注明，并给出区域外最靠中间的可用座
    供退而求其次。预设区域先按座位图比例解析成具体排/座号，
    通知文本里写清解析结果。"""
    zone = zone.resolve(seats)
    in_zone = [s for s in seats if zone.contains(s)]
    zone_avail = [s for s in in_zone if s.available]
    summary: dict[str, Any] = {
        "zone": zone.to_dict(),
        "zone_total": len(in_zone),
        "zone_available": len(zone_avail),
        "nearest_available": [],
        "outside_nearest_available": [],
    }
    if not in_zone:
        text = f"目标区域 {zone.label}：该区域无座位（排/座号可能超出该厅范围）"
        outside = _nearest([s for s in seats if s.available], zone)
        if outside:
            labels = [s.label for s in outside]
            summary["outside_nearest_available"] = labels
            text += f"；区域外最靠中间可用 {'、'.join(labels)}"
        return text, summary
    if zone_avail:
        labels = [s.label for s in _nearest(zone_avail, zone)]
        summary["nearest_available"] = labels
        return (f"目标区域 {zone.label}：可用 {len(zone_avail)}/{len(in_zone)}，"
                f"最靠中间可用 {'、'.join(labels)}"), summary
    text = f"目标区域 {zone.label}：已售完（0/{len(in_zone)}）"
    outside = _nearest(
        [s for s in seats if s.available and not zone.contains(s)], zone)
    if outside:
        labels = [s.label for s in outside]
        summary["outside_nearest_available"] = labels
        text += f"；区域外最靠中间可用 {'、'.join(labels)}（退而求其次）"
    else:
        text += "；全厅暂无可用座"
    return text, summary
