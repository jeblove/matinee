import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import (AppConfig, ConfigError, MovieFilter,
                                   Source, Watch, load_config)
from cinema_watcher.http_client import ProviderError
from cinema_watcher.merging import merge_showtimes
from cinema_watcher.models import Seat, Showtime, ShowtimeStatus
from cinema_watcher.notifiers import NotificationEvent
from cinema_watcher.providers.jycinema import JycinemaProvider
from cinema_watcher.seat_zone import parse_seat_zone, summarize_zone
from cinema_watcher.watcher import Watcher

TZ = ZoneInfo("Asia/Shanghai")
START = datetime(2026, 12, 21, 0, 0, tzinfo=TZ)
END = datetime(2026, 12, 21, 23, 59, 59, tzinfo=TZ)


def hall_seats(zone_available=True):
    """仿金逸示例店 8 号激光IMAX厅：12 排 A–L，G–I 排座号 5–32。"""
    seats = []
    for row in "ABCDEFGHIJKL":
        for number in range(5, 33):
            in_zone = row in "GHI" and 14 <= number <= 23
            available = zone_available or not in_zone
            seats.append(Seat(row=row, number=number, available=available,
                              column=number - 1,
                              status="0" if available else "1"))
    return seats


def make_watch(**kw) -> Watch:
    base = dict(
        id="w", movie=MovieFilter(title="复仇者联盟5"),
        start=START, end=END, cinema_name="金逸示例店",
        sources=[Source("jycinema", "1001", "金逸示例店", label="金逸官网"),
                 Source("maoyan", "20001", "金逸示例店", label="猫眼")])
    base.update(kw)
    return Watch(**base)


def jy_show(**kw) -> Showtime:
    base = dict(provider="jycinema", cinema_id="1001", cinema_name="金逸示例店",
                movie_title="复仇者联盟5", showtime_id="jy1",
                start_time=datetime(2026, 12, 21, 14, 40, tzinfo=TZ),
                hall_name="8号激光IMAX厅", version="IMAX2D IMAX厅",
                language="原版", price=145.0, seats_available=300,
                seats_total=322, status=ShowtimeStatus.ON_SALE,
                booking_url="https://www.jycinema.com/x",
                seat_map_ref={"provider": "jycinema",
                              "cinema_outer_id": "9001",
                              "session_id": "223083"})
    base.update(kw)
    return Showtime(**base)


def my_show(**kw) -> Showtime:
    base = dict(provider="maoyan", cinema_id="20001",
                cinema_name="金逸示例店", movie_title="复仇者联盟5",
                showtime_id="my1",
                start_time=datetime(2026, 12, 21, 14, 40, tzinfo=TZ),
                hall_name="8号IMAX激光厅", version="IMAX2D", language="原版",
                status=ShowtimeStatus.ON_SALE,
                booking_url="https://www.maoyan.com/cinema/20001")
    base.update(kw)
    return Showtime(**base)


class FakeProvider:
    """rounds: 每轮 fetch_showtimes 返回；seat_map: 列表/None/Exception。"""

    def __init__(self, name, label, rounds, seat_map="unsupported"):
        self.name = name
        self.display_name = label
        self.source_label = label
        self.rounds = list(rounds)
        self.seat_map = seat_map
        self.seat_map_calls = 0
        if seat_map != "unsupported":
            self.fetch_seat_map = self._fetch_seat_map

    def fetch_showtimes(self, watch):
        item = self.rounds.pop(0) if self.rounds else []
        if isinstance(item, Exception):
            raise item
        return list(item)

    def _fetch_seat_map(self, showtime):
        self.seat_map_calls += 1
        if isinstance(self.seat_map, Exception):
            raise self.seat_map
        return self.seat_map


def make_watcher(tmpdir, providers, watch, dry_run=False):
    config = AppConfig(watches=[watch], notifiers=[{"type": "console"}],
                       state_file=str(Path(tmpdir) / "state.json"))
    return Watcher(config, dry_run=dry_run,
                   provider_factory=lambda name: providers[name])


