import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import (AppConfig, MovieFilter, Source, Watch,
                                   load_config)
from cinema_watcher.http_client import ProviderError
from cinema_watcher.matching import showtime_matches
from cinema_watcher.merging import canonical_key, merge_showtimes
from cinema_watcher.models import Showtime, ShowtimeStatus
from cinema_watcher.notifiers import NotificationEvent
from cinema_watcher.watcher import Watcher

TZ = ZoneInfo("Asia/Shanghai")
START = datetime(2026, 12, 21, 0, 0, tzinfo=TZ)
END = datetime(2026, 12, 21, 23, 59, 59, tzinfo=TZ)


def dual_watch(**kw) -> Watch:
    base = dict(
        id="dual", movie=MovieFilter(title="复仇者联盟5"),
        start=START, end=END,
        cinema_name="金逸影城（示例激光IMAX店）",
        sources=[
            Source("jycinema", "1001", "金逸影城（示例激光IMAX店）",
                   label="金逸官网"),
            Source("maoyan", "20001", "金逸影城（示例激光IMAX店）",
                   label="猫眼"),
        ])
    base.update(kw)
    return Watch(**base)


def jy_show(**kw) -> Showtime:
    base = dict(provider="jycinema", cinema_id="1001", cinema_name="金逸影城",
                movie_title="复仇者联盟5", showtime_id="jy1",
                start_time=datetime(2026, 12, 21, 19, 30, tzinfo=TZ),
                hall_name="8号激光IMAX厅(儿童需购票)",
                version="IMAX2D IMAX厅", language="原版", price=145.0,
                status=ShowtimeStatus.ON_SALE,
                booking_url="https://www.jycinema.com/html/default/schedule.html?cinemaId=1001")
    base.update(kw)
    return Showtime(**base)


def my_show(**kw) -> Showtime:
    base = dict(provider="maoyan", cinema_id="20001", cinema_name="金逸影城",
                movie_title="复仇者联盟5", showtime_id="my1",
                start_time=datetime(2026, 12, 21, 19, 30, tzinfo=TZ),
                hall_name="8号IMAX激光厅",
                version="IMAX2D", language="原版", price=None,
                status=ShowtimeStatus.ON_SALE,
                booking_url="https://www.maoyan.com/cinema/20001")
    base.update(kw)
    return Showtime(**base)


class FakeProvider:
    source_label = ""

    def __init__(self, name, label, rounds):
        """rounds: 每轮返回的场次列表，或 Exception 实例。"""
        self.name = name
        self.display_name = label
        self.source_label = label
        self.rounds = list(rounds)
        self.calls = 0

    def fetch_showtimes(self, watch):
        self.calls += 1
        item = self.rounds.pop(0) if self.rounds else []
        if isinstance(item, Exception):
            raise item
        return list(item)


def make_watcher(tmpdir, providers, watches=None, dry_run=False):
    config = AppConfig(
        watches=watches or [dual_watch()],
        notifiers=[{"type": "console"}],
        state_file=str(Path(tmpdir) / "state.json"))
    return Watcher(config, dry_run=dry_run,
                   provider_factory=lambda name: providers[name])


