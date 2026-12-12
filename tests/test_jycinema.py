import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import MovieFilter, Watch
from cinema_watcher.http_client import ProviderError
from cinema_watcher.models import ShowtimeStatus
from cinema_watcher.providers.jycinema import JycinemaProvider

TZ = ZoneInfo("Asia/Shanghai")

# 裁剪自 2026-12-12 官网真实响应（只保留相关字段）
ITEM_IMAX = {
    "skuId": 25282662, "sessionOutId": "223083",
    "showtimeFormat": "2026-12-20 09:10:00",
    "titlealt": "复仇者联盟5", "filmName": "复仇者联盟5（IMAX 2D）",
    "filmId": 6581, "filmIdAlt": 6001,
    "screenId": 596, "screenName": "8号激光IMAX厅(儿童需购票)",
    "screenType": "IMAX", "screenTypeAlt": "IMAX厅",
    "sessionAttribute": "IMAX2D/原版", "language": "原版",
    "revision": "IMAX2D", "availableseats": "261", "seatsNumber": "322",
    "fullSeatFlag": False, "priceincents": 14500.0, "nonMemberPrice": 16000.0,
    "runTime": "151", "cinemaId": 1001, "cinemaOuterId": "9001",
    "cinemaFinCode": "156", "cinemaName": "金逸示例店IMAX店",
    "cinemaNameAlt": "金逸影城（示例激光IMAX店）",
    "areaId": "5817", "areaName": "示例区",
    # 大字段应被 raw 过滤掉
    "promotionInformation": "x" * 500, "ticketInformation": "y" * 500,
    "activityInfoList": [{"a": 1}], "url": "https://example.com/poster.jpg",
}
ITEM_SOLD_OUT = {
    **ITEM_IMAX, "skuId": 999, "sessionOutId": "999",
    "showtimeFormat": "2026-12-20 14:45:00", "titlealt": "悲惨世界",
    "filmName": "悲惨世界", "screenName": "7号厅", "screenTypeAlt": "普通厅",
    "sessionAttribute": "2D/中文", "language": "数字2D,国语",
    "availableseats": "0", "seatsNumber": "101", "fullSeatFlag": True,
    "priceincents": 6600.0,
}
ITEM_NO_ATTR = {
    **ITEM_IMAX, "skuId": 1000, "sessionAttribute": "",
    "language": "数字3D,英语", "screenTypeAlt": "",
}


class FakeHttp:
    """按 showtime 日期返回预置响应，记录请求。"""

    def __init__(self, by_date):
        self.by_date = by_date
        self.calls = []

    def post_json(self, url, data=None, headers=None, **kw):
        self.calls.append((url, data, headers))
        params = json.loads(data["params"])
        result = self.by_date[params["showtime"]]
        if isinstance(result, Exception):
            raise result
        return result


def make_watch(start="2026-12-20", end="2026-12-20", **kw):
    base = dict(
        id="w", provider="jycinema", cinema_id="1001",
        cinema_name="金逸影城（示例激光IMAX店）",
        movie=MovieFilter(title="复仇者联盟5"),
        start=datetime.fromisoformat(start + "T00:00:00").replace(tzinfo=TZ),
        end=datetime.fromisoformat(end + "T23:59:59").replace(tzinfo=TZ),
    )
    base.update(kw)
    return Watch(**base)


def ok(items):
    return {"status": "S", "msg": "", "count": len(items), "data": items}