class TestParseSeatZone(unittest.TestCase):
    def test_diagonal_normalizes(self):
        z = parse_seat_zone("G15:I9")  # 对角坐标反着写也归一化
        self.assertEqual((z.row_from, z.row_to, z.seat_from, z.seat_to),
                         ("G", "I", 9, 15))
        self.assertEqual(z.label, "G–I排 9–15号")

    def test_separators_and_object_forms(self):
        for value in ("G14:I23", "G14-I23", "G14到I23", "G14至I23",
                      {"from": "I23", "to": "G14"},
                      {"rows": ["I", "G"], "seats": [23, 14]}):
            z = parse_seat_zone(value)
            self.assertEqual((z.row_from, z.row_to, z.seat_from, z.seat_to),
                             ("G", "I", 14, 23), value)

    def test_invalid_gives_clear_error_with_presets(self):
        for bad in ("中间", "G14", "14G:I23", "G0:I9", {"from": "G14"},
                    {"rows": ["G"], "seats": [14, 23]}, 123):
            if bad == "G14":
                continue  # 单座区域合法
            with self.assertRaises(ValueError) as cm:
                parse_seat_zone(bad, where="watches[0].seat_zone")
            self.assertIn("watches[0].seat_zone", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            parse_seat_zone("正中间")
        self.assertIn("中间区", str(cm.exception))  # 给出可选预设列表

    def test_config_load_and_error(self):
        def load(seat_zone):
            cfg = {"watches": [{
                "id": "w", "provider": "jycinema",
                "cinema": {"id": "1001", "name": "金逸示例店"},
                "movie": {"title": "复仇者联盟5"},
                "time_range": {"start": "2026-12-21T00:00:00",
                               "end": "2026-12-21T23:59:59"},
                "seat_zone": seat_zone}]}
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "config.json"
                p.write_text(json.dumps(cfg, ensure_ascii=False),
                             encoding="utf-8")
                return load_config(p).watches[0]
        self.assertEqual(load("中间区").seat_zone.preset, "中间区")
        self.assertEqual(load("G14:I23").seat_zone.label, "G–I排 14–23号")
        with self.assertRaises(ConfigError):
            load("不存在的区域")


class TestPresets(unittest.TestCase):
    def test_center_preset_resolves_on_imax_hall(self):
        # 12 排 A–L：中间区应解析接近 G–I 排、座号 14–23
        z = parse_seat_zone("中间区").resolve(hall_seats())
        self.assertEqual((z.row_from, z.row_to), ("G", "I"))
        self.assertEqual((z.seat_from, z.seat_to), (14, 23))
        self.assertEqual(z.label, "中间区（G–I排 14–23号）")

    def test_center_alias_and_object(self):
        self.assertEqual(parse_seat_zone("center").preset, "中间区")
        self.assertEqual(parse_seat_zone({"preset": "中间区"}).preset, "中间区")

    def test_other_presets_resolve_by_proportion(self):
        seats = hall_seats()
        back_center = parse_seat_zone("后排中间区").resolve(seats)
        self.assertEqual((back_center.row_from, back_center.row_to),
                         ("H", "K"))
        self.assertEqual((back_center.seat_from, back_center.seat_to),
                         (14, 23))
        front = parse_seat_zone("front").resolve(seats)
        self.assertEqual((front.row_from, front.row_to), ("A", "C"))
        self.assertEqual((front.seat_from, front.seat_to), (5, 32))
        back = parse_seat_zone("后排区").resolve(seats)
        self.assertEqual((back.row_from, back.row_to), ("J", "L"))
        self.assertEqual((back.seat_from, back.seat_to), (5, 32))

    def test_preset_scales_with_hall_size(self):
        # 小厅 6 排 A–F、座号 1–12：中间区按比例算，不写死 G–I
        seats = [Seat(row=r, number=n, available=True)
                 for r in "ABCDEF" for n in range(1, 13)]
        z = parse_seat_zone("中间区").resolve(seats)
        self.assertEqual((z.row_from, z.row_to), ("D", "E"))
        self.assertEqual((z.seat_from, z.seat_to), (5, 8))


class TestSummarizeZone(unittest.TestCase):
    def test_available_zone(self):
        text, summary = summarize_zone(hall_seats(), parse_seat_zone("中间区"))
        self.assertIn("目标区域 中间区（G–I排 14–23号）：可用 30/30", text)
        self.assertIn("最靠中间可用", text)
        self.assertEqual(summary["zone_available"], 30)

    def test_sold_out_zone_gives_outside_fallback(self):
        text, summary = summarize_zone(hall_seats(zone_available=False),
                                       parse_seat_zone("G14:I23"))
        self.assertIn("已售完（0/30）", text)
        self.assertIn("区域外最靠中间可用", text)
        self.assertTrue(summary["outside_nearest_available"])

    def test_zone_not_in_hall(self):
        text, _ = summarize_zone(hall_seats(), parse_seat_zone("Z1:Z9"))
        self.assertIn("该区域无座位", text)


class TestWatcherEnrichment(unittest.TestCase):
    def _run(self, providers, watch):
        with tempfile.TemporaryDirectory() as d:
            watcher = make_watcher(d, providers, watch)
            return watcher.check_once(watch)

    def test_zone_info_attached_to_notification(self):
        providers = {
            "jycinema": FakeProvider("jycinema", "金逸官网", [[jy_show()]],
                                     seat_map=hall_seats()),
            "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]]),
        }
        watch = make_watch(seat_zone="中间区")
        r = self._run(providers, watch)
        self.assertEqual(len(r.fresh), 1)
        self.assertIn("目标区域 中间区（G–I排 14–23号）：可用 30/30",
                      r.fresh[0].seat_zone_info)
        event = NotificationEvent(watch=watch, showtimes=r.fresh,
                                  checked_at=datetime.now(TZ))
        self.assertIn("目标区域 中间区", event.text)
        self.assertEqual(
            event.to_dict()["showtimes"][0]["seat_zone_summary"]
            ["zone_available"], 30)

    def test_sold_out_zone_still_triggers(self):
        # 关键语义：区域售完绝不阻止通知
        providers = {
            "jycinema": FakeProvider(
                "jycinema", "金逸官网", [[jy_show()]],
                seat_map=hall_seats(zone_available=False)),
            "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]]),
        }
        r = self._run(providers, make_watch(seat_zone="中间区"))
        self.assertIsNone(r.error)
        self.assertEqual(len(r.fresh), 1)
        self.assertIn("已售完", r.fresh[0].seat_zone_info)
        self.assertIn("退而求其次", r.fresh[0].seat_zone_info)

    def test_seat_map_failure_still_triggers(self):
        providers = {
            "jycinema": FakeProvider(
                "jycinema", "金逸官网", [[jy_show()]],
                seat_map=ProviderError("座位图接口挂了")),
            "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]]),
        }
        r = self._run(providers, make_watch(seat_zone="G14:I23"))
        self.assertIsNone(r.error)
        self.assertEqual(len(r.fresh), 1)
        self.assertIn("座位信息查询失败", r.fresh[0].seat_zone_info)

    def test_no_seat_map_provider_degrades(self):
        # 只有猫眼（不支持座位图）：照常通知，注明无座位图信息
        providers = {
            "jycinema": FakeProvider("jycinema", "金逸官网",
                                     [ProviderError("官网挂了")]),
            "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]]),
        }
        r = self._run(providers, make_watch(seat_zone="中间区"))
        self.assertEqual(len(r.fresh), 1)
        self.assertIn("数据源无座位图信息", r.fresh[0].seat_zone_info)

    def test_no_seat_zone_no_seat_map_request(self):
        jy = FakeProvider("jycinema", "金逸官网", [[jy_show()]],
                          seat_map=hall_seats())
        providers = {"jycinema": jy,
                     "maoyan": FakeProvider("maoyan", "猫眼", [[my_show()]])}
        r = self._run(providers, make_watch())  # 未配 seat_zone
        self.assertEqual(len(r.fresh), 1)
        self.assertEqual(jy.seat_map_calls, 0)
        self.assertEqual(r.fresh[0].seat_zone_info, "")

    def test_only_notified_showtimes_queried(self):
        # 已通知过的场次下一轮不再查座位图
        jy = FakeProvider("jycinema", "金逸官网",
                          [[jy_show()], [jy_show()]], seat_map=hall_seats())
        providers = {"jycinema": jy,
                     "maoyan": FakeProvider("maoyan", "猫眼", [[], []])}
        watch = make_watch(seat_zone="中间区")
        with tempfile.TemporaryDirectory() as d:
            watcher = make_watcher(d, providers, watch)
            watcher.check_once(watch)
            watcher.check_once(watch)
        self.assertEqual(jy.seat_map_calls, 1)

    def test_low_seat_alert_carries_zone(self):
        providers = {
            "jycinema": FakeProvider("jycinema", "金逸官网", [
                [jy_show(seats_available=200)],
                [jy_show(seats_available=40)],
            ], seat_map=hall_seats()),
            "maoyan": FakeProvider("maoyan", "猫眼", [[], []]),
        }
        watch = make_watch(
            seat_zone="中间区",
            seat_alert={"enabled": True, "min_available": 50,
                        "min_ratio": 0.2})
        with tempfile.TemporaryDirectory() as d:
            watcher = make_watcher(d, providers, watch)
            watcher.check_once(watch)
            r2 = watcher.check_once(watch)
        self.assertEqual(len(r2.seat_alerts), 1)
        self.assertIn("目标区域 中间区", r2.seat_alerts[0].seat_zone_info)

    def test_merge_prefers_seat_map_source(self):
        merged = merge_showtimes([my_show(), jy_show()])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].seat_map_ref.get("provider"), "jycinema")
        # 主条目无引用时从其他源继承
        merged2 = merge_showtimes([
            jy_show(price=None, seats_available=None, seat_map_ref={}),
            my_show(seat_map_ref={"provider": "maoyan", "x": 1})])
        self.assertEqual(merged2[0].seat_map_ref.get("provider"), "maoyan")


