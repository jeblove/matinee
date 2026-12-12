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
from cinema_watcher.models import Showtime, ShowtimeStatus
from cinema_watcher.providers.wanda import (
    CLIENT_KEY, WandaProvider, mx_api_header, sign)

TZ = ZoneInfo("Asia/Shanghai")


def ms(year, month, day, hour, minute=0):
    return int(datetime(year, month, day, hour, minute,
                        tzinfo=TZ).timestamp() * 1000)


# 按 2026-12-12 万达接口真实字段裁剪的样本（示例商场店 storeId=3001）
SAMPLE = {
    "data": {"showtimeFilmInf": [{
        "filmId": 272554, "extFilmId": "ext-1",
        "showtimeFilmDateInf": [
            {"date": 20261221, "showtimesInf": {
                "minPrice": 7700, "showtimeCount": 2,
                "showtimeList": [
                    {"showtimeId": 9001, "realtime": ms(2026, 12, 21, 14, 10),
                     "hallId": 11, "hallName": "IMAX厅", "hallType": "IMAX",
                     "filmList": [{"filmName": "复仇者联盟5",
                                   "language": "英文", "version": "IMAX2D",
                                   "versionLanguage": "IMAX2D英文",
                                   "duration": 151}],
                     "salesPrice": 13700, "cinemaPrice": 16000,
                     "status": 1, "seatCount": 0},
                    {"showtimeId": 9002, "realtime": ms(2026, 12, 21, 10, 0),
                     "hallId": 12, "hallName": "5号厅", "hallType": "",
                     "filmList": [{"filmName": "复仇者联盟5",
                                   "language": "英文", "version": "2D",
                                   "versionLanguage": "2D英文",
                                   "duration": 151}],
                     "salesPrice": 7700, "cinemaPrice": 9000,
                     "status": 2, "seatCount": 0},
                ]}},
            {"date": 20261225, "showtimesInf": {
                "minPrice": 7700, "showtimeCount": 1,
                "showtimeList": [
                    {"showtimeId": 9003, "realtime": ms(2026, 12, 25, 14, 10),
                     "hallId": 11, "hallName": "IMAX厅", "hallType": "IMAX",
                     "filmList": [{"filmName": "复仇者联盟5",
                                   "language": "英文", "version": "IMAX2D",
                                   "versionLanguage": "IMAX2D英文",
                                   "duration": 151}],
                     "salesPrice": 13700, "status": 1, "seatCount": 0},
                ]}},
        ],
    }]},
}

CINEMAS = {"data": [
    {"storeId": 3001, "cinemaName": "万达影城（示例IMAXGT激光店）",
     "address": "示例市示例区示例商场"},
    {"storeId": 999, "cinemaName": "万达影城（南城蜂汇店）",
     "address": "示例市南城区"},
]}


class FakeHttp:
    """按 URL 路径分发样本，并记录调用（URL + 请求头）。"""

    def __init__(self):
        self.calls = []

    def get_json(self, url, params=None, headers=None):
        self.calls.append((url, headers or {}))
        if "/cinema/by_locationid.api" in url:
            return CINEMAS
        return SAMPLE


def make_watch(day=21, **kw):
    base = dict(
        id="wanda-example", provider="wanda", cinema_id="3001",
        cinema_name="万达影城（示例IMAXGT激光店）",
        movie=MovieFilter(title="复仇者联盟5"),
        start=datetime(2026, 12, day, 0, 0, tzinfo=TZ),
        end=datetime(2026, 12, day, 23, 59, 59, tzinfo=TZ))
    base.update(kw)
    return Watch(**base)


class TestWandaSign(unittest.TestCase):
    def test_sign_formula(self):
        ts = 1765500000000
        path = "/showtime/by_cinema.api"
        qs = "cinemaId=3001&json=true"
        expected = hashlib.md5(
            f"Wanda1_3{CLIENT_KEY}{ts}{path}?{qs}".encode()).hexdigest()
        self.assertEqual(sign(path, qs, ts), expected)

    def test_mx_api_header(self):
        header = json.loads(mx_api_header(
            "/showtime/by_cinema.api", "cinemaId=3001&json=true", 123))
        self.assertEqual(header["sCode"], "Wanda")
        self.assertEqual(header["cCode"], "1_3")
        self.assertEqual(header["appId"], "3")
        self.assertEqual(header["ts"], 123)
        self.assertEqual(header["heigth"], 720)  # 官方拼写错误，照抄
        self.assertEqual(header["check"], sign(
            "/showtime/by_cinema.api", "cinemaId=3001&json=true", 123))


