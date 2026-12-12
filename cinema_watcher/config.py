from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import ShowtimeStatus
from .seat_zone import SeatZone, parse_seat_zone


class ConfigError(ValueError):
    pass


@dataclass
class MovieFilter:
    title: str
    aliases: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    match_mode: str = "contains"  # contains | exact | regex


@dataclass
class Source:
    """一个数据源：某条线（官网/猫眼/…）上的某家影院。

    同一 watch 可配多个 source 并行盯（双重保险），如金逸示例店店
    同时走 jycinema 官网（1001）与 maoyan 猫眼（20001）。
    label 是通知里显示的来源名，如「金逸官网」「猫眼」；留空则用
    provider 的 source_label / display_name。
    """
    provider: str
    cinema_id: str
    cinema_name: str = ""
    provider_options: dict[str, Any] = field(default_factory=dict)
    label: str = ""

    @property
    def source_id(self) -> str:
        return f"{self.provider}:{self.cinema_id}"


class Watch:
    """一个盯盘目标：影院（可多数据源）+ 电影 + 开场时间范围。

    新写法用 sources 数组配多条线；旧写法 provider/cinema_id/
    provider_options 继续兼容，内部统一成单元素 sources。
    provider/cinema_id/provider_options 属性指向「当前数据源」：
    默认第一个 source；watch.for_source(source) 返回绑定到指定
    source 的视图，供各 provider 插件按旧接口读取（插件无感知）。
    """

    def __init__(self, id: str, movie: MovieFilter, start: datetime,
                 end: datetime, *, sources: list[Source] | None = None,
                 provider: str | None = None, cinema_id: str | None = None,
                 cinema_name: str = "",
                 provider_options: dict[str, Any] | None = None,
                 enabled: bool = True,
                 hall_keywords: list[str] | None = None,
                 version_keywords: list[str] | None = None,
                 language_keywords: list[str] | None = None,
                 exclude_version_keywords: list[str] | None = None,
                 exclude_language_keywords: list[str] | None = None,
                 min_price: float | None = None,
                 max_price: float | None = None,
                 trigger_statuses: list[ShowtimeStatus] | None = None,
                 trigger_policy: str = "any",
                 seat_alert: dict | None = None,
                 seat_zone: Any = None,
                 poll_interval_seconds: int | None = None,
                 notify_on_first_run: bool = True):
        if sources:
            self.sources = list(sources)
            self._cinema_name = cinema_name
        elif provider is not None and cinema_id is not None:
            self.sources = [Source(provider=provider, cinema_id=str(cinema_id),
                                   cinema_name=cinema_name,
                                   provider_options=dict(provider_options or {}))]
            self._cinema_name = cinema_name
        else:
            raise ValueError("Watch 需要 sources，或旧写法的 provider + cinema_id")
        if trigger_policy not in ("any", "all"):
            raise ValueError(f"trigger_policy 只能是 any/all，收到 {trigger_policy!r}")
        self.id = id
        self.movie = movie
        self.start = start
        self.end = end
        self.enabled = enabled
        self.hall_keywords = list(hall_keywords or [])
        self.version_keywords = list(version_keywords or [])
        self.language_keywords = list(language_keywords or [])
        self.exclude_version_keywords = list(exclude_version_keywords or [])
        self.exclude_language_keywords = list(exclude_language_keywords or [])
        self.min_price = min_price
        self.max_price = max_price
        self.trigger_statuses = list(trigger_statuses or [ShowtimeStatus.ON_SALE])
        self.trigger_policy = trigger_policy
        seat_alert = seat_alert or {}
        self.seat_alert_enabled = bool(seat_alert.get("enabled", False))
        self.seat_alert_min_available = seat_alert.get("min_available")
        self.seat_alert_min_ratio = seat_alert.get("min_ratio")
        # 可选座位区域：只在通知里携带该区域座位信息，不是过滤/
        # 触发条件（区域售完也照常通知）。None = 未配置，行为不变、
        # 不请求座位图。
        self.seat_zone: SeatZone | None = (
            parse_seat_zone(seat_zone) if seat_zone is not None else None)
        self.poll_interval_seconds = poll_interval_seconds
        self.notify_on_first_run = notify_on_first_run
        self._active_source: Source | None = None

    # ---- 当前数据源视图（兼容旧插件接口）----
    @property
    def _source(self) -> Source:
        return self._active_source or self.sources[0]

    @property
    def provider(self) -> str:
        return self._source.provider

    @property
    def cinema_id(self) -> str:
        return self._source.cinema_id

    @cinema_id.setter
    def cinema_id(self, value: str) -> None:
        self._source.cinema_id = str(value)

    @property
    def provider_options(self) -> dict[str, Any]:
        return self._source.provider_options

    @provider_options.setter
    def provider_options(self, value: dict[str, Any]) -> None:
        self._source.provider_options = dict(value or {})

    @property
    def cinema_name(self) -> str:
        """显示名：优先 watch 级 cinema_name，其次当前/第一个 source 的影院名。"""
        return self._cinema_name or self._source.cinema_name

    @cinema_name.setter
    def cinema_name(self, value: str) -> None:
        self._cinema_name = value

    def for_source(self, source: Source) -> "Watch":
        """返回绑定到指定 source 的浅拷贝视图，provider/cinema_id/
        provider_options 都指向该 source；其余字段共享。"""
        import copy
        view = copy.copy(self)
        view._active_source = source
        return view


