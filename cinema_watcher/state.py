from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .merging import canonical_key
from .models import Showtime


class StateStore:
    """JSON 状态文件：按跨源 canonical key 记住已见场次，实现去重。

    每场记录：status（合并状态）、sources（已见数据源 id 列表）、
    trigger_sources（曾以触发状态报出该场的数据源）、notified
    （本轮「触发 episode」是否已通知）。

    触发规则：
    - policy=any：任一源以触发状态报出、且本 episode 未通知过 -> 通知。
      之后另一源迟到同步同一场次不重复通知。
    - policy=all：所有配置的数据源都曾以触发状态报出（可跨轮次凑齐）
      才通知，且只通知一次。
    - 场次状态掉出触发集合（如可购变售罄）后 episode 重置，
      之后再变回可购（如退票）会再次通知。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, Any] = {"watches": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                # 状态文件损坏时不崩溃：备份后从空状态开始（可能重复通知一次）
                backup = self.path.with_suffix(".bak.json")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                self.data = {"watches": {}}
        self._migrate_legacy_keys()

    def _migrate_legacy_keys(self) -> None:
        """旧版状态以 provider|cinema|showtime_id 为 key；升级后按
        场次内容重算 canonical key 并合并，避免升级后重复通知一遍。"""
        for watch in (self.data.get("watches") or {}).values():
            seen = watch.get("seen") or {}
            migrated: dict[str, Any] = {}
            for key, entry in seen.items():
                new_key = key
                showtime = entry.get("showtime") or {}
                if "notified" not in entry and showtime.get("start_time"):
                    try:
                        pseudo = Showtime(
                            provider=showtime.get("provider", ""),
                            cinema_id=str(showtime.get("cinema_id", "")),
                            cinema_name=showtime.get("cinema_name", ""),
                            movie_title=showtime.get("movie_title", ""),
                            start_time=datetime.fromisoformat(
                                showtime["start_time"]),
                            hall_name=showtime.get("hall_name", ""),
                            version=showtime.get("version", ""))
                        new_key = canonical_key(pseudo)
                    except (ValueError, TypeError):
                        pass
                    # 旧版只要记录过且状态曾触发，就视为已通知
                    entry.setdefault("notified", True)
                    entry.setdefault("sources", [])
                    entry.setdefault("trigger_sources", [])
                if new_key in migrated:
                    prev = migrated[new_key]
                    prev["sources"] = sorted(set(prev.get("sources", []))
                                             | set(entry.get("sources", [])))
                    prev["trigger_sources"] = sorted(
                        set(prev.get("trigger_sources", []))
                        | set(entry.get("trigger_sources", [])))
                    prev["notified"] = bool(prev.get("notified")
                                            or entry.get("notified"))
                else:
                    migrated[new_key] = entry
            watch["seen"] = migrated

    def _watch(self, watch_id: str) -> dict[str, Any]:
        return self.data.setdefault("watches", {}).setdefault(
            watch_id, {"seen": {}, "last_check": None, "last_error": None})

    def is_first_run(self, watch_id: str) -> bool:
        return self._watch(watch_id).get("last_check") is None

    @staticmethod
    def _trigger_source_ids(s: Showtime, trigger_values: set[str]) -> set[str]:
        """本轮以触发状态报出该场次的数据源 id 集合。"""
        if s.sources:
            return {src["source_id"] for src in s.sources
                    if src.get("status") in trigger_values}
        if s.status.value in trigger_values:
            return {f"{s.provider}:{s.cinema_id}"}
        return set()

    def evaluate(self, watch_id: str, merged: list[Showtime],
                 trigger_values: set[str], policy: str = "any",
                 all_source_ids: set[str] | None = None) -> list[Showtime]:
        """算出本轮应通知的场次（不写状态，record 时才落盘）。"""
        seen = self._watch(watch_id)["seen"]
        fresh = []
        for s in merged:
            trigger_now = self._trigger_source_ids(s, trigger_values)
            if not trigger_now:
                continue
            prev = seen.get(canonical_key(s)) or {}
            if prev.get("notified"):
                continue
            if policy == "all" and all_source_ids:
                accumulated = set(prev.get("trigger_sources", [])) | trigger_now
                if not all_source_ids.issubset(accumulated):
                    continue
            fresh.append(s)
        return fresh

    def evaluate_seat_alerts(self, watch_id: str, merged: list[Showtime],
                             min_available: int | None,
                             min_ratio: float | None) -> list[Showtime]:
        """低余票提醒候选：可购、有余票数据、跌破任一阈值、且从未提醒过。
        每场只提醒一次（余票回升再跌破不重复）。无余票数据的源（如猫眼）
        自然跳过。"""
        seen = self._watch(watch_id)["seen"]
        alerts = []
        for s in merged:
            if s.status.value != "on_sale" or s.seats_available is None:
                continue
            below = False
            if min_available is not None and s.seats_available < min_available:
                below = True
            if (min_ratio is not None and s.seats_total
                    and s.seats_available / s.seats_total < min_ratio):
                below = True
            if not below:
                continue
            prev = seen.get(canonical_key(s)) or {}
            if prev.get("seat_alerted"):
                continue
            alerts.append(s)
        return alerts

    def diff_new(self, watch_id: str, matched: list[Showtime],
                 trigger_values: set[str]) -> list[Showtime]:
        """兼容旧接口：单源 any 策略。matched 应为合并后的场次。"""
        from .merging import merge_showtimes
        return self.evaluate(watch_id, merge_showtimes(matched),
                             trigger_values, policy="any")

    def record(self, watch_id: str, merged: list[Showtime], now: datetime,
               trigger_values: set[str] | None = None,
               notified_keys: set[str] | None = None,
               seat_alerted_keys: set[str] | None = None) -> None:
        """记录本轮合并场次。notified_keys 为本轮已通知（或被抑制）
        的 canonical key 集合；状态掉出触发集合的场次重置 episode。"""
        trigger_values = trigger_values or {"on_sale"}
        # notified_keys=None（旧接口）表示本轮触发场次都视为已通知；
        # 传集合时只有集合内的才标记（all 策略未凑齐的不能标记）。
        mark_all = notified_keys is None
        notified_keys = notified_keys or set()
        w = self._watch(watch_id)
        for s in merged:
            key = canonical_key(s)
            prev = w["seen"].get(key, {})
            trigger_now = self._trigger_source_ids(s, trigger_values)
            source_ids = {src["source_id"] for src in s.sources} or {
                f"{s.provider}:{s.cinema_id}"}
            if trigger_now:
                notified = (bool(prev.get("notified")) or mark_all
                            or key in notified_keys)
                trigger_sources = sorted(
                    set(prev.get("trigger_sources", [])) | trigger_now)
            else:
                # 状态掉出触发集合：重置 episode，之后再触发可再通知
                notified = False
                trigger_sources = []
            w["seen"][key] = {
                "status": s.status.value,
                "sources": sorted(set(prev.get("sources", [])) | source_ids),
                "trigger_sources": trigger_sources,
                "notified": notified,
                # 低余票提醒每场只一次，跨 episode 保留、不重置
                "seat_alerted": bool(prev.get("seat_alerted"))
                or key in (seat_alerted_keys or set()),
                "first_seen": prev.get("first_seen", now.isoformat()),
                "last_seen": now.isoformat(),
                "showtime": s.to_dict(),
            }
        w["last_check"] = now.isoformat()
        w["last_error"] = None

    def record_error(self, watch_id: str, error: str, now: datetime) -> None:
        w = self._watch(watch_id)
        w["last_check"] = now.isoformat()
        w["last_error"] = error

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)  # 原子替换，进程被杀也不会写坏
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
