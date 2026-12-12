from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import Watch
from ..http_client import HttpClient
from ..models import Seat, Showtime


class CinemaProvider(ABC):
    """影院 provider 接口。接入新影院 = 新建一个子类并在 registry 注册。

    约定：
    - name: 配置里 provider 字段用的唯一标识，如 "jycinema"
    - fetch_showtimes(watch): watch 已绑定到本数据源（watch.cinema_id/
      provider_options 即本源配置）；返回该影院在 watch 时间范围内（可略宽，
      主循环会再按时间/片名/版本/语言精确过滤）的全部场次。
      查不到排片（未放票）时返回空列表，不要抛异常；
      网络/接口错误抛 ProviderError，主循环会退避重试。
    - 场次的 version（IMAX/2D/3D…）与 language（英语/国语…）尽量拆开填，
      拆不出来就把原始字符串塞进 raw，匹配层会回退到原始文本里找关键词。
    """

    name: str = ""
    display_name: str = ""
    source_label: str = ""  # 通知里显示的来源名，如「金逸官网」「猫眼」

    def __init__(self, http: HttpClient, tz: ZoneInfo):
        self.http = http
        self.tz = tz

    @abstractmethod
    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        ...

    def fetch_seat_map(self, showtime: Showtime) -> list[Seat] | None:
        """可选能力：查某场次的座位图（排/座号/是否可用）。

        默认不支持，返回 None——核心自动跳过，通知不带区域信息，
        不报错、不影响触发。支持的 provider 覆写本方法：能查到
        返回 Seat 列表；该场次没有座位图标识（如合并后只剩无座位图
        的源）返回 None；请求/解析失败抛 ProviderError，核心会降级
        为「区域信息查询失败」并照常通知。

        只会在 watch 配了 seat_zone 且场次已决定要通知时被调用，
        不会每轮逐场请求。区域信息只是通知 enrichment，绝不作为
        匹配/过滤/触发条件。
        """
        return None

    def parse_local_time(self, value: str, *formats: str) -> datetime:
        """把官网的本地时间字符串解析成带时区的 datetime。"""
        value = value.strip()
        for fmt in formats or ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                return datetime.strptime(value, fmt).replace(tzinfo=self.tz)
            except ValueError:
                continue
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=self.tz) if dt.tzinfo is None else dt.astimezone(self.tz)