class TestJycinema(unittest.TestCase):
    def provider(self, by_date):
        http = FakeHttp(by_date)
        return JycinemaProvider(http, TZ), http

    def test_field_mapping_and_version_language_split(self):
        p, http = self.provider({"2026-12-20": ok([ITEM_IMAX])})
        [s] = p.fetch_showtimes(make_watch())
        self.assertEqual(s.movie_title, "复仇者联盟5")
        self.assertEqual(s.movie_id, "6001")
        self.assertEqual(s.showtime_id, "25282662")
        self.assertEqual(s.cinema_name, "金逸影城（示例激光IMAX店）")
        self.assertEqual(s.hall_name, "8号激光IMAX厅(儿童需购票)")
        self.assertIn("IMAX2D", s.version)
        self.assertIn("IMAX厅", s.version)
        self.assertEqual(s.language, "原版")
        self.assertEqual(s.price, 145.0)
        self.assertEqual(s.status, ShowtimeStatus.ON_SALE)
        self.assertEqual(s.start_time,
                         datetime(2026, 12, 20, 9, 10, tzinfo=TZ))
        self.assertEqual(
            s.booking_url,
            "https://www.jycinema.com/html/default/schedule.html?cinemaId=1001")
        # raw 只留小字段
        self.assertNotIn("promotionInformation", s.raw)
        self.assertNotIn("activityInfoList", s.raw)
        # 影院名含 IMAX，放进 raw 会让版本过滤误命中全部场次
        self.assertNotIn("cinemaNameAlt", s.raw)
        self.assertNotIn("cinemaName", s.raw)
        self.assertEqual(s.raw["cinemaOuterId"], "9001")
        # 请求形态：params 为 JSON 字符串，filmIdAlt 默认空（全量）
        url, data, headers = http.calls[0]
        self.assertTrue(url.endswith(
            "/frontUIWebapp/appserver/commonItemSkuService/findItemSku"))
        params = json.loads(data["params"])
        self.assertEqual(params["cinemaId"], "1001")
        self.assertEqual(params["filmIdAlt"], "")
        self.assertEqual(params["showtime"], "2026-12-20")
        self.assertEqual(params["channelCode"], "J0005")
        self.assertEqual(params["channelId"], 7)

    def test_sold_out_mapping(self):
        p, _ = self.provider({"2026-12-20": ok([ITEM_SOLD_OUT])})
        [s] = p.fetch_showtimes(make_watch())
        self.assertEqual(s.status, ShowtimeStatus.SOLD_OUT)
        self.assertEqual(s.version.split()[0], "2D")
        self.assertEqual(s.language, "中文")

    def test_language_fallback_from_language_field(self):
        p, _ = self.provider({"2026-12-20": ok([ITEM_NO_ATTR])})
        [s] = p.fetch_showtimes(make_watch())
        self.assertEqual(s.language, "英语")

    def test_empty_data_means_not_on_sale_yet(self):
        p, _ = self.provider({"2026-12-21": ok([])})
        result = p.fetch_showtimes(
            make_watch(start="2026-12-21", end="2026-12-21"))
        self.assertEqual(result, [])

    def test_multi_day_requests_and_partial_failure(self):
        p, http = self.provider({
            "2026-12-20": ok([ITEM_IMAX]),
            "2026-12-21": ProviderError("HTTP 500"),
            "2026-12-22": ok([]),
        })
        result = p.fetch_showtimes(
            make_watch(start="2026-12-20", end="2026-12-22"))
        self.assertEqual(len(result), 1)          # 单日失败不拖垮整轮
        self.assertEqual(len(http.calls), 5)      # 逐日请求，失败日重试共 3 次

    def test_all_days_fail_raises(self):
        p, _ = self.provider({"2026-12-20": ProviderError("boom")})
        with self.assertRaises(ProviderError):
            p.fetch_showtimes(make_watch())

    def test_error_status_raises_with_msg(self):
        p, _ = self.provider({"2026-12-20": {
            "status": "E", "msg": "请求的方法不支持", "count": 0, "data": []}})
        with self.assertRaises(ProviderError) as ctx:
            p.fetch_showtimes(make_watch())
        self.assertIn("请求的方法不支持", str(ctx.exception))

    def test_provider_options(self):
        p, http = self.provider({"2026-12-20": ok([])})
        p.fetch_showtimes(make_watch(provider_options={
            "film_id_alt": 6001, "channel_code": "J0002", "channel_id": "3",
            "base_url": "https://example.com/"}))
        url, data, _ = http.calls[0]
        self.assertTrue(url.startswith("https://example.com/frontUIWebapp/"))
        params = json.loads(data["params"])
        self.assertEqual(params["filmIdAlt"], "6001")
        self.assertEqual(params["channelCode"], "J0002")

    def test_imax_version_filter_not_fooled_by_cinema_name(self):
        # 回归：影院名含 IMAX 时，非 IMAX 场次不能被版本过滤误命中
        from cinema_watcher.matching import showtime_matches
        item_2d = {**ITEM_IMAX, "skuId": 1001,
                   "screenName": "5号杜比厅(儿童需购票)",
                   "screenType": "VIP", "screenTypeAlt": "VIP厅",
                   "sessionAttribute": "2D/原版",
                   "filmName": "复仇者联盟5"}
        p, _ = self.provider({"2026-12-20": ok([ITEM_IMAX, item_2d])})
        watch = make_watch(version_keywords=["IMAX"])
        matched = [s for s in p.fetch_showtimes(watch)
                   if showtime_matches(watch, s)]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].showtime_id, "25282662")

    def test_range_too_long_rejected(self):
        p, http = self.provider({})
        with self.assertRaises(ProviderError):
            p.fetch_showtimes(
                make_watch(start="2026-12-01", end="2027-03-01"))
        self.assertEqual(http.calls, [])  # 超限时不发请求


if __name__ == "__main__":
    unittest.main()