class TestWanda(unittest.TestCase):
    def provider(self):
        self.http = FakeHttp()
        return WandaProvider(self.http, TZ)

    def test_field_mapping_price_status(self):
        shows = self.provider().fetch_showtimes(make_watch())
        self.assertEqual(len(shows), 2)  # 12-25 的在范围外被过滤
        imax = shows[0]
        self.assertEqual(imax.provider, "wanda")
        self.assertEqual(imax.cinema_id, "3001")
        self.assertEqual(imax.movie_title, "复仇者联盟5")
        self.assertEqual(imax.movie_id, "272554")
        self.assertEqual(imax.showtime_id, "9001")
        self.assertEqual(imax.start_time,
                         datetime(2026, 12, 21, 14, 10, tzinfo=TZ))
        self.assertEqual(imax.hall_name, "IMAX厅")
        self.assertEqual(imax.version, "IMAX2D")
        self.assertEqual(imax.language, "英文")
        self.assertEqual(imax.price, 137.0)  # 分 -> 元
        self.assertEqual(imax.status, ShowtimeStatus.ON_SALE)
        self.assertIsNone(imax.seats_available)  # seatCount 不可用
        self.assertIsNone(imax.seats_total)
        self.assertEqual(shows[1].price, 77.0)
        self.assertEqual(shows[1].status, ShowtimeStatus.UNKNOWN)
        # raw 不含影院名（店名含 IMAXGT，防版本过滤误命中）
        self.assertNotIn("示例商场", imax.raw_text.replace(
            imax.hall_name, "").replace(imax.movie_title, ""))

    def test_request_url_and_signature_header(self):
        self.provider().fetch_showtimes(make_watch())
        url, headers = self.http.calls[0]
        self.assertTrue(url.startswith(
            "https://cinema-api-prd-mx.wandafilm.com"
            "/showtime/by_cinema.api?cinemaId=3001&json=true"))
        mx = json.loads(headers["MX-API"])
        self.assertEqual(mx["check"], sign(
            "/showtime/by_cinema.api", "cinemaId=3001&json=true", mx["ts"]))

    def test_base_url_option(self):
        watch = make_watch(provider_options={
            "base_url": "https://ticket-api-prd-mx.wandafilm.com"})
        self.provider().fetch_showtimes(watch)
        self.assertTrue(self.http.calls[0][0].startswith(
            "https://ticket-api-prd-mx.wandafilm.com/"))

    def test_search_cinemas(self):
        results = self.provider().search_cinemas("示例IMAXGT", 88)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "3001")
        self.assertEqual(results[0]["name"],
                         "万达影城（示例IMAXGT激光店）")
        self.assertEqual(results[0]["nm"], results[0]["name"])
        self.assertIn("示例商场", results[0]["addr"])
        url, _ = self.http.calls[0]
        self.assertIn("/cinema/by_locationid.api?"
                      "locationId=88&lon=0&lat=0&json=true", url)

    def test_resolve_by_name(self):
        watch = make_watch(cinema_id="示例IMAXGT",
                           provider_options={"location_id": 88})
        shows = self.provider().fetch_showtimes(watch)
        self.assertEqual(len(shows), 2)
        self.assertEqual(shows[0].cinema_id, "3001")

    def test_resolve_by_name_without_location_id(self):
        watch = make_watch(cinema_id="示例IMAXGT")
        with self.assertRaises(ProviderError):
            self.provider().fetch_showtimes(watch)


class TestLanguageSynonyms(unittest.TestCase):
    def showtime(self, language):
        return Showtime(
            provider="wanda", cinema_id="3001", cinema_name="万达影城",
            movie_title="复仇者联盟5",
            start_time=datetime(2026, 12, 21, 14, 10, tzinfo=TZ),
            version="IMAX2D", language=language)

    def test_english_synonyms_both_ways(self):
        # 用户填「英语」应命中万达「英文」场次，反之亦然
        self.assertTrue(showtime_matches(
            make_watch(language_keywords=["英语"]), self.showtime("英文")))
        self.assertTrue(showtime_matches(
            make_watch(language_keywords=["英文"]), self.showtime("英语")))

    def test_mandarin_synonyms_and_exclude(self):
        self.assertTrue(showtime_matches(
            make_watch(language_keywords=["普通话"]), self.showtime("国语")))
        self.assertFalse(showtime_matches(
            make_watch(exclude_language_keywords=["普通话"]),
            self.showtime("国语")))

    def test_unrelated_language_still_rejected(self):
        self.assertFalse(showtime_matches(
            make_watch(language_keywords=["粤语"]), self.showtime("英文")))
        # 「中文」与「国语」是不同标注，不合并
        self.assertFalse(showtime_matches(
            make_watch(language_keywords=["中文"]), self.showtime("国语")))


if __name__ == "__main__":
    unittest.main()