class TestConfigSources(unittest.TestCase):
    def _load(self, watch_cfg):
        cfg = {"watches": [watch_cfg]}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            return load_config(p).watches[0]

    def test_legacy_single_source_compat(self):
        w = self._load({
            "id": "w", "provider": "jycinema",
            "cinema": {"id": "1001", "name": "金逸示例店"},
            "movie": {"title": "复仇者联盟5"},
            "time_range": {"start": "2026-12-21T00:00:00",
                           "end": "2026-12-21T23:59:59"},
            "provider_options": {"film_id_alt": "6001"}})
        self.assertEqual(len(w.sources), 1)
        self.assertEqual(w.provider, "jycinema")
        self.assertEqual(w.cinema_id, "1001")
        self.assertEqual(w.cinema_name, "金逸示例店")
        self.assertEqual(w.provider_options, {"film_id_alt": "6001"})
        self.assertEqual(w.trigger_policy, "any")

    def test_multi_source_parse(self):
        w = self._load({
            "id": "w", "cinema_name": "金逸示例店", "trigger_policy": "all",
            "sources": [
                {"provider": "jycinema", "label": "金逸官网",
                 "cinema": {"id": "1001", "name": "金逸示例店"}},
                {"provider": "maoyan", "label": "猫眼",
                 "cinema": {"id": 20001, "name": "金逸示例店"}}],
            "movie": {"title": "复仇者联盟5"},
            "time_range": {"start": "2026-12-21T00:00:00",
                           "end": "2026-12-21T23:59:59"}})
        self.assertEqual([s.source_id for s in w.sources],
                         ["jycinema:1001", "maoyan:20001"])
        self.assertEqual(w.trigger_policy, "all")
        # for_source 视图绑定正确，互不干扰
        view = w.for_source(w.sources[1])
        self.assertEqual((view.provider, view.cinema_id), ("maoyan", "20001"))
        self.assertEqual(w.cinema_id, "1001")


class TestCanonicalMerge(unittest.TestCase):
    def test_same_showtime_across_sources_merges(self):
        self.assertEqual(canonical_key(jy_show()), canonical_key(my_show()))
        merged = merge_showtimes([jy_show(), my_show()])
        self.assertEqual(len(merged), 1)
        m = merged[0]
        self.assertEqual(m.price, 145.0)  # 保留信息更全的官网条
        self.assertEqual([s["provider"] for s in m.sources],
                         ["jycinema", "maoyan"])

    def test_different_version_or_hall_not_merged(self):
        other_version = my_show(version="2D", hall_name="8号IMAX激光厅")
        self.assertEqual(len(merge_showtimes([jy_show(), other_version])), 2)
        other_hall = my_show(hall_name="5号杜比全景声厅", version="2D")
        self.assertEqual(len(merge_showtimes([jy_show(), other_hall])), 2)

    def test_hall_name_note_suffix_still_merges(self):
        # 万达官网「招商银行信用卡-IMAX厅(激光)」vs
        # 猫眼「招商银行信用卡-IMAX厅(激光)-儿童需购票」应合并为一场
        merged = merge_showtimes([
            jy_show(provider="wanda", version="IMAX2D", language="英文",
                    hall_name="招商银行信用卡-IMAX厅(激光)", price=137.0),
            my_show(version="IMAX2D", language="英语",
                    hall_name="招商银行信用卡-IMAX厅(激光)-儿童需购票",
                    price=None)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].price, 137.0)

    def test_language_label_diff_still_merges(self):
        # 官网「中文」vs 猫眼「国语」不应阻止合并
        merged = merge_showtimes([
            jy_show(version="2D VIP厅", hall_name="2号厅", language="中文"),
            my_show(version="2D", hall_name="2号4K厅", language="国语")])
        self.assertEqual(len(merged), 1)


