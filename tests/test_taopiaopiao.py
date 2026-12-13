import hashlib
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import MovieFilter, Watch
from cinema_watcher.http_client import ProviderError
from cinema_watcher.matching import showtime_matches
from cinema_watcher.models import ShowtimeStatus
from cinema_watcher.providers.taopiaopiao import TaopiaopiaoProvider

TZ = ZoneInfo("Asia/Shanghai")

# 按 2026-12-13 淘票票 mtop 接口真实字段裁剪的样本
SCHEDULE_RV = {
    "cinemaVo": {
        "cinemaId": 30001, "cinemaName": "示例影城（IMAX激光店）",
        "cinemaDetailUrl":
            "https://m.taopiaopiao.com/movies/cinemas/detail.html"
            "?cinemaid=30001",
    },
    "showVos": [{"showId": 1436069, "showName": "复仇者联盟5"}],
    "showScheduleMap": {"1436069": [
        {"dateDesc": "周日12-20", "scheduleVos": [
            {"scheduleId": 9001, "showTime": "2026-12-20 09:00:00",
             "hallName": "8号激光IMAX厅(儿童需购票)",
             "showVersion": "原版 IMAX2D", "sellFlag": 0,
             "tradePrice": 16000, "oriPrice": 16000},
            {"scheduleId": 9002, "showTime": "2026-12-20 13:45:00",
             "hallName": "5号杜比厅", "showVersion": "国语 2D",
             "sellFlag": 1, "tradePrice": 5500},
        ]},
        {"dateDesc": "周一12-21", "scheduleVos": [
            {"scheduleId": 9003, "showTime": "2026-12-21 14:40:00",
             "hallName": "8号激光IMAX厅(儿童需购票)",
             "showVersion": "原版 IMAX2D", "sellFlag": 0,
             "tradePrice": 16000},
        ]},
    ]},
}

SEARCH_RV = {"cinemas": [
    {"cinemaId": 30001, "cinemaName": "示例影城（IMAX激光店）",
     "address": "示例路1号", "city": "示例市", "scheduleCount": 219},
    {"cinemaId": 30002, "cinemaName": "示例影城（分店）",
     "address": "示例路2号", "city": "示例市", "scheduleCount": 0},
]}


class FakeHttp:
    """模拟 mtop 网关：首次无 token 返回 TOKEN_EMPTY 并下发 cookie，
    带对签名（md5(token&t&appKey&data)）才返回 SUCCESS。"""

    def __init__(self, rv_by_api):
        self.rv_by_api = rv_by_api
        self.calls = []

    def request(self, method, url, params=None, headers=None, **kw):
        self.calls.append((url, params, headers))
        api = params["api"]
        cookie = (headers or {}).get("Cookie", "")
        if "_m_h5_tk=" not in cookie:
            body = {"ret": ["FAIL_SYS_TOKEN_EMPTY::令牌为空"], "data": {}}
            resp_headers = {"Set-Cookie":
                            "_m_h5_tk=abc123_1797000000000; Path=/\n"
                            "_m_h5_tk_enc=enc456; Path=/"}
            return 200, json.dumps(body), resp_headers
        token = cookie.split("_m_h5_tk=")[1].split("_")[0].split(";")[0]
        expect = hashlib.md5(
            f"{token}&{params['t']}&12574478&{params['data']}"
            .encode()).hexdigest()
        if params["sign"] != expect or "_m_h5_tk_enc=" not in cookie:
            body = {"ret": ["FAIL_SYS_ILLEGAL_ACCESS::非法请求"],
                    "data": {}}
            return 200, json.dumps(body), {}
        body = {"ret": ["SUCCESS::调用成功"],
                "data": {"returnValue": self.rv_by_api[api]}}
        return 200, json.dumps(body, ensure_ascii=False), {}


def make_watch(day=20, **kw):
    base = dict(
        id="example", provider="taopiaopiao", cinema_id="30001",
        cinema_name="示例影城（IMAX激光店）",
        movie=MovieFilter(title="复仇者联盟5"),
        start=datetime(2026, 12, day, 0, 0, tzinfo=TZ),
        end=datetime(2026, 12, day, 23, 59, 59, tzinfo=TZ))
    base.update(kw)
    return Watch(**base)


def make_provider():
    http = FakeHttp({
        "mtop.film.MtopScheduleAPI.getNewCinemaSchedules": SCHEDULE_RV,
        "mtop.film.MtopSearchAPI.searchCinemas": SEARCH_RV,
    })
    return TaopiaopiaoProvider(http, TZ), http


class TestTaopiaopiao(unittest.TestCase):
    def test_token_handshake_and_field_mapping(self):
        provider, http = make_provider()
        shows = provider.fetch_showtimes(make_watch())
        # 首次 TOKEN_EMPTY + 带 cookie 重发成功
        self.assertEqual(len(http.calls), 2)
        # 范围前后各放宽一天：20 号两场 + 21 号一场都在返回内，
        # 精确过滤由匹配层做
        self.assertEqual(len(shows), 3)
        imax = shows[0]
        self.assertEqual(imax.movie_title, "复仇者联盟5")
        self.assertEqual(imax.version, "IMAX2D")
        self.assertEqual(imax.language, "原版")
        self.assertEqual(imax.price, 160.0)
        self.assertEqual(imax.status, ShowtimeStatus.ON_SALE)
        self.assertIn("cinemaid=30001", imax.booking_url)
        self.assertEqual(shows[1].language, "国语")
        self.assertEqual(shows[1].version, "2D")
        self.assertEqual(shows[1].status, ShowtimeStatus.NOT_ON_SALE)

    def test_cookie_reused_across_calls(self):
        provider, http = make_provider()
        provider.fetch_showtimes(make_watch())
        provider.fetch_showtimes(make_watch())
        # 第二次直接带 token，一次成功
        self.assertEqual(len(http.calls), 3)

    def test_version_language_filter(self):
        provider, _ = make_provider()
        watch = make_watch(day=21, version_keywords=["IMAX2D"],
                           language_keywords=["原版"])
        shows = provider.fetch_showtimes(watch)
        matched = [s for s in shows if showtime_matches(watch, s)]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].start_time.hour, 14)

    def test_search_cinemas(self):
        provider, _ = make_provider()
        results = provider.search_cinemas("示例影城", "440100",
                                          "23.13", "113.26")
        self.assertEqual(results[0]["id"], "30001")
        self.assertEqual(results[0]["nm"], "示例影城（IMAX激光店）")

    def test_resolve_by_name(self):
        provider, _ = make_provider()
        watch = make_watch(cinema_id="示例影城",
                           provider_options={"city_code": "440100"})
        shows = provider.fetch_showtimes(watch)
        self.assertTrue(shows)
        self.assertEqual(shows[0].cinema_id, "30001")

    def test_resolve_by_name_without_city_code(self):
        provider, _ = make_provider()
        with self.assertRaises(ProviderError):
            provider.fetch_showtimes(make_watch(cinema_id="示例影城"))

    def test_split_version(self):
        split = TaopiaopiaoProvider._split_version
        self.assertEqual(split("原版 IMAX2D"), ("原版", "IMAX2D"))
        self.assertEqual(split("粤语 2D"), ("粤语", "2D"))
        self.assertEqual(split("IMAX2D"), ("", "IMAX2D"))
        self.assertEqual(split(""), ("", ""))


if __name__ == "__main__":
    unittest.main()