@dataclass
class AppConfig:
    watches: list[Watch]
    notifiers: list[dict[str, Any]] = field(default_factory=lambda: [{"type": "console"}])
    poll_interval_seconds: int = 300
    jitter_seconds: int = 30
    state_file: str = "data/state.json"
    timezone: str = "Asia/Shanghai"
    http_timeout_seconds: int = 20
    plugin_dirs: list[str] = field(default_factory=list)
    user_agent: str = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/126.0 Safari/537.36 matinee/0.1")


def _parse_dt(value: str, tz: ZoneInfo, field_name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise ConfigError(f"{field_name} 不是合法 ISO 时间: {value!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _parse_sources(w: dict, where: str) -> list[Source]:
    """解析 watch 的数据源：新写法 sources 数组，或旧写法
    provider + cinema + provider_options（统一成单元素列表）。"""
    raw_sources = w.get("sources")
    if not raw_sources:
        cinema = w["cinema"]
        if "id" not in cinema:
            raise ConfigError(f"{where} 需要 cinema.id")
        return [Source(provider=w["provider"], cinema_id=str(cinema["id"]),
                       cinema_name=cinema.get("name", ""),
                       provider_options=dict(w.get("provider_options", {})),
                       label=w.get("source_label", ""))]
    if not isinstance(raw_sources, list):
        raise ConfigError(f"{where}.sources 必须是数组")
    sources: list[Source] = []
    seen: set[str] = set()
    for j, item in enumerate(raw_sources):
        sw = f"{where}.sources[{j}]"
        if not isinstance(item, dict) or "provider" not in item:
            raise ConfigError(f"{sw} 需要 provider")
        cinema = item.get("cinema") or {}
        if "id" not in cinema:
            raise ConfigError(f"{sw} 需要 cinema.id")
        src = Source(provider=item["provider"], cinema_id=str(cinema["id"]),
                     cinema_name=cinema.get("name", ""),
                     provider_options=dict(item.get("provider_options", {})),
                     label=item.get("label", ""))
        if src.source_id in seen:
            raise ConfigError(f"{where} 数据源重复: {src.source_id}")
        seen.add(src.source_id)
        sources.append(src)
    return sources


def load_config(path: str | Path) -> AppConfig:
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"配置文件不存在: {p}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"配置文件不是合法 JSON: {e}") from e

    tz_name = raw.get("timezone", "Asia/Shanghai")
    try:
        tz = ZoneInfo(tz_name)
    except Exception as e:
        raise ConfigError(f"未知时区: {tz_name}") from e

    watches: list[Watch] = []
    seen_ids: set[str] = set()
    for i, w in enumerate(raw.get("watches", [])):
        where = f"watches[{i}]"
        for req in ("id", "movie", "time_range"):
            if req not in w:
                raise ConfigError(f"{where} 缺少字段 {req}")
        if not w.get("sources") and not ("provider" in w and "cinema" in w):
            raise ConfigError(
                f"{where} 需要 sources 数组，或旧写法的 provider + cinema")
        if w["id"] in seen_ids:
            raise ConfigError(f"watch id 重复: {w['id']}")
        seen_ids.add(w["id"])
        movie, tr = w["movie"], w["time_range"]
        if "title" not in movie:
            raise ConfigError(f"{where} 需要 movie.title")
        sources = _parse_sources(w, where)
        seat_alert = w.get("seat_alert") or {}
        if not isinstance(seat_alert, dict):
            raise ConfigError(f"{where}.seat_alert 必须是对象")
        _ratio = seat_alert.get("min_ratio")
        if _ratio is not None and not (0 < float(_ratio) < 1):
            raise ConfigError(f"{where}.seat_alert.min_ratio 必须在 0~1 之间")
        _min_avail = seat_alert.get("min_available")
        if _min_avail is not None and int(_min_avail) < 0:
            raise ConfigError(f"{where}.seat_alert.min_available 不能为负")
        seat_zone = w.get("seat_zone")
        if seat_zone is not None:
            try:
                seat_zone = parse_seat_zone(seat_zone,
                                            where=f"{where}.seat_zone")
            except ValueError as e:
                raise ConfigError(str(e)) from e
        trigger_policy = w.get("trigger_policy", "any")
        if trigger_policy not in ("any", "all"):
            raise ConfigError(
                f"{where}.trigger_policy 只能是 any（任一源发现即通知）"
                f"或 all（所有源都确认才通知）")
        start = _parse_dt(tr["start"], tz, f"{where}.time_range.start")
        end = _parse_dt(tr["end"], tz, f"{where}.time_range.end")
        if end < start:
            raise ConfigError(f"{where} 时间范围 end 早于 start")
        filters = w.get("filters", {})
        try:
            statuses = [ShowtimeStatus(s) for s in
                        w.get("trigger_statuses", ["on_sale"])]
        except ValueError as e:
            raise ConfigError(
                f"{where}.trigger_statuses 只能是 "
                f"{[s.value for s in ShowtimeStatus]}") from e
        mode = movie.get("match_mode", "contains")
        if mode not in ("contains", "exact", "regex"):
            raise ConfigError(f"{where}.movie.match_mode 只能是 contains/exact/regex")
        if mode == "regex":
            for pat in [movie["title"], *movie.get("aliases", [])]:
                try:
                    re.compile(pat)
                except re.error as e:
                    raise ConfigError(f"{where} 电影名正则不合法 {pat!r}: {e}") from e
        interval = w.get("poll_interval_seconds")
        if interval is not None and interval < 10:
            raise ConfigError(f"{where}.poll_interval_seconds 不能小于 10 秒，避免对官网造成压力")
        watches.append(Watch(
            id=w["id"], sources=sources,
            cinema_name=w.get("cinema_name", ""),
            trigger_policy=trigger_policy,
            seat_alert=seat_alert,
            seat_zone=seat_zone,
            movie=MovieFilter(
                title=movie["title"],
                aliases=list(movie.get("aliases", [])),
                exclude_keywords=list(movie.get("exclude_keywords", [])),
                match_mode=mode),
            start=start, end=end,
            enabled=bool(w.get("enabled", True)),
            hall_keywords=list(filters.get("hall_keywords", [])),
            version_keywords=list(filters.get("version_keywords", [])),
            language_keywords=list(filters.get("language_keywords", [])),
            exclude_version_keywords=list(filters.get("exclude_version_keywords", [])),
            exclude_language_keywords=list(filters.get("exclude_language_keywords", [])),
            min_price=filters.get("min_price"),
            max_price=filters.get("max_price"),
            trigger_statuses=statuses,
            poll_interval_seconds=interval,
            notify_on_first_run=bool(w.get("notify_on_first_run", True)),
        ))
    if not watches:
        raise ConfigError("配置里没有任何 watches")
    interval = int(raw.get("poll_interval_seconds", 300))
    if interval < 10:
        raise ConfigError("poll_interval_seconds 不能小于 10 秒")
    return AppConfig(
        watches=watches,
        notifiers=list(raw.get("notifiers", [{"type": "console"}])),
        poll_interval_seconds=interval,
        jitter_seconds=int(raw.get("jitter_seconds", 30)),
        state_file=raw.get("state_file", "data/state.json"),
        timezone=tz_name,
        http_timeout_seconds=int(raw.get("http_timeout_seconds", 20)),
        plugin_dirs=list(raw.get("plugin_dirs", [])),
        user_agent=raw.get("user_agent", AppConfig.__dataclass_fields__["user_agent"].default),
    )