class TestDualLineWatcher(unittest.TestCase):
    def test_both_sources_same_show_notify_once(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网", [[jy_show()], [jy_show()]]),
                "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()], [my_show()]]),
            }
            watcher = make_watcher(d, providers)
            watch = watcher.config.watches[0]
            r1 = watcher.check_once(watch)
            self.assertIsNone(r1.error)
            self.assertEqual([r.matched for r in r1.source_results], [1, 1])
            self.assertEqual(len(r1.matched), 1)   # 合并后一场
            self.assertEqual(len(r1.fresh), 1)     # 只通知一次
            self.assertEqual(len(r1.fresh[0].sources), 2)
            r2 = watcher.check_once(watch)
            self.assertEqual(len(r2.fresh), 0)     # 第二轮不重复

    def test_one_source_fails_other_still_triggers(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网",
                                         [ProviderError("官网挂了")]),
                "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]]),
            }
            watcher = make_watcher(d, providers)
            r = watcher.check_once(watcher.config.watches[0])
            self.assertIsNone(r.error)  # 单源失败不算整轮失败
            self.assertEqual(len(r.source_errors), 1)
            self.assertEqual(len(r.fresh), 1)
            self.assertEqual(r.fresh[0].sources[0]["label"], "猫眼")

    def test_all_sources_fail_is_error(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网",
                                         [ProviderError("a")]),
                "maoyan": FakeProvider("maoyan", "猫眼",
                                       [ProviderError("b")]),
            }
            watcher = make_watcher(d, providers)
            r = watcher.check_once(watcher.config.watches[0])
            self.assertIsNotNone(r.error)
            self.assertEqual(r.fresh, [])

    def test_late_second_source_no_renotify_any(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网",
                                         [[jy_show()], [jy_show()]]),
                "maoyan": FakeProvider("maoyan", "猫眼",
                                       [[], [my_show()]]),  # 第二轮才同步到
            }
            watcher = make_watcher(d, providers)
            watch = watcher.config.watches[0]
            self.assertEqual(len(watcher.check_once(watch).fresh), 1)
            self.assertEqual(len(watcher.check_once(watch).fresh), 0)

    def test_trigger_policy_all_waits_for_both(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网",
                                         [[jy_show()], [jy_show()], [jy_show()]]),
                "maoyan": FakeProvider("maoyan", "猫眼",
                                       [[], [my_show()], [my_show()]]),
            }
            watcher = make_watcher(d, providers,
                                   watches=[dual_watch(trigger_policy="all")])
            watch = watcher.config.watches[0]
            self.assertEqual(len(watcher.check_once(watch).fresh), 0)  # 只一源
            self.assertEqual(len(watcher.check_once(watch).fresh), 1)  # 凑齐
            self.assertEqual(len(watcher.check_once(watch).fresh), 0)  # 只一次


class TestNotificationSources(unittest.TestCase):
    def test_text_and_json_carry_sources(self):
        merged = merge_showtimes([jy_show(), my_show()])
        # 手工补来源章（watcher 正常流程会盖）
        merged[0].sources = [
            {"source_id": "jycinema:1001", "provider": "jycinema",
             "label": "金逸官网", "cinema_id": "1001", "cinema_name": "金逸",
             "booking_url": jy_show().booking_url, "showtime_id": "jy1",
             "status": "on_sale"},
            {"source_id": "maoyan:20001", "provider": "maoyan",
             "label": "猫眼", "cinema_id": "20001", "cinema_name": "金逸",
             "booking_url": my_show().booking_url, "showtime_id": "my1",
             "status": "on_sale"},
        ]
        event = NotificationEvent(watch=dual_watch(), showtimes=merged,
                                  checked_at=datetime.now(TZ))
        self.assertIn("来源：金逸官网、猫眼", event.text)
        self.assertIn("金逸官网购票：https://www.jycinema.com", event.text)
        self.assertIn("猫眼购票：https://www.maoyan.com/cinema/20001", event.text)
        payload = event.to_dict()
        self.assertEqual([s["provider"] for s in payload["watch"]["sources"]],
                         ["jycinema", "maoyan"])
        self.assertEqual(len(payload["showtimes"][0]["sources"]), 2)


class TestStartTimeBoundaries(unittest.TestCase):
    """时间范围按开场时间匹配（含跨午夜场次的实际开场时刻）。"""

    def test_exact_boundaries_match(self):
        watch = dual_watch()
        self.assertTrue(showtime_matches(watch, jy_show(start_time=START)))
        self.assertTrue(showtime_matches(watch, jy_show(start_time=END)))

    def test_cross_midnight_by_actual_start(self):
        watch = dual_watch()  # 盯 2026-12-21 全天
        # 12-21 00:30 开场（凌晨场）命中
        self.assertTrue(showtime_matches(watch, jy_show(
            start_time=datetime(2026, 12, 21, 0, 30, tzinfo=TZ))))
        # 12-22 00:30 开场（猫眼 zeroFlag 次日放映、dt 为次日）不命中
        self.assertFalse(showtime_matches(watch, my_show(
            start_time=datetime(2026, 12, 22, 0, 30, tzinfo=TZ))))
        # 范围开始前一分钟不命中
        self.assertFalse(showtime_matches(watch, jy_show(
            start_time=datetime(2026, 12, 20, 23, 59, tzinfo=TZ))))