class TestJycinemaSeatMap(unittest.TestCase):
    def _provider(self, payload):
        class FakeHttp:
            def __init__(self):
                self.calls = []

            def post_json(self, url, data=None, headers=None):
                self.calls.append((url, data))
                if isinstance(payload, Exception):
                    raise payload
                return payload
        http = FakeHttp()
        return JycinemaProvider(http, TZ), http

    def test_parse_seat_map_fixture(self):
        payload = {"status": "S", "msg": "座位图刷新成功！", "data": {
            "rowSize": 13, "maxColumnSize": 35,
            "seatMapInfo": [
                {"data": [
                    {"physicalRowName": "G", "columnIndex": 13,
                     "seatCode": "44001311#06#14", "status": "1"},
                    {"physicalRowName": "G", "columnIndex": 16,
                     "seatCode": "44001311#06#17", "status": "0"},
                    {"physicalRowName": "H", "columnIndex": 17,
                     "seatCode": "44001311#07#18", "status": "5"},
                ]},
            ]}}
        provider, http = self._provider(payload)
        seats = provider.fetch_seat_map(jy_show())
        self.assertEqual([(s.label, s.available) for s in seats],
                         [("G14", False), ("G17", True), ("H18", False)])
        url, data = http.calls[0]
        self.assertIn("seatInformationMapService/findSeatMap", url)
        self.assertEqual(json.loads(data["params"]),
                         {"cinemaOutId": "9001", "sessionId": "223083"})

    def test_missing_ids_returns_none(self):
        provider, http = self._provider({"status": "S", "data": {}})
        show = jy_show(seat_map_ref={}, raw={})
        self.assertIsNone(provider.fetch_seat_map(show))
        self.assertEqual(http.calls, [])

    def test_failure_raises_provider_error(self):
        provider, _ = self._provider(ProviderError("boom"))
        with self.assertRaises(ProviderError):
            provider.fetch_seat_map(jy_show())
        provider2, _ = self._provider({"status": "F", "msg": "bad"})
        with self.assertRaises(ProviderError):
            provider2.fetch_seat_map(jy_show())

    def test_showtime_carries_seat_map_ref(self):
        class FakeHttp:
            def post_json(self, url, data=None, headers=None):
                return {"status": "S", "msg": "", "count": 1, "data": [{
                    "skuId": 1, "sessionOutId": "223083",
                    "cinemaOuterId": "9001", "titlealt": "复仇者联盟5",
                    "showtimeFormat": "2026-12-21 14:40:00",
                    "screenName": "8号激光IMAX厅",
                    "sessionAttribute": "IMAX2D/原版",
                    "availableseats": "300", "seatsNumber": "322",
                    "priceincents": 14500, "cinemaId": 1001}]}
        provider = JycinemaProvider(FakeHttp(), TZ)
        shows = provider.fetch_showtimes(make_watch())
        self.assertEqual(shows[0].seat_map_ref["cinema_outer_id"], "9001")
        self.assertEqual(shows[0].seat_map_ref["session_id"], "223083")


if __name__ == "__main__":
    unittest.main()
