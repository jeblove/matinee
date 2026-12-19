import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import MovieFilter, Watch
from cinema_watcher.http_client import ProviderError
from cinema_watcher.matching import showtime_matches
from cinema_watcher.models import ShowtimeStatus
from cinema_watcher.providers.maoyan import MaoyanProvider

TZ = ZoneInfo("Asia/Shanghai")

# 按 2026-12-12 猫眼接口真实字段裁剪的样本
SAMPLE = {
    "cinemaId": 20002,
    "showData": {
        "cinemaId": 20002,
        "cinemaName": "示例影城（IMAX激光店）",
        "movies": [{
            "id": 1474442, "nm": "复仇者联盟5", "dur": 151,
            "shows": [
                {"showDate": "2026-12-20", "plist": [
                    {"dt": "2026-12-20", "tm": "09:00", "th": "9号IMAX激光厅",
                     "lang": "原版", "tp": "IMAX2D", "seqNo": "202612200001",
                     "ticketStatus": 0, "enterShowSeat": 1},
                    {"dt": "2026-12-20", "tm": "13:45", "th": "8号VIP厅",
                     "lang": "原版", "tp": "2D", "seqNo": "202612200002",
                     "ticketStatus": 0, "enterShowSeat": 0},
                ]},
            ],
        }],
    },
}


class FakeHttp:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get_json(self, url, params=None, headers=None):
        self.calls.append((url, params))
        return self.payload


def make_watch(day=20, **kw):
    base = dict(
        id="example", provider="maoyan", cinema_id="20002",
        cinema_name="示例影城（IMAX激光店）",
        movie=MovieFilter(title="复仇者联盟5"),
        start=datetime(2026, 12, day, 0, 0, tzinfo=TZ),
        end=datetime(2026, 12, day, 23, 59, 59, tzinfo=TZ))
    base.update(kw)
    return Watch(**base)


