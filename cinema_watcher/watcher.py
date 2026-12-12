from __future__ import annotations

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from .config import AppConfig, Source, Watch
from .http_client import HttpClient, ProviderError
from .matching import showtime_matches
from .merging import canonical_key, merge_showtimes
from .models import Showtime
from .notifiers import NotificationEvent, build_notifiers, dispatch
from .providers import get_provider
from .seat_zone import summarize_zone
from .state import StateStore

log = logging.getLogger(__name__)
MAX_BACKOFF_SECONDS = 1800


@dataclass
class SourceResult:
    source_id: str
    provider: str
    label: str
    total: int = 0          # 该源返回的场次总数
    matched: int = 0        # 该源命中数（合并前）
    error: str | None = None


@dataclass
class CheckResult:
    watch_id: str
    matched: list[Showtime]   # 跨源合并后的命中场次
    fresh: list[Showtime]     # 本轮新触发（应通知）的场次
    error: str | None = None  # 全部源失败 / 通知全失败时才有
    source_results: list[SourceResult] = field(default_factory=list)
    seat_alerts: list[Showtime] = field(default_factory=list)  # 本轮低余票提醒

    @property
    def source_errors(self) -> list[SourceResult]:
        return [r for r in self.source_results if r.error]


class Watcher:
    def __init__(self, config: AppConfig, dry_run: bool = False,
                 provider_factory: Callable[[str], object] | None = None):
        self.config = config
        self.tz = ZoneInfo(config.timezone)
        self.http = HttpClient(timeout=config.http_timeout_seconds,
                               user_agent=config.user_agent)
        self.state = StateStore(config.state_file)
        self.notifiers = build_notifiers(config.notifiers)
        self.dry_run = dry_run
        self._provider_factory = provider_factory
        self._providers = {}
        self._failures: dict[str, int] = {}

    def _provider(self, name: str):
        if name not in self._providers:
            if self._provider_factory is not None:
                self._providers[name] = self._provider_factory(name)
            else:
                self._providers[name] = get_provider(
                    name, self.http, self.tz, self.config.plugin_dirs)
        return self._providers[name]

    def _source_label(self, source: Source) -> str:
        if source.label:
            return source.label
        provider = self._provider(source.provider)
        return (getattr(provider, "source_label", "")
                or getattr(provider, "display_name", "")
                or source.provider)

    def _fetch_source(self, watch: Watch, source: Source
                      ) -> tuple[SourceResult, list[Showtime]]:
        """抓取单个数据源并过滤命中；失败只影响本源。"""
        label = source.label or source.provider
        result = SourceResult(source_id=source.source_id,
                              provider=source.provider, label=label)
        try:
            provider = self._provider(source.provider)
            result.label = self._source_label(source)
            all_showtimes = provider.fetch_showtimes(watch.for_source(source))
        except Exception as e:  # noqa: BLE001 - 单源失败不能拖垮其他源
            result.error = str(e) or type(e).__name__
            log.warning("[%s] 数据源 %s(%s) 查询失败: %s",
                        watch.id, result.label, source.source_id, result.error)
            return result, []
        result.total = len(all_showtimes)
        matched = []
        for s in all_showtimes:
            if not showtime_matches(watch, s):
                continue
            # 给场次盖上来源章，供跨源合并/通知/去重使用
            s.sources = [{
                "source_id": source.source_id,
                "provider": source.provider,
                "label": result.label,
                "cinema_id": source.cinema_id,
                "cinema_name": s.cinema_name or source.cinema_name,
                "booking_url": s.booking_url,
                "showtime_id": s.showtime_id,
                "status": s.status.value,
            }]
            matched.append(s)
        result.matched = len(matched)
        log.info("[%s] 数据源 %s(%s)：场次 %d，命中 %d",
                 watch.id, result.label, source.source_id,
                 result.total, result.matched)
        return result, matched

    def _enrich_seat_zones(self, watch: Watch,
                           targets: list[Showtime]) -> None:
        """给已决定要通知的场次补目标区域座位信息（enrichment）。

        语义：区域绝不参与匹配/过滤/触发。只对 targets（本轮新触发
        + 低余票提醒）逐场查座位图；未配 seat_zone 直接返回、零请求。
        座位图不支持/无数据/请求失败/区域售完都照常通知，只在
        seat_zone_info 里如实注明。双线合并后优先用带座位图引用的源。
        """
        zone = watch.seat_zone
        if zone is None or not targets:
            return
        if len(targets) == 1:
            self._enrich_one(watch, zone, targets[0])
        else:
            # 多场并行查座位图，避免 enrichment 拖慢放票通知
            with ThreadPoolExecutor(
                    max_workers=min(len(targets), 3)) as pool:
                list(pool.map(lambda s: self._enrich_one(watch, zone, s),
                              targets))

    def _enrich_one(self, watch: Watch, zone, s: Showtime) -> None:
        # 候选 provider 顺序：座位图引用指向的源 > 场次自身源 >
        # 其余合并来源
        candidates: list[str] = []
        for name in ([(s.seat_map_ref or {}).get("provider"), s.provider]
                     + [src.get("provider") for src in s.sources]):
            if name and name not in candidates:
                candidates.append(name)
        seats = None
        error: str | None = None
        for name in candidates:
            try:
                provider = self._provider(name)
            except Exception as e:  # noqa: BLE001 - 降级不拖垮通知
                error = str(e) or type(e).__name__
                continue
            fetch = getattr(provider, "fetch_seat_map", None)
            if not callable(fetch):
                continue  # 该源不支持座位图，试下一个源
            try:
                seats = fetch(s)
            except Exception as e:  # noqa: BLE001 - 失败照常通知
                error = str(e) or type(e).__name__
                seats = None
                continue
            if seats is not None:
                error = None
                break
            # 返回 None = 该源无座位图数据，试下一个源
        if seats is not None:
            s.seat_zone_info, s.seat_zone_summary = summarize_zone(
                seats, zone)
        elif error:
            s.seat_zone_info = (f"目标区域 {zone.label}："
                                f"座位信息查询失败（{error}）")
            s.seat_zone_summary = {"zone": zone.to_dict(),
                                   "error": error}
            log.warning("[%s] 座位图查询失败，照常通知: %s",
                        watch.id, error)
        else:
            s.seat_zone_info = (f"目标区域 {zone.label}："
                                f"数据源无座位图信息")
            s.seat_zone_summary = {"zone": zone.to_dict(),
                                   "error": "no_seat_map"}
        log.info("[%s]   %s", watch.id, s.seat_zone_info)

    def check_once(self, watch: Watch) -> CheckResult:
        now = datetime.now(self.tz)
        first_run = self.state.is_first_run(watch.id)

        # 多源并行抓取（双重保险：任一源先放票都能发现）
        if len(watch.sources) == 1:
            fetched = [self._fetch_source(watch, watch.sources[0])]
        else:
            with ThreadPoolExecutor(
                    max_workers=min(len(watch.sources), 8)) as pool:
                fetched = list(pool.map(
                    lambda src: self._fetch_source(watch, src),
                    watch.sources))
        source_results = [r for r, _ in fetched]
        all_matched = [s for _, matched in fetched for s in matched]

        if all(r.error for r in source_results):
            error = "; ".join(f"{r.label}: {r.error}" for r in source_results)
            log.warning("[%s] 全部数据源失败: %s", watch.id, error)
            if not self.dry_run:
                self.state.record_error(watch.id, error, now)
                self.state.save()
            return CheckResult(watch.id, [], [], error=error,
                               source_results=source_results)
        for r in source_results:
            if r.error:
                log.warning("[%s] 数据源 %s 失败，其余源继续盯（双重保险生效）",
                            watch.id, r.label)

        merged = merge_showtimes(all_matched)
        trigger_values = {s.value for s in watch.trigger_statuses}
        fresh = self.state.evaluate(
            watch.id, merged, trigger_values, policy=watch.trigger_policy,
            all_source_ids={src.source_id for src in watch.sources})
        log.info("[%s] 合并后命中 %d 场（合并前 %d），新触发 %d（策略 %s）",
                 watch.id, len(merged), len(all_matched), len(fresh),
                 watch.trigger_policy)
        for s in merged:
            labels = "、".join(src["label"] for src in s.sources)
            log.info("[%s]   %s［来源：%s］", watch.id, s.describe(), labels)

        # 低余票提醒候选（与本轮放票通知重叠的场次不重复发，
        # 放票通知里已带余票；但仍标记已提醒，避免之后再发一遍）
        seat_candidates: list[Showtime] = []
        if watch.seat_alert_enabled:
            seat_candidates = self.state.evaluate_seat_alerts(
                watch.id, merged, watch.seat_alert_min_available,
                watch.seat_alert_min_ratio)
        fresh_keys = {canonical_key(s) for s in fresh}
        seat_alerts = [s for s in seat_candidates
                       if canonical_key(s) not in fresh_keys]
        if seat_alerts:
            log.info("[%s] 低余票提醒 %d 场", watch.id, len(seat_alerts))

        notified_keys: set[str] = set()
        seat_alerted_keys: set[str] = set()
        suppress = first_run and not watch.notify_on_first_run
        if not suppress:
            # 区域信息 enrichment：只查已决定通知的场次（放票+低余票，
            # 去重）；dry-run 也查，方便验证通知长什么样
            targets: list[Showtime] = []
            seen_target_keys: set[str] = set()
            for s in [*fresh, *seat_alerts]:
                k = canonical_key(s)
                if k not in seen_target_keys:
                    seen_target_keys.add(k)
                    targets.append(s)
            self._enrich_seat_zones(watch, targets)
        if suppress and (fresh or seat_candidates):
            log.info("[%s] 首次运行且 notify_on_first_run=false，"
                     "放票 %d 场/低余票 %d 场不通知、记为已见",
                     watch.id, len(fresh), len(seat_candidates))
            notified_keys = fresh_keys
            seat_alerted_keys = {canonical_key(s) for s in seat_candidates}
        elif not self.dry_run:
            events: list[tuple[NotificationEvent, str]] = []
            if fresh:
                events.append((NotificationEvent(
                    watch=watch, showtimes=fresh, checked_at=now), "fresh"))
            if seat_alerts:
                events.append((NotificationEvent(
                    watch=watch, showtimes=seat_alerts, checked_at=now,
                    event_type="low_seats"), "seat"))
            failed: list[str] = []
            for event, kind in events:
                errors = dispatch(self.notifiers, event)
                if errors and len(errors) == len(self.notifiers):
                    # 该事件全部渠道失败：不标记，下一轮重试
                    log.error("[%s] 通知(%s)全部渠道失败，保留未通知状态: %s",
                              watch.id, kind, errors)
                    failed.extend(errors)
                    continue
                if errors:
                    log.warning("[%s] 通知(%s)部分失败: %s", watch.id, kind, errors)
                if kind == "fresh":
                    notified_keys = fresh_keys
                    # 放票通知已带余票，重叠的低余票候选一并标记
                    seat_alerted_keys |= {canonical_key(s)
                                          for s in seat_candidates
                                          if canonical_key(s) in fresh_keys}
                else:
                    seat_alerted_keys |= {canonical_key(s) for s in seat_alerts}
            if failed:
                # 已成功事件的标记照常落盘，失败事件下一轮重试
                self.state.record(watch.id, merged, now,
                                  trigger_values=trigger_values,
                                  notified_keys=notified_keys,
                                  seat_alerted_keys=seat_alerted_keys)
                self.state.save()
                return CheckResult(watch.id, merged, fresh,
                                   error="; ".join(failed),
                                   source_results=source_results,
                                   seat_alerts=seat_alerts)
        elif self.dry_run and (fresh or seat_alerts):
            for event_type, shows in (("tickets_on_sale", fresh),
                                      ("low_seats", seat_alerts)):
                if shows:
                    event = NotificationEvent(watch=watch, showtimes=shows,
                                              checked_at=now,
                                              event_type=event_type)
                    log.info("[%s] dry-run，不发送通知、不写状态:\n%s",
                             watch.id, event.text)

        if not self.dry_run:
            self.state.record(watch.id, merged, now,
                              trigger_values=trigger_values,
                              notified_keys=notified_keys,
                              seat_alerted_keys=seat_alerted_keys)
            self.state.save()
        return CheckResult(watch.id, merged, fresh,
                           source_results=source_results,
                           seat_alerts=seat_alerts)

    def run_forever(self) -> None:
        watches = [w for w in self.config.watches if w.enabled]
        if not watches:
            raise SystemExit("没有 enabled 的 watch")
        log.info("开始盯盘: %s", ", ".join(
            f"{w.id}({'+'.join(s.provider for s in w.sources)})"
            for w in watches))
        next_due = {w.id: 0.0 for w in watches}
        while True:
            now_mono = time.monotonic()
            for watch in watches:
                if now_mono < next_due[watch.id]:
                    continue
                result = self.check_once(watch)
                base = watch.poll_interval_seconds or self.config.poll_interval_seconds
                if result.error:
                    fails = self._failures.get(watch.id, 0) + 1
                    self._failures[watch.id] = fails
                    delay = min(base * (2 ** (fails - 1)), MAX_BACKOFF_SECONDS)
                    log.warning("[%s] 连续失败 %d 次，%ds 后重试", watch.id, fails, delay)
                else:
                    self._failures[watch.id] = 0
                    delay = base
                jitter = random.uniform(0, self.config.jitter_seconds)
                next_due[watch.id] = time.monotonic() + delay + jitter
            sleep_for = max(1.0, min(next_due.values()) - time.monotonic())
            time.sleep(min(sleep_for, 60))