if __name__ == "__main__":
    unittest.main()


class TestSeatMonitoring(unittest.TestCase):
    def test_jycinema_seats_mapping(self):
        from cinema_watcher.providers.jycinema import JycinemaProvider

        class FakeHttp:
            def post_json(self, url, data=None, headers=None):
                return {"status": "S", "msg": "", "count": 1, "data": [{
                    "skuId": 1, "titlealt": "复仇者联盟5",
                    "showtimeFormat": "2026-12-21 19:30:00",
                    "screenName": "8号激光IMAX厅",
                    "sessionAttribute": "IMAX2D/原版",
                    "availableseats": "37", "seatsNumber": "322",
                    "priceincents": 14500, "cinemaId": 1001}]}
        provider = JycinemaProvider(FakeHttp(), TZ)
        shows = provider.fetch_showtimes(dual_watch())
        self.assertEqual(shows[0].seats_available, 37)
        self.assertEqual(shows[0].seats_total, 322)
        self.assertIn("余票 37/322", shows[0].describe())

    def test_merge_keeps_official_seats_and_maoyan_none_ok(self):
        merged = merge_showtimes([
            my_show(seats_available=None, seats_total=None),
            jy_show(seats_available=37, seats_total=322)])
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0].seats_available, merged[0].seats_total),
                         (37, 322))
        # 猫眼单源无余票：不报错、通知不显示余票
        merged_my = merge_showtimes([my_show()])
        self.assertIsNone(merged_my[0].seats_available)
        self.assertNotIn("余票", merged_my[0].describe())

    def test_low_seat_alert_once(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网", [
                    [jy_show(seats_available=200, seats_total=322)],
                    [jy_show(seats_available=40, seats_total=322)],
                    [jy_show(seats_available=30, seats_total=322)],
                ]),
                "maoyan": FakeProvider("maoyan", "猫眼", [[], [], []]),
            }
            watch = dual_watch(seat_alert={"enabled": True,
                                           "min_available": 50,
                                           "min_ratio": 0.2})
            watcher = make_watcher(d, providers, watches=[watch])
            r1 = watcher.check_once(watch)   # 放票，余票充足
            self.assertEqual((len(r1.fresh), len(r1.seat_alerts)), (1, 0))
            r2 = watcher.check_once(watch)   # 跌破阈值 -> 提醒一次
            self.assertEqual((len(r2.fresh), len(r2.seat_alerts)), (0, 1))
            r3 = watcher.check_once(watch)   # 继续跌 -> 不重复
            self.assertEqual(len(r3.seat_alerts), 0)

    def test_seat_alert_ratio_and_json_fields(self):
        with tempfile.TemporaryDirectory() as d:
            providers = {
                "jycinema": FakeProvider("jycinema", "金逸官网", [
                    [jy_show(seats_available=200, seats_total=322)],
                    # 60 >= min_available 50，但 60/322 < 0.2 -> 比例触发
                    [jy_show(seats_available=60, seats_total=322)],
                ]),
                "maoyan": FakeProvider("maoyan", "猫眼", [[], []]),
            }
            watch = dual_watch(seat_alert={"enabled": True,
                                           "min_available": 50,
                                           "min_ratio": 0.2})
            watcher = make_watcher(d, providers, watches=[watch])
            watcher.check_once(watch)
            r2 = watcher.check_once(watch)
            self.assertEqual(len(r2.seat_alerts), 1)
            event = NotificationEvent(watch=watch, showtimes=r2.seat_alerts,
                                      checked_at=datetime.now(TZ),
                                      event_type="low_seats")
            self.assertIn("余票不多", event.title)
            self.assertIn("余票 60/322", event.text)
            payload = event.to_dict()
            self.assertEqual(payload["showtimes"][0]["seats_available"], 60)
            self.assertEqual(payload["showtimes"][0]["seats_total"], 322)