class TestMaoyan(unittest.TestCase):
    def provider(self, payload=SAMPLE):
        return MaoyanProvider(FakeHttp(payload), TZ)

    def test_field_mapping_and_status(self):
        shows = self.provider().fetch_showtimes(make_watch())
        self.assertEqual(len(shows), 2)
        imax = shows[0]
        self.assertEqual(imax.movie_title, "复仇者联盟5")
        self.assertEqual(imax.version, "IMAX2D")
        self.assertEqual(imax.language, "原版")
        self.assertEqual(imax.hall_name, "9号IMAX激光厅")
        self.assertEqual(imax.status, ShowtimeStatus.ON_SALE)
        self.assertIsNone(imax.price)  # 猫眼票价字体混淆，不解码
        self.assertEqual(shows[1].status, ShowtimeStatus.SOLD_OUT)

    def test_version_filter(self):
        watch = make_watch(version_keywords=["IMAX"])
        shows = self.provider().fetch_showtimes(watch)
        matched = [s for s in shows if showtime_matches(watch, s)]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].hall_name, "9号IMAX激光厅")

    def test_unreleased_date_returns_nothing_matched(self):
        # 12-21 未放票：接口里没有该日期，命中应为 0（不报错）
        watch = make_watch(day=21)
        shows = self.provider().fetch_showtimes(watch)
        matched = [s for s in shows if showtime_matches(watch, s)]
        self.assertEqual(matched, [])

    def test_resolve_by_name_requires_city_id(self):
        watch = make_watch(cinema_id="示例影城")
        with self.assertRaises(ProviderError):
            self.provider().fetch_showtimes(watch)

    def test_resolve_by_name(self):
        class SearchHttp(FakeHttp):
            def get_json(self, url, params=None, headers=None):
                self.calls.append((url, params))
                if "search" in url:
                    return {"cinemas": {"list": [
                        {"id": 20002, "nm": "示例影城（IMAX激光店）"}]}}
                return SAMPLE
        http = SearchHttp(SAMPLE)
        provider = MaoyanProvider(http, TZ)
        watch = make_watch(cinema_id="示例影城",
                           provider_options={"city_id": 20})
        shows = provider.fetch_showtimes(watch)
        self.assertEqual(len(shows), 2)
        self.assertEqual(shows[0].cinema_id, "20002")

    def test_search_movies_filters_old_and_splits_versions(self):
        today = datetime.now(TZ).date()
        fmt = lambda d: d.isoformat() + " 09:00"  # noqa: E731
        payload = {"movies": {"list": [
            # 预售片：showst=4，上映日在未来
            {"id": 1, "nm": "复仇者联盟5", "enm": "Avengers 5",
             "rt": fmt(today + timedelta(days=4)),
             "ver": "IMAX 2D/CINITY 3D", "showst": 4},
            # 已下映旧片：showst=2，上映日很久以前 -> 丢弃
            {"id": 2, "nm": "复仇者联盟3", "rt": "2018-05-11 00:00",
             "ver": "IMAX 3D", "showst": 2},
            # 热映片：showst=3
            {"id": 3, "nm": "正在热映的片", "rt": fmt(today - timedelta(days=3)),
             "ver": "2D", "showst": 3},
            # showst 异常但上映日在最近 45 天内 -> 保留（热映兜底）
            {"id": 4, "nm": "刚上映的片", "rt": fmt(today - timedelta(days=10)),
             "ver": "", "showst": 2},
            # showst 异常且上映超过 45 天 -> 丢弃
            {"id": 5, "nm": "下映不久的片", "rt": fmt(today - timedelta(days=60)),
             "ver": "2D", "showst": 1},
        ]}}
        http = FakeHttp(payload)
        movies = MaoyanProvider(http, TZ).search_movies("复仇者", 20)
        self.assertEqual([m["name"] for m in movies],
                         ["复仇者联盟5", "正在热映的片", "刚上映的片"])
        presale = movies[0]
        self.assertEqual(presale["versions"], ["IMAX 2D", "CINITY 3D"])
        self.assertEqual(presale["status_label"], "预售")
        self.assertEqual(presale["release_date"],
                         (today + timedelta(days=4)).isoformat())
        self.assertEqual(movies[1]["status_label"], "热映")
        self.assertEqual(movies[2]["versions"], [])
        # 请求参数：stype=-1 搜电影
        url, params = http.calls[0]
        self.assertIn("/ajax/search", url)
        self.assertEqual(params, {"kw": "复仇者", "cityId": 20, "stype": -1})

    def test_search_movies_include_undated(self):
        # 待定档条目 rt 为空：默认过滤，上映首日订阅时保留
        payload = {"movies": {"list": [
            {"id": 9, "nm": "示例大片（下）", "rt": "", "ver": "",
             "showst": 2},
            {"id": 10, "nm": "示例大片", "rt": "2027-02-06",
             "ver": "", "showst": 1},
        ]}}
        provider = MaoyanProvider(FakeHttp(payload), TZ)
        self.assertEqual(
            [m["name"] for m in provider.search_movies("示例大片", 20)],
            ["示例大片"])
        movies = provider.search_movies(
            "示例大片", 20, include_undated=True)
        self.assertEqual([m["name"] for m in movies],
                         ["示例大片（下）", "示例大片"])
        self.assertEqual(movies[0]["release_date"], "")
        self.assertEqual(movies[0]["status_label"], "待定档")
        self.assertEqual(movies[1]["status_label"], "待映")

    def test_search_movies_empty_payload(self):
        self.assertEqual(
            MaoyanProvider(FakeHttp({}), TZ).search_movies("不存在", 20), [])

    def test_fetch_movie_options_collects_real_values(self):
        payload = {"showData": {"movies": [
            {"nm": "复仇者联盟5", "shows": [
                {"showDate": "2026-12-20", "plist": [
                    {"dt": "2026-12-20", "tm": "09:00",
                     "th": "8号IMAX激光厅", "lang": "原版", "tp": "2D"},
                    {"dt": "2026-12-20", "tm": "12:00",
                     "th": "5号杜比厅", "lang": "国语", "tp": "2D"},
                    # 括号提示语里的 3D 不是该厅版本，不应收集
                    {"dt": "2026-12-20", "tm": "14:00",
                     "th": "1号激光厅（观影3D影片需自备3D眼镜）",
                     "lang": "原版", "tp": "2D"},
                    # 异日场次不收集
                    {"dt": "2026-12-21", "tm": "09:00",
                     "th": "9号CINITY厅", "lang": "英语", "tp": "3D"},
                ]},
            ]},
            # 异片不收集
            {"nm": "别的电影", "shows": [
                {"showDate": "2026-12-20", "plist": [
                    {"dt": "2026-12-20", "tm": "10:00",
                     "th": "2号中国巨幕厅", "lang": "粤语", "tp": "3D"},
                ]},
            ]},
        ]}}
        http = FakeHttp(payload)
        options = MaoyanProvider(http, TZ).fetch_movie_options(
            "20001", "复仇者联盟5", "2026-12-20")
        self.assertEqual(options["versions"],
                         ["2D", "IMAX", "激光", "杜比"])
        self.assertEqual(options["languages"], ["原版", "国语"])
        self.assertEqual(options["halls"], [
            "8号IMAX激光厅", "5号杜比厅",
            "1号激光厅（观影3D影片需自备3D眼镜）"])
        self.assertEqual(options["showtime_count"], 3)
        self.assertEqual(options["scope"], "date")
        # earliest_date 跨全部日期取最早（含异日场次），异片不算
        self.assertEqual(options["earliest_date"], "2026-12-20")
        url, params = http.calls[0]
        self.assertIn("/ajax/cinemaDetail", url)
        self.assertEqual(params, {"cinemaId": "20001"})

    def test_fetch_movie_options_aggregates_other_dates(self):
        # 目标日未放票 -> 聚合该影院该片其他已放票日期，scope=cinema
        options = self.provider().fetch_movie_options(
            "20002", "复仇者联盟5", "2026-12-21")
        self.assertEqual(options["scope"], "cinema")
        self.assertEqual(options["showtime_count"], 2)
        self.assertEqual(options["languages"], ["原版"])
        self.assertIn("IMAX2D", options["versions"])
        self.assertIn("激光", options["versions"])
        # 日期为空（还没选日期）同样聚合
        options = self.provider().fetch_movie_options(
            "20002", "复仇者联盟5", "")
        self.assertEqual(options["scope"], "cinema")
        self.assertEqual(options["showtime_count"], 2)
        self.assertEqual(options["languages"], ["原版"])

    def test_fetch_movie_options_no_showtimes_scope_none(self):
        # 该影院暂无该片任何排片 -> scope=none，空集合，不报错
        options = self.provider().fetch_movie_options(
            "20002", "不存在的电影", "2026-12-20")
        self.assertEqual(options, {"versions": [], "languages": [],
                                   "halls": [], "showtime_count": 0,
                                   "scope": "none", "earliest_date": ""})

    def test_fetch_movie_options_earliest_date_preview(self):
        # 提前点映：最早场次早于上映日，earliest_date 应报点映日
        payload = {"showData": {"movies": [
            {"nm": "复仇者联盟5", "shows": [
                {"showDate": "2026-12-16", "plist": [
                    {"dt": "2026-12-16", "tm": "09:00",
                     "th": "8号IMAX激光厅", "lang": "原版", "tp": "2D"}]},
                {"showDate": "2026-12-14", "plist": [
                    {"dt": "2026-12-14", "tm": "19:30",
                     "th": "8号IMAX激光厅", "lang": "原版", "tp": "2D"}]},
            ]},
        ]}}
        options = MaoyanProvider(FakeHttp(payload), TZ).fetch_movie_options(
            "20001", "复仇者联盟5", "2026-12-21")
        self.assertEqual(options["earliest_date"], "2026-12-14")
        self.assertEqual(options["scope"], "cinema")


if __name__ == "__main__":
    unittest.main()
