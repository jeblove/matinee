from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ShowtimeStatus(str, Enum):
    ON_SALE = "on_sale"          # 已放票，可购
    SOLD_OUT = "sold_out"        # 已放票但售罄
    NOT_ON_SALE = "not_on_sale"  # 已排片但未开售 / 停售
    UNKNOWN = "unknown"


@dataclass
class Seat:
    """座位图里的一个座位（provider 可选能力 fetch_seat_map 返回）。

    row 是排号字母（如 "G"），number 是座号（口径由数据源决定，
    金逸为 seatCode 最后一段，即官网座位图显示的座号），
    column 是数据源的列坐标（可选，仅供参考），status 是原始状态串。
    """
    row: str
    number: int
    available: bool
    column: float | None = None
    status: str = ""

    @property
    def label(self) -> str:
        return f"{self.row}{self.number}"


@dataclass
class Showtime:
    provider: str
    cinema_id: str
    cinema_name: str
    movie_title: str
    start_time: datetime
    movie_id: str = ""
    showtime_id: str = ""
    hall_name: str = ""
    # 版本与语言分开存，便于分别过滤；provider 拿不到时留空，匹配会回退到 raw_text
    version: str = ""    # 如 IMAX / 激光IMAX / 2D / 3D / 杜比全景声 / 巨幕
    language: str = ""   # 如 英语 / 国语 / 粤语 / 原版 / 中字
    price: float | None = None
    seats_available: int | None = None  # 余票（官网源有，猫眼源无）
    seats_total: int | None = None      # 总座位数
    status: ShowtimeStatus = ShowtimeStatus.UNKNOWN
    booking_url: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # 跨源合并后保留的各数据源信息：
    # [{source_id, provider, label, cinema_id, cinema_name,
    #   booking_url, showtime_id, status}]
    sources: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # 座位图引用（provider 可选填）：查座位图所需的 provider 专属标识，
    # 如金逸 {"provider": "jycinema", "cinema_outer_id": "9001",
    # "session_id": "...", "base_url": "..."}。跨源合并时优先保留
    # 带座位图引用的那条源；没有引用的源（如猫眼）留空 dict。
    seat_map_ref: dict[str, Any] = field(default_factory=dict, repr=False)
    # 通知 enrichment（watch 配了 seat_zone 时由核心在通知前填）：
    # 一行区域座位信息文本 + 结构化摘要。只是携带信息，不参与
    # 匹配/过滤/触发判断。
    seat_zone_info: str = ""
    seat_zone_summary: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def key(self) -> str:
        """同一场次的稳定标识，用于去重。优先用官网场次 ID。"""
        if self.showtime_id:
            return f"{self.provider}|{self.cinema_id}|{self.showtime_id}"
        return "|".join([
            self.provider, self.cinema_id, self.movie_title,
            self.start_time.isoformat(), self.hall_name,
        ])

    @property
    def raw_text(self) -> str:
        parts = [self.movie_title, self.hall_name, self.version, self.language]
        parts += [str(v) for v in self.raw.values() if isinstance(v, (str, int, float))]
        return " ".join(p for p in parts if p)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["start_time"] = self.start_time.isoformat()
        d["status"] = self.status.value
        d.pop("raw", None)
        d["key"] = self.key
        return d

    def describe(self) -> str:
        bits = [self.start_time.strftime("%Y-%m-%d %H:%M"), self.movie_title]
        for extra in (self.version, self.language, self.hall_name):
            if extra:
                bits.append(extra)
        if self.price is not None:
            bits.append(f"¥{self.price:g}")
        if self.seats_available is not None:
            bits.append(f"余票 {self.seats_available}/{self.seats_total}"
                        if self.seats_total else f"余票 {self.seats_available}")
        bits.append({
            ShowtimeStatus.ON_SALE: "可购",
            ShowtimeStatus.SOLD_OUT: "售罄",
            ShowtimeStatus.NOT_ON_SALE: "未开售",
            ShowtimeStatus.UNKNOWN: "状态未知",
        }[self.status])
        return " | ".join(bits)
