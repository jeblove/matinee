import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.models import Seat, Showtime, ShowtimeStatus
from cinema_watcher.web.config import WebConfig
from cinema_watcher.web.mailer import Mailer
from cinema_watcher.web.server import render_page
from cinema_watcher.web.service import SubscriptionService, WebError
from cinema_watcher.web.store import SubscriptionStore
from cinema_watcher.web.config import SmtpConfig

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=TZ)


def show(**kw):
    base = dict(provider="maoyan", cinema_id="20001",
                cinema_name="金逸示例店", movie_title="复仇者联盟5",
                showtime_id="s1",
                start_time=datetime(2026, 12, 21, 14, 40, tzinfo=TZ),
                hall_name="8号IMAX激光厅", version="IMAX2D",
                language="原版", status=ShowtimeStatus.ON_SALE,
                booking_url="https://www.maoyan.com/cinema/20001")
    base.update(kw)
    return Showtime(**base)


class FakeProvider:
    def __init__(self, name, showtimes, seat_map=None, movies=None,
                 movies_error=False, options=None, options_error=False):
        self.name = name
        self.showtimes = showtimes
        self.seat_map = seat_map
        self.fetch_calls = 0
        self.seat_map_calls = 0
        # 默认有一部可订的真实电影，现有订阅测试的片名校验能通过
        self.movies = movies if movies is not None else [{
            "id": "1", "name": "复仇者联盟5",
            "release_date": "2026-12-16",
            "versions": ["IMAX 2D", "CINITY 3D"], "status_label": "预售"}]
        self.movies_error = movies_error
        self.movie_search_calls = []
        self.options = options if options is not None else {
            "versions": ["2D", "IMAX", "激光"], "languages": ["原版"],
            "halls": ["8号IMAX激光厅"], "showtime_count": 5,
            "scope": "date", "earliest_date": "2026-12-16"}
        self.options_error = options_error
        self.options_calls = []

    def fetch_showtimes(self, watch):
        self.fetch_calls += 1
        return list(self.showtimes)

    def fetch_seat_map(self, showtime):
        self.seat_map_calls += 1
        return self.seat_map

    def search_cinemas(self, keyword, city_id):
        return [{"id": 20001, "nm": "金逸影城（示例激光IMAX店）",
                 "addr": "示例区"}]

    def search_movies(self, keyword, city_id, include_undated=False):
        self.movie_search_calls.append((keyword, city_id))
        if self.movies_error:
            raise RuntimeError("maoyan down")
        return list(self.movies)

    def fetch_movie_options(self, cinema_id, movie_title, date_str):
        self.options_calls.append((cinema_id, movie_title, date_str))
        if self.options_error:
            raise RuntimeError("maoyan down")
        return dict(self.options)


class FakeMailer:
    dev_mode = True

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send(self, to, subject, body):
        if self.fail:
            from cinema_watcher.web.mailer import MailError
            raise MailError("smtp down")
        self.sent.append({"to": to, "subject": subject, "body": body})
        return None


def make_service(tmp, providers=None, mailer=None, now=NOW, **cfg_kw):
    # 测试默认关验证码与激活即时检查（各自有专门用例开启验证），
    # 保证既有用例流程确定性
    cfg_kw.setdefault("captcha_enabled", False)
    cfg_kw.setdefault("immediate_check_on_verify", False)
    config = WebConfig(
        invite_codes=["letmein"], database=str(Path(tmp) / "web.db"),
        outbox_dir=str(Path(tmp) / "outbox"),
        base_url="https://tickets.example.com",
        preset_cinemas=[{
            "name": "金逸示例店双线",
            "sources": [
                {"provider": "jycinema", "label": "金逸官网",
                 "cinema": {"id": "1001", "name": "金逸示例店"}},
                {"provider": "maoyan", "label": "猫眼",
                 "cinema": {"id": "20001", "name": "金逸示例店"}},
            ]}], **cfg_kw)
    providers = providers or {}
    service = SubscriptionService(
        config, SubscriptionStore(config.database),
        mailer or FakeMailer(),
        provider_factory=lambda name: providers[name],
        now_fn=lambda: now)
    return service


def form(**kw):
    base = {"invite_code": "letmein", "email": "a@example.com",
            "cinema_id": "20001", "cinema_name": "金逸示例店",
            "movie_title": "复仇者联盟5", "date": "2026-12-21"}
    base.update(kw)
    return base


def token_from(mail, kind):
    m = re.search(rf"/{kind}\?token=([\w\-]+)", mail["body"])
    assert m, mail["body"]
    return m.group(1)


class CreateVerifyCancelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.service = make_service(self.tmp.name, mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_pending_then_verify_activates(self):
        sub = self.service.create_subscription(form(), ip="1.2.3.4")
        self.assertEqual(sub.status, "pending")
        self.assertEqual(len(self.mailer.sent), 1)
        self.assertIn("/verify?token=", self.mailer.sent[0]["body"])
        self.assertIn("/cancel?token=", self.mailer.sent[0]["body"])
        token = token_from(self.mailer.sent[0], "verify")
        verified = self.service.verify(token)
        self.assertEqual(verified.status, "active")
        # 重复点验证链接幂等
        self.assertEqual(self.service.verify(token).status, "active")

    def test_wrong_invite_rejected(self):
        with self.assertRaises(WebError) as ctx:
            self.service.create_subscription(form(invite_code="nope"))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(self.mailer.sent, [])

    def test_bad_email_and_past_date_rejected(self):
        with self.assertRaises(WebError):
            self.service.create_subscription(form(email="not-an-email"))
        with self.assertRaises(WebError):
            self.service.create_subscription(form(date="2026-12-01"))

    def test_cancel_via_token(self):
        self.service.create_subscription(form())
        token = token_from(self.mailer.sent[0], "cancel")
        self.assertEqual(self.service.cancel(token).status, "cancelled")
        with self.assertRaises(WebError):
            self.service.verify(token_from(self.mailer.sent[0], "verify"))

    def test_token_stored_hashed(self):
        self.service.create_subscription(form())
        token = token_from(self.mailer.sent[0], "verify")
        import sqlite3
        rows = sqlite3.connect(self.service.config.database).execute(
            "SELECT verify_token_hash FROM subscriptions").fetchall()
        self.assertNotIn(token, rows[0][0])
        self.assertEqual(len(rows[0][0]), 64)

    def test_rate_limit_and_open_cap(self):
        svc = make_service(self.tmp.name, mailer=FakeMailer(),
                           submit_per_ip_per_hour=2,
                           max_active_per_email=10)
        svc.create_subscription(form(email="a@example.com"), ip="9.9.9.9")
        svc.create_subscription(form(email="b@example.com"), ip="9.9.9.9")
        with self.assertRaises(WebError) as ctx:
            svc.create_subscription(form(email="c@example.com"),
                                    ip="9.9.9.9")
        self.assertEqual(ctx.exception.status, 429)

        svc2 = make_service(self.tmp.name, mailer=FakeMailer(),
                            max_active_per_email=1,
                            submit_per_email_per_hour=99)
        svc2.config.database = str(Path(self.tmp.name) / "web2.db")
        svc2.store = SubscriptionStore(svc2.config.database)
        svc2.create_subscription(form())
        with self.assertRaises(WebError) as ctx:
            svc2.create_subscription(form())
        self.assertEqual(ctx.exception.status, 429)

    def test_preset_cinema_dual_sources(self):
        sub = self.service.create_subscription(form(
            preset_cinema="金逸示例店双线", cinema_id="", cinema_name=""))
        self.assertEqual([s["provider"] for s in sub.sources],
                         ["jycinema", "maoyan"])


class CheckOnceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _active_sub(self, **kw):
        before = len(self.mailer.sent)
        sub = self.service.create_subscription(form(**kw))
        self.service.verify(token_from(self.mailer.sent[before], "verify"))
        return sub

    def test_unverified_not_watched(self):
        self.service.create_subscription(form())
        stats = self.service.check_once()
        self.assertEqual(stats["active"], 0)
        self.assertEqual(self.maoyan.fetch_calls, 0)
        self.assertEqual(len(self.mailer.sent), 1)  # 只有验证邮件

    def test_notify_once_then_done(self):
        sub = self._active_sub()
        stats = self.service.check_once()
        self.assertEqual(stats["notified"], 1)
        notify = self.mailer.sent[-1]
        self.assertIn("已开放购票", notify["subject"])
        self.assertIn("14:40", notify["body"])
        self.assertIn("maoyan.com/cinema/20001", notify["body"])
        self.assertEqual(self.service.store.get(sub.id).status, "done")
        # 第二轮不再通知（一次性）
        stats = self.service.check_once()
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(len([m for m in self.mailer.sent
                              if "已开放购票" in m["subject"]]), 1)

    def test_merged_query_once_and_per_sub_filters(self):
        # 同影院同日两个订阅：一个要 IMAX 下午场，一个只要上午场
        self.maoyan.showtimes = [
            show(showtime_id="am",
                 start_time=datetime(2026, 12, 21, 9, 0, tzinfo=TZ)),
            show(showtime_id="pm"),
        ]
        sub_a = self._active_sub(email="a@example.com",
                                 version_keywords="IMAX",
                                 time_from="12:00", time_to="18:00")
        sub_b = self._active_sub(email="b@example.com",
                                 time_from="00:00", time_to="11:00")
        stats = self.service.check_once()
        self.assertEqual(self.maoyan.fetch_calls, 1)  # 合并只查一次
        self.assertEqual(stats["notified"], 2)
        bodies = {m["to"]: m["body"] for m in self.mailer.sent
                  if "已开放购票" in m["subject"]}
        self.assertIn("14:40", bodies["a@example.com"])
        self.assertNotIn("09:00", bodies["a@example.com"])
        self.assertIn("09:00", bodies["b@example.com"])
        self.assertNotIn("14:40", bodies["b@example.com"])
        self.assertEqual(self.service.store.get(sub_a.id).status, "done")
        self.assertEqual(self.service.store.get(sub_b.id).status, "done")

    def test_no_match_no_notify_stays_active(self):
        self.maoyan.showtimes = [show(movie_title="别的电影")]
        sub = self._active_sub()
        stats = self.service.check_once()
        self.assertEqual(stats["notified"], 0)
        self.assertEqual(self.service.store.get(sub.id).status, "active")

    def test_mail_failure_keeps_active_for_retry(self):
        sub = self._active_sub()
        self.service.mailer = FakeMailer(fail=True)
        stats = self.service.check_once()
        self.assertEqual(stats["mail_errors"], 1)
        self.assertEqual(self.service.store.get(sub.id).status, "active")

    def test_seat_zone_enrichment_info_only(self):
        seats = [Seat(row=r, number=n, available=True)
                 for r in "ABCDEFGHIJKL" for n in range(5, 33)]
        jy = FakeProvider("jycinema", [show(
            provider="jycinema", cinema_id="1001",
            seat_map_ref={"provider": "jycinema"})], seat_map=seats)
        service = make_service(
            self.tmp.name,
            providers={"maoyan": self.maoyan, "jycinema": jy},
            mailer=self.mailer)
        sub = service.create_subscription(form(
            preset_cinema="金逸示例店双线", cinema_id="", cinema_name="",
            seat_zone="中间区"))
        service.verify(token_from(self.mailer.sent[-1], "verify"))
        stats = service.check_once()
        self.assertEqual(stats["notified"], 1)
        self.assertIn("目标区域 中间区", self.mailer.sent[-1]["body"])
        self.assertGreaterEqual(jy.seat_map_calls, 1)

    def test_expiry_cleanup(self):
        # 未验证超时删除 + 活跃过目标日过期
        self.service.create_subscription(form(email="old@example.com"))
        sub = self._active_sub(email="late@example.com",
                               date="2026-12-16")
        later = make_service(self.tmp.name,
                             providers={"maoyan": self.maoyan},
                             mailer=self.mailer,
                             now=NOW + timedelta(days=5))
        later.store = self.service.store
        stats = later.check_once()
        self.assertEqual(stats["deleted_pending"], 1)
        self.assertEqual(stats["expired_active"], 1)
        self.assertEqual(self.service.store.get(sub.id).status, "expired")
        self.assertEqual(self.maoyan.fetch_calls, 0)


class MovieSearchAndValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, provider):
        return make_service(self.tmp.name,
                            providers={"maoyan": provider},
                            mailer=self.mailer)

    def test_search_movies_invite_and_keyword_checked(self):
        svc = self._service(FakeProvider("maoyan", []))
        movies = svc.search_movies("letmein", "复仇者", 20)
        self.assertEqual(movies[0]["name"], "复仇者联盟5")
        self.assertEqual(movies[0]["versions"], ["IMAX 2D", "CINITY 3D"])
        with self.assertRaises(WebError) as ctx:
            svc.search_movies("nope", "复仇者", 20)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(WebError):
            svc.search_movies("letmein", "复", 20)

    def test_create_accepts_real_movie(self):
        provider = FakeProvider("maoyan", [])
        sub = self._service(provider).create_subscription(
            form(city_id="20"))
        self.assertEqual(sub.movie_title, "复仇者联盟5")
        self.assertEqual(provider.movie_search_calls,
                         [("复仇者联盟5", 20)])

    def test_create_rejects_nonexistent_movie(self):
        svc = self._service(FakeProvider("maoyan", [], movies=[]))
        with self.assertRaises(WebError) as ctx:
            svc.create_subscription(form(movie_title="根本不存在的电影XYZ"))
        self.assertIn("没找到这部正在热映/即将上映的电影",
                      str(ctx.exception))
        self.assertEqual(self.mailer.sent, [])

    def test_create_rejects_old_movie_only(self):
        # 搜索只返回同系列旧片（已被 provider 过滤掉的情形等价于无同名）
        svc = self._service(FakeProvider("maoyan", [], movies=[{
            "id": "2", "name": "复仇者联盟3", "release_date": "2018-05-11",
            "versions": [], "status_label": "热映"}]))
        with self.assertRaises(WebError):
            svc.create_subscription(form())

    def test_create_fail_open_when_search_errors(self):
        svc = self._service(FakeProvider("maoyan", [],
                                         movies_error=True))
        sub = svc.create_subscription(form())
        self.assertEqual(sub.status, "pending")

    def test_create_fail_open_when_provider_lacks_search(self):
        class BareProvider:
            def fetch_showtimes(self, watch):
                return []
        svc = self._service(BareProvider())
        sub = svc.create_subscription(form())
        self.assertEqual(sub.status, "pending")

    def test_create_rejects_date_before_release(self):
        # 复仇者联盟5 12-16 上映、该影院最早排片也是 12-16，
        # 12-15 不可选
        svc = self._service(FakeProvider("maoyan", []))
        with self.assertRaises(WebError) as ctx:
            svc.create_subscription(form(date="2026-12-15"))
        self.assertIn("12月16日才上映", str(ctx.exception))
        self.assertIn("暂无更早点映", str(ctx.exception))
        self.assertEqual(self.mailer.sent, [])

    def test_create_allows_release_day(self):
        svc = self._service(FakeProvider("maoyan", []))
        sub = svc.create_subscription(form(date="2026-12-16"))
        self.assertEqual(sub.status, "pending")

    def test_create_allows_preview_before_release(self):
        # 该影院 12-14 已有点映排片 -> 12-14 放行，12-13 仍拒绝
        provider = FakeProvider("maoyan", [], options={
            "versions": ["IMAX2D"], "languages": ["原版"],
            "halls": ["8号IMAX激光厅"], "showtime_count": 9,
            "scope": "cinema", "earliest_date": "2026-12-14"})
        svc = self._service(provider)
        sub = svc.create_subscription(form(date="2026-12-14"))
        self.assertEqual(sub.status, "pending")
        with self.assertRaises(WebError) as ctx:
            svc.create_subscription(
                form(date="2026-12-13", email="b@example.com"))
        self.assertIn("最早点映为12月14日", str(ctx.exception))

    def test_create_date_check_fail_open_when_options_error(self):
        svc = self._service(FakeProvider("maoyan", [],
                                         options_error=True))
        sub = svc.create_subscription(form(date="2026-12-15"))
        self.assertEqual(sub.status, "pending")


class CinemaOptionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, provider):
        return make_service(self.tmp.name,
                            providers={"maoyan": provider},
                            mailer=self.mailer)

    def test_preset_cinema_resolves_maoyan_id(self):
        provider = FakeProvider("maoyan", [])
        result = self._service(provider).cinema_options(
            "letmein", "金逸示例店双线", "", "复仇者联盟5", "2026-12-20")
        self.assertTrue(result["has_showtimes"])
        self.assertEqual(result["scope"], "date")
        self.assertEqual(result["versions"], ["2D", "IMAX", "激光"])
        self.assertEqual(result["languages"], ["原版"])
        self.assertEqual(result["earliest_date"], "2026-12-16")
        # 预置双线里取 maoyan 源的 id，而不是官网 1001
        self.assertEqual(provider.options_calls,
                         [("20001", "复仇者联盟5", "2026-12-20")])

    def test_searched_cinema_id_used(self):
        provider = FakeProvider("maoyan", [])
        result = self._service(provider).cinema_options(
            "letmein", "", "20002", "复仇者联盟5", "2026-12-20")
        self.assertTrue(result["has_showtimes"])
        self.assertEqual(provider.options_calls[0][0], "20002")

    def test_unreleased_aggregates_scope_cinema(self):
        # 目标日未放票但其他日期有排片 -> scope=cinema，仍算有真实数据
        provider = FakeProvider("maoyan", [], options={
            "versions": ["IMAX2D", "激光"], "languages": ["原版"],
            "halls": ["8号IMAX激光厅"], "showtime_count": 9,
            "scope": "cinema"})
        result = self._service(provider).cinema_options(
            "letmein", "", "20001", "复仇者联盟5", "2026-12-21")
        self.assertEqual(result["scope"], "cinema")
        self.assertTrue(result["has_showtimes"])
        self.assertEqual(result["languages"], ["原版"])

    def test_date_optional(self):
        # 还没选日期也能查（电影+影院齐备即可），空日期透传 provider
        provider = FakeProvider("maoyan", [], options={
            "versions": ["IMAX2D"], "languages": ["原版"],
            "halls": ["8号IMAX激光厅"], "showtime_count": 9,
            "scope": "cinema"})
        result = self._service(provider).cinema_options(
            "letmein", "金逸示例店双线", "", "复仇者联盟5", "")
        self.assertEqual(result["scope"], "cinema")
        self.assertEqual(provider.options_calls,
                         [("20001", "复仇者联盟5", "")])

    def test_no_showtimes_scope_none(self):
        provider = FakeProvider("maoyan", [], options={
            "versions": [], "languages": [], "halls": [],
            "showtime_count": 0, "scope": "none"})
        result = self._service(provider).cinema_options(
            "letmein", "", "20001", "复仇者联盟5", "2026-12-21")
        self.assertFalse(result["has_showtimes"])
        self.assertEqual(result["scope"], "none")
        self.assertEqual(result["versions"], [])

    def test_invite_and_inputs_checked(self):
        svc = self._service(FakeProvider("maoyan", []))
        with self.assertRaises(WebError) as ctx:
            svc.cinema_options("nope", "", "20001",
                               "复仇者联盟5", "2026-12-20")
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(WebError):
            svc.cinema_options("letmein", "", "abc",
                               "复仇者联盟5", "2026-12-20")
        with self.assertRaises(WebError):
            svc.cinema_options("letmein", "不存在的预置", "",
                               "复仇者联盟5", "2026-12-20")
        with self.assertRaises(WebError):
            svc.cinema_options("letmein", "", "20001", "", "2026-12-20")
        with self.assertRaises(WebError):
            svc.cinema_options("letmein", "", "20001",
                               "复仇者联盟5", "20/12/2026")

    def test_provider_error_becomes_502(self):
        svc = self._service(FakeProvider("maoyan", [],
                                         options_error=True))
        with self.assertRaises(WebError) as ctx:
            svc.cinema_options("letmein", "", "20001",
                               "复仇者联盟5", "2026-12-20")
        self.assertEqual(ctx.exception.status, 502)


class FakeTaopiaopiaoProvider(FakeProvider):
    def __init__(self, results=None, error=False):
        super().__init__("taopiaopiao", [])
        self.results = results if results is not None else [
            {"id": "30001", "nm": "金逸示例店", "addr": "示例区"}]
        self.error = error
        self.search_calls = []

    def search_cinemas(self, keyword, city_code, latitude="",
                       longitude=""):
        self.search_calls.append((keyword, city_code, latitude, longitude))
        if self.error:
            raise RuntimeError("taopiaopiao down")
        return list(self.results)


class TaopiaopiaoAutoSourceTest(unittest.TestCase):
    """搜索选中的影院自动补淘票票线（猫眼+淘票票双线）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, tpp):
        return make_service(
            self.tmp.name,
            providers={"maoyan": FakeProvider("maoyan", []),
                       "taopiaopiao": tpp},
            mailer=self.mailer)

    def test_searched_cinema_gets_taopiaopiao_source(self):
        tpp = FakeTaopiaopiaoProvider()
        sub = self._service(tpp).create_subscription(form(city_id="20"))
        providers = [s["provider"] for s in sub.sources]
        self.assertEqual(providers, ["maoyan", "taopiaopiao"])
        self.assertEqual(sub.sources[1]["cinema_id"], "30001")
        # 广州猫眼 id=20 -> 国标码 440100
        self.assertEqual(tpp.search_calls[0][1], "440100")

    def test_name_mismatch_no_auto_source(self):
        tpp = FakeTaopiaopiaoProvider(results=[
            {"id": "30009", "nm": "完全不同的影城", "addr": ""}])
        sub = self._service(tpp).create_subscription(form(city_id="20"))
        self.assertEqual([s["provider"] for s in sub.sources], ["maoyan"])

    def test_search_error_does_not_block_subscription(self):
        tpp = FakeTaopiaopiaoProvider(error=True)
        sub = self._service(tpp).create_subscription(form(city_id="20"))
        self.assertEqual(sub.status, "pending")
        self.assertEqual([s["provider"] for s in sub.sources], ["maoyan"])

    def test_unknown_city_no_auto_source(self):
        tpp = FakeTaopiaopiaoProvider()
        sub = self._service(tpp).create_subscription(form(city_id="999"))
        self.assertEqual([s["provider"] for s in sub.sources], ["maoyan"])
        self.assertEqual(tpp.search_calls, [])


class QueryMySubscriptionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.service = make_service(self.tmp.name, mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _query_token(self, email="a@example.com", svc=None, ip=""):
        svc = svc or self.service
        before = len(self.mailer.sent)
        svc.request_query_link("letmein", email, ip=ip)
        mail = self.mailer.sent[before]
        self.assertEqual(mail["to"], email)
        self.assertIn("【Matinee】您的订阅查询链接", mail["subject"])
        self.assertIn("30 分钟", mail["body"])
        return token_from(mail, "my")

    def test_request_sends_link_and_lists_only_own_subs(self):
        self.service.create_subscription(form(
            version_keywords="IMAX", language_keywords="原版",
            seat_zone="中间区"))
        self.service.create_subscription(form(
            email="b@example.com", movie_title="复仇者联盟5"))
        token = self._query_token()
        email, subs = self.service.list_my_subscriptions(token)
        self.assertEqual(email, "a@example.com")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0].email, "a@example.com")
        self.assertEqual(subs[0].version_keywords, ["IMAX"])
        # 可多次打开
        self.assertEqual(
            len(self.service.list_my_subscriptions(token)[1]), 1)

    def test_list_desc_by_created_at(self):
        first = self.service.create_subscription(form())
        later = make_service(self.tmp.name, mailer=self.mailer,
                             now=NOW + timedelta(hours=1))
        later.store = self.service.store
        second = later.create_subscription(form(date="2026-12-22"))
        token = self._query_token(svc=later)
        _, subs = later.list_my_subscriptions(token)
        self.assertEqual([s.id for s in subs], [second.id, first.id])

    def test_no_subscriptions_still_sends_same_mail(self):
        # 无订阅邮箱：照样发同模板邮件，点开是空列表，不泄露
        token = self._query_token(email="nobody@example.com")
        email, subs = self.service.list_my_subscriptions(token)
        self.assertEqual(email, "nobody@example.com")
        self.assertEqual(subs, [])

    def test_wrong_invite_and_bad_email_rejected(self):
        with self.assertRaises(WebError) as ctx:
            self.service.request_query_link("nope", "a@example.com")
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(WebError):
            self.service.request_query_link("letmein", "not-an-email")
        self.assertEqual(self.mailer.sent, [])

    def test_token_expires_after_30_minutes(self):
        token = self._query_token()
        later = make_service(self.tmp.name, mailer=self.mailer,
                             now=NOW + timedelta(minutes=31))
        later.store = self.service.store
        with self.assertRaises(WebError) as ctx:
            later.list_my_subscriptions(token)
        self.assertEqual(ctx.exception.status, 410)
        with self.assertRaises(WebError):
            self.service.list_my_subscriptions("bogus-token")

    def test_new_link_invalidates_old(self):
        old = self._query_token()
        new = self._query_token()
        self.assertNotEqual(old, new)
        with self.assertRaises(WebError):
            self.service.list_my_subscriptions(old)
        self.assertEqual(
            self.service.list_my_subscriptions(new)[0],
            "a@example.com")

    def test_query_token_stored_hashed(self):
        token = self._query_token()
        import sqlite3
        rows = sqlite3.connect(self.service.config.database).execute(
            "SELECT token_hash FROM query_tokens").fetchall()
        self.assertNotIn(token, rows[0][0])
        self.assertEqual(len(rows[0][0]), 64)

    def test_cancel_own_subscription(self):
        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[0], "verify"))
        token = self._query_token()
        cancelled = self.service.cancel_my_subscription(token, sub.id)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(self.service.store.get(sub.id).status,
                         "cancelled")

    def test_cancel_others_subscription_rejected(self):
        other = self.service.create_subscription(
            form(email="b@example.com"))
        token = self._query_token()  # a@example.com 的链接
        with self.assertRaises(WebError) as ctx:
            self.service.cancel_my_subscription(token, other.id)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.service.store.get(other.id).status,
                         "pending")
        with self.assertRaises(WebError):
            self.service.cancel_my_subscription(token, "no-such-id")

    def test_query_rate_limited_per_email_and_ip(self):
        svc = make_service(self.tmp.name, mailer=self.mailer,
                           submit_per_email_per_hour=2,
                           submit_per_ip_per_hour=99)
        svc.store = self.service.store
        self._query_token(svc=svc)
        self._query_token(svc=svc)
        with self.assertRaises(WebError) as ctx:
            svc.request_query_link("letmein", "a@example.com")
        self.assertEqual(ctx.exception.status, 429)

        svc2 = make_service(self.tmp.name, mailer=self.mailer,
                            submit_per_email_per_hour=99,
                            submit_per_ip_per_hour=1)
        svc2.store = self.service.store
        self._query_token(email="x@example.com", svc=svc2,
                          ip="9.9.9.9")
        with self.assertRaises(WebError) as ctx:
            svc2.request_query_link("letmein", "y@example.com",
                                    ip="9.9.9.9")
        self.assertEqual(ctx.exception.status, 429)


class MailerDevModeTest(unittest.TestCase):
    def test_outbox_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            mailer = Mailer(SmtpConfig(), Path(tmp) / "outbox")
            self.assertTrue(mailer.dev_mode)
            path = mailer.send("a@example.com", "主题", "正文 https://x/verify?token=t")
            text = Path(path).read_text(encoding="utf-8")
            self.assertIn("To: a@example.com", text)
            self.assertIn("token=t", text)


class PageClearButtonsTest(unittest.TestCase):
    """订阅页可选字段清除按钮：有值才显示，清除后联动状态复位。"""

    @classmethod
    def setUpClass(cls):
        config = WebConfig(
            invite_codes=["letmein"],
            preset_cinemas=[{"name": "预置影院", "sources": []}])
        cls.page = render_page(config)

    def test_clear_button_per_clearable_field(self):
        for field in ("movie", "date", "time_from", "time_to",
                      "version", "language", "kw", "city_id"):
            self.assertIn(f'data-clear="{field}"', self.page)
        # 座位区域与已选影院用文字清除按钮；预置下拉自带「不用预置」空选项
        self.assertIn('id="zone_clear"', self.page)
        self.assertIn('id="cinema_clear"', self.page)
        self.assertIn("不用预置", self.page)
        # 初始无值，清除按钮默认隐藏，不占版面
        self.assertIn('data-clear="version"\n aria-label="清除版本关键词"'
                      " hidden", self.page)

    def test_button_colors_red_only_for_danger(self):
        # 主按钮蓝色、清除按钮中性灰；红色只留给取消等危险操作
        self.assertIn("background:#2563eb", self.page)
        self.assertNotIn("#e63946", self.page)
        self.assertIn(".clear-btn{", self.page)
        self.assertIn("color:#9aa7bf", self.page)
        self.assertIn("button.danger{background:#c62f3b}", self.page)
        self.assertIn("button.cancel{", self.page)

    def test_clear_js_resets_linked_state(self):
        page = self.page
        self.assertIn("function syncClearButtons()", page)
        self.assertIn("const clearMovie=", page)
        # 清电影：版本/语言值与下拉清空、提示与日期下限复位
        self.assertIn("$('version').value='';$('language').value='';", page)
        self.assertIn("pickedReleaseDate='';earliestCinemaDate='';", page)
        # 开场时间起止一起清；清日期后按无日期重新限定版本/语言
        self.assertIn("$('time_from').value='';$('time_to').value='';",
                      page)
        self.assertIn("$('date').value='';refreshOptions();", page)
        # 座位区域回到不限 + 自定义坐标清空隐藏
        self.assertIn("$('zone').value='';$('zone_custom').value='';",
                      page)
        # 已选影院可清除重选
        self.assertIn("$('cinema_clear').onclick", page)


def solve_captcha(question):
    m = re.match(r"(\d+) ([+\-×]) (\d+) = \?", question)
    a, op, b = int(m.group(1)), m.group(2), int(m.group(3))
    return str({"+": a + b, "-": a - b, "×": a * b}[op])


class ImmediateCheckTest(unittest.TestCase):
    """激活后立即检查：已开售马上通知，不等下一轮轮询。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer, immediate_check_on_verify=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _join(self):
        for t in self.service._immediate_threads:
            t.join(timeout=5)

    def test_verify_notifies_immediately_when_on_sale(self):
        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[0], "verify"))
        self._join()
        self.assertEqual(self.service.store.get(sub.id).status, "done")
        notify = [m for m in self.mailer.sent
                  if "已开放购票" in m["subject"]]
        self.assertEqual(len(notify), 1)
        # 之后轮询不会重复通知
        self.assertEqual(self.service.check_once()["notified"], 0)

    def test_verify_no_match_stays_active(self):
        self.maoyan.showtimes = [show(movie_title="别的电影")]
        sub = self.service.create_subscription(form())
        verified = self.service.verify(
            token_from(self.mailer.sent[0], "verify"))
        self._join()
        self.assertEqual(verified.status, "active")
        self.assertEqual(self.service.store.get(sub.id).status, "active")
        self.assertEqual(len(self.mailer.sent), 1)  # 只有验证邮件

    def test_immediate_check_failure_does_not_break_verify(self):
        class Boom(FakeProvider):
            def fetch_showtimes(self, watch):
                raise RuntimeError("source down")
        svc = make_service(self.tmp.name,
                           providers={"maoyan": Boom("maoyan", [])},
                           mailer=self.mailer,
                           immediate_check_on_verify=True)
        sub = svc.create_subscription(form())
        verified = svc.verify(token_from(self.mailer.sent[0], "verify"))
        for t in svc._immediate_threads:
            t.join(timeout=5)
        self.assertEqual(verified.status, "active")
        self.assertEqual(svc.store.get(sub.id).status, "active")


class FailingProvider(FakeProvider):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.failing = True

    def fetch_showtimes(self, watch):
        self.fetch_calls += 1
        if self.failing:
            raise RuntimeError("maoyan 403")
        return list(self.showtimes)


class FailureAlertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FailingProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer, admin_email="admin@example.com",
            failure_alert_threshold=3)

    def tearDown(self):
        self.tmp.cleanup()

    def _active(self):
        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[0], "verify"))
        return sub

    def _alerts(self):
        return [m for m in self.mailer.sent
                if m["to"] == "admin@example.com"]

    def test_alert_at_threshold_once_then_recovery(self):
        self._active()
        self.service.check_once()
        self.service.check_once()
        self.assertEqual(self._alerts(), [])  # 未达阈值
        self.service.check_once()             # 第 3 轮达阈值
        self.assertEqual(len(self._alerts()), 1)
        self.assertIn("连续失败 3 轮", self._alerts()[0]["body"])
        self.assertIn("maoyan 403", self._alerts()[0]["body"])
        self.service.check_once()             # 持续失败只告警一次
        self.service.check_once()
        self.assertEqual(len(self._alerts()), 1)
        health = self.service.store.list_source_health()[0]
        self.assertEqual(health["consecutive_failures"], 5)
        # 恢复：重置计数 + 恢复通知
        self.provider.failing = False
        self.service.check_once()
        self.assertEqual(len(self._alerts()), 2)
        self.assertIn("已恢复", self._alerts()[1]["subject"])
        health = self.service.store.list_source_health()[0]
        self.assertEqual(health["consecutive_failures"], 0)
        # 恢复后再失败可再告警
        self.provider.failing = True
        self.service.store.update(
            self.service.store.list()[0].id, status="active")
        for _ in range(3):
            self.service.check_once()
        self.assertEqual(len(self._alerts()), 3)

    def test_no_admin_email_only_logs(self):
        svc = make_service(self.tmp.name,
                           providers={"maoyan": self.provider},
                           mailer=self.mailer,
                           failure_alert_threshold=2)
        svc.store = self.service.store
        self._active()
        svc.check_once()
        svc.check_once()
        self.assertEqual(self._alerts(), [])
        health = svc.store.list_source_health()[0]
        self.assertEqual(health["consecutive_failures"], 2)


class DateRangeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _active(self, **kw):
        before = len(self.mailer.sent)
        sub = self.service.create_subscription(form(**kw))
        self.service.verify(token_from(self.mailer.sent[before], "verify"))
        return sub

    def test_range_create_and_label(self):
        sub = self._active(date="2026-12-19", date_to="2026-12-21")
        self.assertEqual((sub.date_from, sub.date_to),
                         ("2026-12-19", "2026-12-21"))
        self.assertEqual(sub.date_label, "2026-12-19 至 2026-12-21")
        stored = self.service.store.get(sub.id)
        self.assertEqual(stored.date_label, sub.date_label)
        single = self.service.create_subscription(
            form(email="b@example.com"))
        self.assertEqual(single.date_label, "2026-12-21")

    def test_range_validation(self):
        with self.assertRaises(WebError):  # 结束早于开始
            self.service.create_subscription(
                form(date="2026-12-21", date_to="2026-12-19"))
        with self.assertRaises(WebError) as ctx:  # 跨度超 14 天
            self.service.create_subscription(
                form(date="2026-12-16", date_to="2026-12-31"))
        self.assertIn("最多 14 天", str(ctx.exception))
        ok = self.service.create_subscription(
            form(date="2026-12-16", date_to="2026-12-29"))
        self.assertEqual(ok.status, "pending")  # 恰好 14 天放行

    def test_match_across_days_with_daily_time_window(self):
        self.maoyan.showtimes = [
            # 范围外
            show(showtime_id="out",
                 start_time=datetime(2026, 12, 22, 14, 40, tzinfo=TZ)),
            # 范围内但凌晨，不在每日 12:00-18:00 窗口
            show(showtime_id="night",
                 start_time=datetime(2026, 12, 20, 3, 0, tzinfo=TZ)),
            show(showtime_id="d1",
                 start_time=datetime(2026, 12, 19, 14, 40, tzinfo=TZ)),
            show(showtime_id="d3",
                 start_time=datetime(2026, 12, 21, 17, 30, tzinfo=TZ)),
        ]
        sub = self._active(date="2026-12-19", date_to="2026-12-21",
                           time_from="12:00", time_to="18:00")
        stats = self.service.check_once()
        self.assertEqual(stats["notified"], 1)
        body = self.mailer.sent[-1]["body"]
        self.assertIn("【2026-12-19】", body)  # 跨多日按日期分组
        self.assertIn("【2026-12-21】", body)
        self.assertIn("14:40", body)
        self.assertIn("17:30", body)
        self.assertNotIn("03:00", body)
        self.assertNotIn("2026-12-22", body)
        self.assertIn("2026-12-19 至 2026-12-21",
                      self.mailer.sent[-1]["subject"])
        self.assertEqual(self.service.store.get(sub.id).status, "done")

    def test_expiry_uses_range_end(self):
        sub = self._active(date="2026-12-16", date_to="2026-12-21")
        later = make_service(self.tmp.name,
                             providers={"maoyan": self.maoyan},
                             mailer=self.mailer,
                             now=NOW + timedelta(days=6))  # 12-18
        later.store = self.service.store
        later.check_once()
        # 开始日已过但结束日未到，仍监测中
        self.assertEqual(self.service.store.get(sub.id).status, "active")

    def test_old_db_migration_backfills(self):
        import sqlite3
        db = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(db)
        conn.executescript("""
        CREATE TABLE subscriptions (
            id TEXT PRIMARY KEY, email TEXT NOT NULL,
            status TEXT NOT NULL, cinema_name TEXT NOT NULL,
            sources_json TEXT NOT NULL, movie_title TEXT NOT NULL,
            date TEXT NOT NULL, time_from TEXT NOT NULL DEFAULT '',
            time_to TEXT NOT NULL DEFAULT '',
            version_keywords_json TEXT NOT NULL DEFAULT '[]',
            language_keywords_json TEXT NOT NULL DEFAULT '[]',
            seat_zone TEXT NOT NULL DEFAULT '',
            verify_token_hash TEXT NOT NULL DEFAULT '',
            cancel_token_hash TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            verified_at TEXT NOT NULL DEFAULT '',
            notified_at TEXT NOT NULL DEFAULT '',
            notified_summary TEXT NOT NULL DEFAULT '');""")
        conn.execute(
            "INSERT INTO subscriptions (id,email,status,cinema_name,"
            "sources_json,movie_title,date,created_at) VALUES "
            "('old1','a@example.com','active','金逸示例店','[]',"
            "'复仇者联盟5','2026-12-21','2026-12-12T14:09:44')")
        conn.commit()
        conn.close()
        store = SubscriptionStore(db)
        sub = store.get("old1")
        self.assertEqual((sub.date_from, sub.date_to),
                         ("2026-12-21", "2026-12-21"))
        self.assertEqual(sub.status, "active")  # 老数据不丢
        tables = {r[0] for r in sqlite3.connect(db).execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"notifications", "captchas", "source_health"}
                        <= tables)


class UpdateSubscriptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _query_token(self, email="a@example.com"):
        before = len(self.mailer.sent)
        self.service.request_query_link("letmein", email)
        return token_from(self.mailer.sent[before], "my")

    def test_update_active_keeps_status_no_verify_mail(self):
        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[0], "verify"))
        token = self._query_token()
        mails_before = len(self.mailer.sent)
        updated = self.service.update_my_subscription(token, sub.id, {
            "movie_title": "复仇者联盟5", "date_from": "2026-12-20",
            "date_to": "2026-12-21", "time_from": "12:00",
            "version_keywords": "IMAX", "seat_zone": "中间区"})
        self.assertEqual(updated.status, "active")
        self.assertEqual(updated.date_label, "2026-12-20 至 2026-12-21")
        self.assertEqual(updated.cinema_name, "金逸示例店")  # 沿用原影院
        self.assertEqual(len(self.mailer.sent), mails_before)  # 不重发验证
        stored = self.service.store.get(sub.id)
        self.assertEqual(stored.version_keywords, ["IMAX"])
        self.assertEqual(stored.seat_zone, "中间区")

    def test_update_pending_stays_pending_and_can_change_cinema(self):
        sub = self.service.create_subscription(form())
        token = self._query_token()
        updated = self.service.update_my_subscription(token, sub.id, {
            "preset_cinema": "金逸示例店双线",
            "movie_title": "复仇者联盟5", "date_from": "2026-12-21"})
        self.assertEqual(updated.status, "pending")
        self.assertEqual([s["provider"] for s in updated.sources],
                         ["jycinema", "maoyan"])

    def test_update_others_or_done_rejected(self):
        other = self.service.create_subscription(
            form(email="b@example.com"))
        token = self._query_token()
        with self.assertRaises(WebError) as ctx:
            self.service.update_my_subscription(token, other.id, {
                "movie_title": "复仇者联盟5", "date_from": "2026-12-21"})
        self.assertEqual(ctx.exception.status, 404)

        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        self.service.check_once()  # 已通知 -> done
        self.assertEqual(self.service.store.get(sub.id).status, "done")
        with self.assertRaises(WebError) as ctx:
            self.service.update_my_subscription(token, sub.id, {
                "movie_title": "复仇者联盟5", "date_from": "2026-12-22"})
        self.assertEqual(ctx.exception.status, 410)

    def test_update_validation_same_as_create(self):
        sub = self.service.create_subscription(form())
        token = self._query_token()
        with self.assertRaises(WebError):  # 日期范围超限
            self.service.update_my_subscription(token, sub.id, {
                "movie_title": "复仇者联盟5",
                "date_from": "2026-12-16", "date_to": "2026-12-31"})
        # 校验失败不落库
        self.assertEqual(self.service.store.get(sub.id).date_from,
                         "2026-12-21")


class CaptchaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.service = make_service(self.tmp.name, mailer=self.mailer,
                                    captcha_enabled=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _captcha_form(self, **kw):
        cap = self.service.new_captcha(ip="1.2.3.4")
        return form(captcha_id=cap["id"],
                    captcha_answer=solve_captcha(cap["question"]), **kw)

    def test_correct_answer_passes(self):
        sub = self.service.create_subscription(
            self._captcha_form(), ip="1.2.3.4")
        self.assertEqual(sub.status, "pending")

    def test_wrong_answer_rejected_without_side_effects(self):
        cap = self.service.new_captcha(ip="1.2.3.4")
        with self.assertRaises(WebError) as ctx:
            self.service.create_subscription(
                form(captcha_id=cap["id"], captcha_answer="99999"),
                ip="1.2.3.4")
        self.assertIn("验证码不正确", str(ctx.exception))
        self.assertEqual(self.mailer.sent, [])
        # 不消耗提交限流额度（没有落订阅）
        self.assertEqual(self.service.store.count_recent(
            ip="1.2.3.4", since=NOW - timedelta(hours=1)), 0)
        # 答错也消费掉该题，不能拿同一题再猜
        with self.assertRaises(WebError):
            self.service.create_subscription(form(
                captcha_id=cap["id"],
                captcha_answer=solve_captcha(cap["question"])))

    def test_reuse_and_missing_rejected(self):
        good = self._captcha_form()
        self.service.create_subscription(good)
        with self.assertRaises(WebError):  # 一次性，重复使用拒绝
            self.service.create_subscription(
                dict(good, email="b@example.com"))
        with self.assertRaises(WebError):  # 没带验证码拒绝
            self.service.create_subscription(
                form(email="c@example.com"))

    def test_expired_rejected(self):
        cap = self.service.new_captcha()
        later = make_service(self.tmp.name, mailer=self.mailer,
                             captcha_enabled=True,
                             now=NOW + timedelta(minutes=11))
        later.store = self.service.store
        with self.assertRaises(WebError):
            later.create_subscription(form(
                captcha_id=cap["id"],
                captcha_answer=solve_captcha(cap["question"])))

    def test_query_link_requires_captcha(self):
        with self.assertRaises(WebError):
            self.service.request_query_link("letmein", "a@example.com")
        cap = self.service.new_captcha()
        self.service.request_query_link(
            "letmein", "a@example.com", captcha_id=cap["id"],
            captcha_answer=solve_captcha(cap["question"]))
        self.assertEqual(len(self.mailer.sent), 1)

    def test_answer_stored_hashed(self):
        cap = self.service.new_captcha()
        import sqlite3
        row = sqlite3.connect(self.service.config.database).execute(
            "SELECT answer_hash FROM captchas").fetchone()
        self.assertEqual(len(row[0]), 64)
        self.assertNotEqual(row[0], solve_captcha(cap["question"]))


class AdminStatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer, admin_token="s3cret-token")

    def tearDown(self):
        self.tmp.cleanup()

    def test_unconfigured_or_wrong_token_404(self):
        svc = make_service(self.tmp.name, mailer=self.mailer)
        svc.store = self.service.store
        with self.assertRaises(WebError) as ctx:
            svc.admin_stats("anything")
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(WebError) as ctx:
            self.service.admin_stats("wrong")
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(WebError):
            self.service.admin_stats("")

    def test_stats_counts_notifications_health(self):
        sub = self.service.create_subscription(form())
        self.service.create_subscription(form(email="b@example.com"))
        self.service.verify(token_from(self.mailer.sent[0], "verify"))
        self.service.check_once()  # 通知完成，写通知日志+健康状态
        stats = self.service.admin_stats("s3cret-token")
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["counts"]["done"], 1)
        self.assertEqual(stats["counts"]["pending"], 1)
        self.assertEqual(len(stats["recent_subscriptions"]), 2)
        notifs = stats["recent_notifications"]
        self.assertEqual(notifs[0]["kind"], "notify")
        self.assertEqual(notifs[0]["status"], "ok")
        self.assertEqual(notifs[0]["subscription_id"], sub.id)
        health = stats["source_health"]
        self.assertEqual(health[0]["provider"], "maoyan")
        self.assertEqual(health[0]["consecutive_failures"], 0)
        self.assertTrue(health[0]["last_success_at"])

    def test_admin_page_masks_email_and_noindex(self):
        from cinema_watcher.web.server import render_admin_page
        self.service.create_subscription(form(email="alice@example.com"))
        page = render_admin_page(self.service.admin_stats("s3cret-token"))
        self.assertIn("ali***e@example.com", page)
        self.assertNotIn("alice@example.com", page)
        self.assertIn('content="noindex, nofollow"', page)


class PageV08Test(unittest.TestCase):
    def test_og_favicon_date_range_onsale_captcha(self):
        config = WebConfig(invite_codes=["letmein"],
                           preset_cinemas=[{"name": "预置影院",
                                            "sources": []}])
        page = render_page(config)
        self.assertIn('property="og:title"', page)
        self.assertIn('property="og:description"', page)
        self.assertIn('property="og:type" content="website"', page)
        self.assertIn('name="twitter:card"', page)
        self.assertIn('rel="icon"', page)
        self.assertIn("data:image/svg+xml;base64,", page)
        self.assertIn('id="date_to"', page)
        self.assertIn('data-clear="date_to"', page)
        self.assertIn("该日已有场次在售，订阅激活后将立即通知您", page)
        self.assertIn('id="captcha_answer"', page)
        self.assertIn('id="query_captcha_answer"', page)

    def test_captcha_blocks_absent_when_disabled(self):
        config = WebConfig(invite_codes=["letmein"],
                           captcha_enabled=False)
        page = render_page(config)
        self.assertNotIn('id="captcha_answer"', page)
        self.assertIn("CAPTCHA_ENABLED=false", page)


class HttpRoutesTest(unittest.TestCase):
    def test_captcha_favicon_admin_routes(self):
        import http.client
        import json as json_mod
        import threading
        from cinema_watcher.web.server import make_server
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(tmp, mailer=FakeMailer(),
                                   captcha_enabled=True,
                                   admin_token="tok123")
            service.config.port = 0
            server = make_server(service.config, service)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever,
                                      daemon=True)
            thread.start()
            try:
                def get(path):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=5)
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    body = resp.read().decode("utf-8")
                    conn.close()
                    return resp.status, body
                status, body = get("/api/captcha")
                self.assertEqual(status, 200)
                cap = json_mod.loads(body)
                self.assertTrue(cap["enabled"])
                self.assertIn("= ?", cap["question"])
                status, body = get("/favicon.ico")
                self.assertEqual(status, 200)
                self.assertIn("<svg", body)
                status, _ = get("/admin")
                self.assertEqual(status, 404)
                status, _ = get("/admin?token=wrong")
                self.assertEqual(status, 404)
                status, body = get("/admin?token=tok123")
                self.assertEqual(status, 200)
                self.assertIn("管理统计", body)
            finally:
                server.shutdown()
                server.server_close()


class InviteCodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.maoyan = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=self.mailer, admin_token="s3cret-token")

    def tearDown(self):
        self.tmp.cleanup()

    def test_db_code_valid_and_counts_on_submit(self):
        inv = self.service.create_invite_code(
            label="小明", max_uses=2, days=30)
        self.assertRegex(inv.code, r"^matinee-[a-z0-9]{8}$")
        sub = self.service.create_subscription(
            form(invite_code=inv.code), ip="1.2.3.4")
        self.assertEqual(sub.status, "pending")
        after = self.service.store.get_invite(inv.code)
        self.assertEqual(after.used_count, 1)
        self.assertTrue(after.last_used_at)
        # 查询链接申请不计数
        self.service.request_query_link(inv.code, "a@example.com")
        self.assertEqual(
            self.service.store.get_invite(inv.code).used_count, 1)
        # 搜索类接口可用且不计数
        self.service.search_cinemas(inv.code, 20, "金逸")
        self.assertEqual(
            self.service.store.get_invite(inv.code).used_count, 1)

    def test_max_uses_exhausted_rejected(self):
        inv = self.service.create_invite_code(label="小红", max_uses=1)
        self.service.create_subscription(
            form(invite_code=inv.code, email="a@example.com"))
        with self.assertRaises(WebError) as ctx:
            self.service.create_subscription(
                form(invite_code=inv.code, email="b@example.com"))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), "邀请码不正确")
        self.assertEqual(
            self.service.store.get_invite(inv.code).used_count, 1)

    def test_revoked_and_expired_rejected_restore_works(self):
        inv = self.service.create_invite_code(label="小刚")
        self.service.set_invite_revoked(inv.code, True)
        with self.assertRaises(WebError):
            self.service.create_subscription(form(invite_code=inv.code))
        self.service.set_invite_revoked(inv.code, False)
        self.service.create_subscription(form(invite_code=inv.code))
        # 过期码：直接造一个已过期的
        expired = self.service.create_invite_code(
            label="过期", code="matinee-expired1")
        self.service.store._conn.execute(
            "UPDATE invite_codes SET expires_at=? WHERE code=?",
            ((NOW - timedelta(days=1)).isoformat(), expired.code))
        self.service.store._conn.commit()
        with self.assertRaises(WebError) as ctx:
            self.service.create_subscription(
                form(invite_code=expired.code, email="c@example.com"))
        self.assertEqual(str(ctx.exception), "邀请码不正确")
        self.assertEqual(expired.status_label(NOW), "有效")  # 造数前
        self.assertEqual(
            self.service.store.get_invite(expired.code)
            .status_label(NOW), "已过期")

    def test_config_master_code_compat_and_not_revocable(self):
        # config 主码照常可用且不入 DB 计数
        self.service.create_subscription(form(invite_code="letmein"))
        self.assertEqual(self.service.store.list_invites(), [])
        with self.assertRaises(WebError):
            self.service.set_invite_revoked("letmein", True)
        with self.assertRaises(WebError):
            self.service.create_invite_code(code="letmein")
        with self.assertRaises(WebError) as ctx:
            self.service.set_invite_revoked("matinee-nope0000", True)
        self.assertEqual(ctx.exception.status, 404)

    def test_mail_failure_releases_usage(self):
        inv = self.service.create_invite_code(label="小李", max_uses=1)
        failing = make_service(
            self.tmp.name, providers={"maoyan": self.maoyan},
            mailer=FakeMailer(fail=True))
        failing.store = self.service.store
        with self.assertRaises(WebError):
            failing.create_subscription(form(invite_code=inv.code))
        self.assertEqual(
            self.service.store.get_invite(inv.code).used_count, 0)
        # 回退后还能再用这一次
        self.service.create_subscription(form(invite_code=inv.code))
        self.assertEqual(
            self.service.store.get_invite(inv.code).used_count, 1)

    def test_admin_create_revoke_flow_and_page(self):
        from cinema_watcher.web.server import render_admin_page
        with self.assertRaises(WebError) as ctx:
            self.service.admin_create_invite("wrong", label="x")
        self.assertEqual(ctx.exception.status, 404)
        inv = self.service.admin_create_invite(
            "s3cret-token", label="阿强", max_uses=3, days=7)
        stats = self.service.admin_stats("s3cret-token")
        self.assertEqual([i.code for i in stats["invite_codes"]],
                         [inv.code])
        self.assertEqual(stats["config_invite_codes"], ["letmein"])
        page = render_admin_page(stats, "s3cret-token")
        self.assertIn("邀请码管理", page)
        self.assertIn(inv.code, page)
        self.assertIn("阿强", page)
        self.assertIn("0 / 3", page)
        self.assertIn("主码", page)
        self.assertIn('action="/admin/invites"', page)
        self.assertIn('action="/admin/invites/revoke"', page)
        self.service.admin_set_invite_revoked(
            "s3cret-token", inv.code, True)
        with self.assertRaises(WebError):
            self.service.create_subscription(form(invite_code=inv.code))
        page = render_admin_page(
            self.service.admin_stats("s3cret-token"), "s3cret-token")
        self.assertIn("已吊销", page)
        self.assertIn('action="/admin/invites/restore"', page)

    def test_admin_http_create_and_revoke(self):
        import http.client
        import threading
        import urllib.parse
        from cinema_watcher.web.server import make_server
        self.service.config.port = 0
        server = make_server(self.service.config, self.service)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        try:
            def post(path, data):
                body = urllib.parse.urlencode(data)
                conn = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=5)
                conn.request("POST", path, body, {
                    "Content-Type":
                        "application/x-www-form-urlencoded"})
                resp = conn.getresponse()
                resp.read()
                headers = dict(resp.getheaders())
                conn.close()
                return resp.status, headers
            status, _ = post("/admin/invites",
                             {"token": "wrong", "label": "x"})
            self.assertEqual(status, 404)
            status, headers = post(
                "/admin/invites",
                {"token": "s3cret-token", "label": "用户A",
                 "max_uses": "2", "days": ""})
            self.assertEqual(status, 303)
            self.assertIn("msg=invite_created", headers["Location"])
            invites = self.service.store.list_invites()
            self.assertEqual(len(invites), 1)
            self.assertEqual(invites[0].max_uses, 2)
            self.assertEqual(invites[0].expires_at, "")
            status, _ = post(
                "/admin/invites/revoke",
                {"token": "s3cret-token", "code": invites[0].code})
            self.assertEqual(status, 303)
            self.assertTrue(self.service.store.get_invite(
                invites[0].code).revoked)
            status, _ = post(
                "/admin/invites",
                {"token": "s3cret-token", "label": "x",
                 "max_uses": "abc"})
            self.assertEqual(status, 400)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_invite_commands(self):
        import contextlib
        import io
        import json as json_mod
        from cinema_watcher.cli import main as cli_main
        cfg_path = Path(self.tmp.name) / "web.json"
        cfg_path.write_text(json_mod.dumps({
            "invite_codes": ["letmein"],
            "database": str(Path(self.tmp.name) / "cli.db"),
            "outbox_dir": str(Path(self.tmp.name) / "outbox"),
        }), encoding="utf-8")

        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                rc = cli_main(list(argv) + ["--config", str(cfg_path)])
            return rc, out.getvalue(), err.getvalue()

        rc, out, _ = run("web-invite-create", "--label", "用户B",
                         "--max-uses", "5", "--days", "30")
        self.assertEqual(rc, 0)
        m = re.search(r"(matinee-[a-z0-9]{8})", out)
        self.assertTrue(m, out)
        code = m.group(1)
        rc, out, _ = run("web-invites")
        self.assertEqual(rc, 0)
        self.assertIn(code, out)
        self.assertIn("用户B", out)
        self.assertIn("用量 0/5", out)
        self.assertIn("配置文件主码，不限量", out)
        rc, out, _ = run("web-invite-revoke", code)
        self.assertEqual(rc, 0)
        self.assertIn("已吊销", out)
        rc, out, _ = run("web-invites")
        self.assertIn("已吊销", out)
        rc, _, err = run("web-invite-revoke", "letmein")
        self.assertEqual(rc, 2)
        self.assertIn("主码不可吊销", err)
        rc, out, _ = run("web-invite-restore", code)
        self.assertEqual(rc, 0)
        self.assertIn("已恢复", out)


class MaoyanCitiesTest(unittest.TestCase):
    def test_builtin_cities(self):
        from cinema_watcher.web.config import MAOYAN_CITIES
        self.assertEqual(MAOYAN_CITIES["广州"], 20)
        self.assertEqual(MAOYAN_CITIES["东莞"], 91)
        self.assertEqual(len(MAOYAN_CITIES), 17)


if __name__ == "__main__":
    unittest.main()


class AdaptivePollingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _add_active(self, date_str):
        from cinema_watcher.web.store import Subscription
        sub = Subscription(
            email="a@example.com", cinema_name="金逸示例店",
            sources=[{"provider": "maoyan", "cinema_id": "20001",
                      "cinema_name": "金逸示例店"}],
            movie_title="复仇者联盟5", date=date_str, status="active")
        self.service.store.create(sub, "tok", "hash2", NOW)
        self.service.store.update(sub.id, status="active")
        return sub

    def test_no_active_uses_base(self):
        self.assertEqual(self.service.next_poll_interval_seconds(), 300)

    def test_tiers_by_nearest_date(self):
        # NOW=2026-12-12；最近目标日期决定分档
        self._add_active("2026-12-25")   # 13 天后
        self.assertEqual(self.service.next_poll_interval_seconds(), 1800)
        self._add_active("2026-12-18")   # 6 天后
        self.assertEqual(self.service.next_poll_interval_seconds(), 900)
        self._add_active("2026-12-14")   # 2 天后
        self.assertEqual(self.service.next_poll_interval_seconds(), 300)
        self._add_active("2026-12-13")   # 1 天后
        self.assertEqual(self.service.next_poll_interval_seconds(), 120)

    def test_disabled_uses_base(self):
        self.service.config.adaptive_polling = False
        self._add_active("2026-12-25")
        self.assertEqual(self.service.next_poll_interval_seconds(), 300)


class AdaptivePollingHorizonTest(AdaptivePollingTest):
    def test_horizon_gap_overrides_far_target(self):
        # 目标 12-21 距今 9 天（本应 1800），但已放边界到 12-20，
        # 只差 1 天 -> 120 秒
        sub = self._add_active("2026-12-21")
        self.assertEqual(self.service.next_poll_interval_seconds(), 1800)
        from datetime import date as _date
        key = self.service._source_key(sub.sources[0])
        self.service._horizons[(key, sub.movie_title)] = _date(2026, 12, 20)
        self.assertEqual(self.service.next_poll_interval_seconds(), 120)
        self.service._horizons[(key, sub.movie_title)] = _date(2026, 12, 18)
        self.assertEqual(self.service.next_poll_interval_seconds(), 300)


class ReleaseDaySubscriptionTest(unittest.TestCase):
    """上映首日订阅：待定档等待、定档落首日、改期同步。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [], movies=[{
            "id": "42", "name": "示例大片3", "release_date": "",
            "versions": [], "status_label": "待定档"}])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_and_verify(self, **kw):
        base = form(movie_title="示例大片3", movie_id="42",
                    mode="release_day", date="", date_to="")
        base.update(kw)
        sub = self.service.create_subscription(base)
        token = token_from(self.mailer.sent[-1], "verify")
        self.service.verify(token)
        return self.service.store.get(sub.id)

    def test_undated_waits_then_converts_and_notifies(self):
        sub = self._create_and_verify()
        self.assertEqual(sub.mode, "release_day")
        self.assertEqual(sub.movie_id, "42")
        self.assertTrue(sub.waiting_release)
        self.assertIn("待定档", sub.describe())
        # 等待中：不查场次、不被过期清理
        stats = self.service.check_once()
        self.assertEqual(stats["release_waiting"], 1)
        self.assertEqual(self.provider.fetch_calls, 0)
        self.assertEqual(self.service.store.get(sub.id).status, "active")
        self.assertEqual(self.service.next_poll_interval_seconds(), 1800)
        # 定档公布（窗口内）且首日已开票：即时检查落首日并通知
        self.provider.movies = [{
            "id": "42", "name": "示例大片3",
            "release_date": "2026-12-31", "versions": ["IMAX 2D"],
            "status_label": "预售"}]
        self.provider.showtimes = [show(
            movie_title="示例大片3",
            start_time=datetime(2026, 12, 31, 19, 30, tzinfo=TZ))]
        self.assertTrue(self.service.check_subscription_now(sub.id))
        done = self.service.store.get(sub.id)
        self.assertEqual(done.status, "done")
        self.assertEqual(done.date_from, "2026-12-31")
        self.assertEqual(done.release_date, "2026-12-31")
        self.assertIn("上映首日", self.mailer.sent[-1]["subject"])

    def test_far_future_release_waits_with_expected_date(self):
        self.provider.movies = [{
            "id": "42", "name": "示例大片3",
            "release_date": "2027-12-17", "versions": [],
            "status_label": "待映"}]
        sub = self._create_and_verify()
        self.assertTrue(sub.waiting_release)
        self.assertIn("预计 2027-12-17", sub.describe())
        stats = self.service.check_once()
        self.assertEqual(stats["release_waiting"], 1)
        self.assertEqual(self.provider.fetch_calls, 0)

    def test_release_within_window_lands_on_first_day(self):
        self.provider.movies = [{
            "id": "42", "name": "示例大片3",
            "release_date": "2026-12-31", "versions": ["IMAX 2D"],
            "status_label": "预售"}]
        sub = self._create_and_verify()
        self.assertFalse(sub.waiting_release)
        self.assertEqual(sub.date_from, "2026-12-31")
        self.assertEqual(sub.date_to, "2026-12-31")
        self.assertIn("上映首日 2026-12-31", sub.describe())

    def test_already_released_rejected(self):
        self.provider.movies = [{
            "id": "42", "name": "示例大片3",
            "release_date": "2026-12-01", "versions": ["2D"],
            "status_label": "热映"}]
        with self.assertRaises(WebError) as ctx:
            self.service.create_subscription(form(
                movie_title="示例大片3", movie_id="42",
                mode="release_day", date="", date_to=""))
        self.assertIn("上映首日已过", str(ctx.exception))

    def test_search_down_degrades_to_title_waiting(self):
        # 猫眼搜索故障时降级：按片名等待定档，不拒绝创建
        self.provider.movies_error = True
        self.service._douban_coming = lambda: []
        sub = self.service.create_subscription(form(
            movie_title="示例大片3", mode="release_day",
            date="", date_to=""))
        stored = self.service.store.get(sub.id)
        self.assertTrue(stored.waiting_release)
        self.assertEqual(stored.movie_id, "")

    def test_release_date_change_syncs_target(self):
        self.provider.movies = [{
            "id": "42", "name": "示例大片3",
            "release_date": "2026-12-31", "versions": ["IMAX 2D"],
            "status_label": "预售"}]
        sub = self._create_and_verify()
        self.assertEqual(sub.date_from, "2026-12-31")
        # 延后一周：目标日期同步修正
        self.provider.movies[0]["release_date"] = "2027-01-07"
        self.service._refresh_release_dates([sub], force=True)
        updated = self.service.store.get(sub.id)
        self.assertEqual(updated.date_from, "2027-01-07")
        self.assertEqual(updated.release_date, "2027-01-07")
        # 撤档：回到等待
        self.provider.movies[0]["release_date"] = ""
        self.service._refresh_release_dates([updated], force=True)
        updated = self.service.store.get(sub.id)
        self.assertTrue(updated.waiting_release)
        self.assertEqual(updated.release_date, "")

    def test_page_offers_both_modes(self):
        page = render_page(self.service.config)
        self.assertIn("指定日期", page)
        self.assertIn("上映首日", page)


class VerifiedPairTest(unittest.TestCase):
    """已验证配对免验证：同邀请码+邮箱 180 天内再订直接生效。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _create(self, **kw):
        return self.service.create_subscription(form(**kw))

    def _verify_last(self):
        token = token_from(self.mailer.sent[-1], "verify")
        return self.service.verify(token)

    def test_second_subscription_skips_verification(self):
        first = self._create()
        self.assertEqual(first.status, "pending")
        self._verify_last()
        second = self._create(date="2026-12-22")
        self.assertEqual(second.status, "active")
        self.assertTrue(second.verified_at)
        self.assertIn("订阅已生效", self.mailer.sent[-1]["subject"])
        self.assertNotIn("/verify?token=", self.mailer.sent[-1]["body"])
        self.assertIn("/cancel?token=", self.mailer.sent[-1]["body"])

    def test_other_email_still_needs_verification(self):
        self._create()
        self._verify_last()
        other = self._create(email="b@example.com")
        self.assertEqual(other.status, "pending")

    def test_other_invite_still_needs_verification(self):
        self.service.config.invite_codes.append("othercode")
        self._create()
        self._verify_last()
        other = self._create(invite_code="othercode",
                             date="2026-12-22")
        self.assertEqual(other.status, "pending")

    def test_expired_pair_needs_verification_again(self):
        self._create()
        self._verify_last()
        # 把配对的最近使用时间改到 181 天前
        store = self.service.store
        with store._lock:
            store._conn.execute(
                "UPDATE verified_pairs SET last_used_at=?",
                ((NOW - timedelta(days=181)).isoformat(),))
            store._conn.commit()
        again = self._create(date="2026-12-22")
        self.assertEqual(again.status, "pending")

    def test_disabled_by_config(self):
        self.service.config.verified_pair_ttl_days = 0
        self._create()
        self._verify_last()
        second = self._create(date="2026-12-22")
        self.assertEqual(second.status, "pending")


class IncludePreviewTest(unittest.TestCase):
    """上映首日含提前点映：目标范围提前至上映日前 13 天。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        # 上映日 2026-12-31，点映场 12-27
        self.provider = FakeProvider("maoyan", [
            show(movie_title="示例大片3",
                 start_time=datetime(2026, 12, 27, 19, 30,
                                     tzinfo=TZ))], movies=[{
                "id": "42", "name": "示例大片3",
                "release_date": "2026-12-31", "versions": [],
                "status_label": "预售"}])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_and_verify(self, **kw):
        base = form(movie_title="示例大片3", movie_id="42",
                    mode="release_day", date="", date_to="")
        base.update(kw)
        sub = self.service.create_subscription(base)
        token = token_from(self.mailer.sent[-1], "verify")
        self.service.verify(token)
        return self.service.store.get(sub.id)

    def test_preview_session_notifies_when_included(self):
        sub = self._create_and_verify(include_preview="1")
        self.assertTrue(sub.include_preview)
        self.assertEqual(sub.date_from, "2026-12-18")
        self.assertEqual(sub.date_to, "2026-12-31")
        self.assertIn("含提前点映", sub.date_label)
        self.service.check_once()
        done = self.service.store.get(sub.id)
        self.assertEqual(done.status, "done")
        self.assertIn("一键再订", self.mailer.sent[-1]["body"])
        self.assertIn("include_preview=1",
                      self.mailer.sent[-1]["body"])

    def test_preview_session_ignored_by_default(self):
        sub = self._create_and_verify()
        self.assertFalse(sub.include_preview)
        self.assertEqual(sub.date_from, "2026-12-31")
        self.service.check_once()
        self.assertEqual(self.service.store.get(sub.id).status,
                         "active")


class IncrementalNotifyTest(unittest.TestCase):
    """增量通知：分批放票只通知新增场次，订阅保持 active。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [show()])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_and_verify(self, **kw):
        sub = self.service.create_subscription(form(**kw))
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        return self.service.store.get(sub.id)

    def _notify_mails(self):
        return [m for m in self.mailer.sent
                if "开放购票" in m["subject"]]

    def test_incremental_notifies_only_new_showtimes(self):
        sub = self._create_and_verify(notify_mode="incremental")
        self.assertEqual(sub.notify_mode, "incremental")
        self.assertIn("增量通知", sub.describe())
        # 首批上午场开票：通知，订阅不结束
        self.service.check_once()
        after = self.service.store.get(sub.id)
        self.assertEqual(after.status, "active")
        self.assertEqual(len(after.notified_keys), 1)
        self.assertEqual(len(self._notify_mails()), 1)
        self.assertIn("新增场次", self._notify_mails()[0]["subject"])
        # 同一批场次再查：不重复通知
        self.service.check_once()
        self.assertEqual(len(self._notify_mails()), 1)
        # 分批放出晚场：只通知新增晚场
        self.provider.showtimes = [
            show(),
            show(showtime_id="s2",
                 start_time=datetime(2026, 12, 21, 19, 30, tzinfo=TZ))]
        self.service.check_once()
        self.assertEqual(len(self._notify_mails()), 2)
        body = self._notify_mails()[1]["body"]
        self.assertIn("19:30", body)
        self.assertNotIn("14:40", body)
        self.assertEqual(
            len(self.service.store.get(sub.id).notified_keys), 2)
        # 目标日期过完后由 cleanup 标 expired 结束
        self.service.store.cleanup(
            datetime(2026, 12, 22, 12, 0, tzinfo=TZ), 48)
        self.assertEqual(self.service.store.get(sub.id).status,
                         "expired")

    def test_once_is_default_and_ends(self):
        sub = self._create_and_verify()
        self.assertEqual(sub.notify_mode, "once")
        self.service.check_once()
        self.assertEqual(self.service.store.get(sub.id).status, "done")

    def test_invalid_notify_mode_rejected(self):
        with self.assertRaises(WebError):
            self.service.create_subscription(
                form(notify_mode="sometimes"))

    def test_reorder_params_carry_notify_mode(self):
        sub = self._create_and_verify(notify_mode="incremental")
        self.assertEqual(sub.reorder_params().get("notify_mode"),
                         "incremental")


class ReleaseChangeMailTest(unittest.TestCase):
    """定档/改档/撤档告知邮件。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [], movies=[{
            "id": "42", "name": "示例大片3", "release_date": "",
            "versions": [], "status_label": "待定档"}])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def _create_and_verify(self):
        sub = self.service.create_subscription(form(
            movie_title="示例大片3", movie_id="42",
            mode="release_day", date="", date_to=""))
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        return self.service.store.get(sub.id)

    def _release_mails(self):
        return [m for m in self.mailer.sent
                if "已定档" in m["subject"]
                or "档期变更" in m["subject"]]

    def test_dated_changed_and_withdrawn_each_mail_once(self):
        sub = self._create_and_verify()
        self.assertEqual(self._release_mails(), [])
        # 定档（窗口外，仍等待）：发已定档告知
        self.provider.movies[0]["release_date"] = "2027-12-17"
        self.service._refresh_release_dates([sub], force=True)
        self.assertEqual(len(self._release_mails()), 1)
        self.assertIn("已定档 2027-12-17",
                      self._release_mails()[0]["subject"])
        # 无变化再查：不重复发
        sub = self.service.store.get(sub.id)
        self.service._refresh_release_dates([sub], force=True)
        self.assertEqual(len(self._release_mails()), 1)
        # 改档：发档期变更
        self.provider.movies[0]["release_date"] = "2027-12-24"
        self.service._refresh_release_dates([sub], force=True)
        self.assertEqual(len(self._release_mails()), 2)
        self.assertIn("上映日改为 2027-12-24",
                      self._release_mails()[1]["subject"])
        # 撤档：发待定告知
        sub = self.service.store.get(sub.id)
        self.provider.movies[0]["release_date"] = ""
        self.service._refresh_release_dates([sub], force=True)
        self.assertEqual(len(self._release_mails()), 3)
        self.assertIn("待定", self._release_mails()[2]["subject"])


class MaoyanApiHealthTest(unittest.TestCase):
    """猫眼搜索类接口连续失败同样告警 admin，恢复发恢复通知。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [], movies_error=True)
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer, admin_email="admin@example.com",
            failure_alert_threshold=3)

    def tearDown(self):
        self.tmp.cleanup()

    def _alerts(self):
        return [m for m in self.mailer.sent
                if m["to"] == "admin@example.com"]

    def test_search_failures_alert_and_recovery(self):
        for _ in range(2):
            with self.assertRaises(WebError):
                self.service.search_movies("letmein", "示例大片", 20)
        self.assertEqual(self._alerts(), [])
        with self.assertRaises(WebError):
            self.service.search_movies("letmein", "示例大片", 20)
        self.assertEqual(len(self._alerts()), 1)
        self.assertIn("猫眼搜索/排片接口", self._alerts()[0]["subject"])
        # 持续失败只告警一次
        with self.assertRaises(WebError):
            self.service.search_movies("letmein", "示例大片", 20)
        self.assertEqual(len(self._alerts()), 1)
        # 恢复：重置 + 恢复通知
        self.provider.movies_error = False
        self.service.search_movies("letmein", "复仇者联盟5", 20)
        self.assertEqual(len(self._alerts()), 2)
        self.assertIn("已恢复", self._alerts()[1]["subject"])


class RememberFormPageTest(unittest.TestCase):
    def test_page_remembers_last_choices_locally(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = make_service(tmp.name)
        page = render_page(service.config)
        self.assertIn("localStorage", page)
        self.assertIn("增量通知", page)
        self.assertIn('name="notify_mode"', page)


class AdminTrendChartTest(unittest.TestCase):
    def test_daily_counts_and_chart_render(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mailer = FakeMailer()
        provider = FakeProvider("maoyan", [show()])
        service = make_service(
            tmp.name, providers={"maoyan": provider}, mailer=mailer,
            admin_token="s3cret-token")
        sub = service.create_subscription(form())
        service.verify(token_from(mailer.sent[-1], "verify"))
        service.check_once()  # 产生一条开票通知
        stats = service.admin_stats("s3cret-token")
        self.assertEqual(len(stats["daily"]), 14)
        today = stats["daily"][-1]
        self.assertEqual(today["date"], "2026-12-12")
        self.assertEqual(today["subs"], 1)
        self.assertEqual(today["notif_ok"], 1)
        from cinema_watcher.web.server import render_admin_page
        page = render_admin_page(stats, "s3cret-token")
        self.assertIn("近 14 天趋势", page)
        self.assertIn("<svg", page)
        self.assertIn("white-space:nowrap", page)


class ReleaseObservationTest(unittest.TestCase):
    """放票观测：有订阅才记，夹出实际放票时刻区间。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer)

    def tearDown(self):
        self.tmp.cleanup()

    def test_absent_then_on_sale_bounds_release_time(self):
        sub = self.service.create_subscription(form())
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        # 未放票轮询：记 absent
        self.service.check_once()
        obs = self.service.store.list_observations()
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["show_date"], "2026-12-21")
        self.assertEqual(obs[0]["first_on_sale_at"], "")
        self.assertTrue(obs[0]["last_not_on_sale_at"])
        # 放票后：记 first_on_sale，last_not 不再被覆盖
        self.provider.showtimes = [show()]
        self.service.check_once()
        obs = self.service.store.list_observations()
        self.assertEqual(len(obs), 1)
        self.assertTrue(obs[0]["first_present_at"])
        self.assertTrue(obs[0]["first_on_sale_at"])
        self.assertLessEqual(obs[0]["last_not_on_sale_at"],
                             obs[0]["first_on_sale_at"])
        # 订阅已 done，后续轮询不再新增观测组合
        self.service.check_once()
        self.assertEqual(self.service.store.count_observations(), 1)


class MaoyanFallbackTest(unittest.TestCase):
    """猫眼搜索/选项接口挂时的兜底：淘票票 openDay、豆瓣、排片推导。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mailer = FakeMailer()

    def test_release_fallback_to_taopiaopiao_open_day(self):
        maoyan = FakeProvider("maoyan", [], movies=[{
            "id": "42", "name": "示例大片3", "release_date": "",
            "versions": [], "status_label": "待定档"}])
        tpp = FakeProvider("taopiaopiao", [])
        tpp.fetch_release_date = lambda cid, title: "2026-12-31"
        service = make_service(
            self.tmp.name,
            providers={"maoyan": maoyan, "jycinema": FakeProvider(
                "jycinema", []), "taopiaopiao": tpp},
            mailer=self.mailer)
        service.config.preset_cinemas = [{
            "name": "金逸示例店双线",
            "sources": [
                {"provider": "maoyan", "label": "猫眼",
                 "cinema": {"id": "20001", "name": "金逸示例店"}},
                {"provider": "taopiaopiao", "label": "淘票票",
                 "cinema": {"id": "30001", "name": "金逸示例店"}},
            ]}]
        sub = service.create_subscription(form(
            preset_cinema="金逸示例店双线", cinema_id="",
            movie_title="示例大片3", movie_id="42",
            mode="release_day", date="", date_to=""))
        service.verify(token_from(self.mailer.sent[-1], "verify"))
        maoyan.movies_error = True
        service.check_once()
        done = service.store.get(sub.id)
        self.assertEqual(done.release_date, "2026-12-31")
        self.assertEqual(done.date_from, "2026-12-31")

    def test_options_fallback_derives_from_other_source(self):
        maoyan = FakeProvider("maoyan", [], options_error=True)
        jy = FakeProvider("jycinema", [show(
            version="IMAX 2D", language="原版", hall_name="8号厅")])
        service = make_service(
            self.tmp.name,
            providers={"maoyan": maoyan, "jycinema": jy},
            mailer=self.mailer)
        options = service.cinema_options(
            "letmein", "金逸示例店双线", "", "复仇者联盟5",
            "2026-12-21")
        self.assertIn("IMAX 2D", options["versions"])
        self.assertIn("原版", options["languages"])
        self.assertTrue(options["has_showtimes"])

    def test_douban_coming_parse(self):
        service = make_service(
            self.tmp.name, providers={"maoyan": FakeProvider(
                "maoyan", [])}, mailer=self.mailer)
        html = ("<table><tr><td>12月31日</td><td>"
                '<a href="https://movie.douban.com/subject/1/" '
                'title="示例大片3">示例大片3</a></td></tr>'
                "<tr><td>1月5日</td><td>"
                '<a href="https://movie.douban.com/subject/2/">'
                "跨年片</a></td></tr></table>")
        service._http = type("H", (), {
            "request": lambda self, *a, **k: (200, html, {})})()
        rows = service._douban_coming()
        self.assertEqual(rows[0][0], "示例大片3")
        self.assertEqual(rows[0][1].isoformat(), "2026-12-31")
        self.assertEqual(rows[1][1].isoformat(), "2027-01-05")


class CinemaSearchFallbackTest(unittest.TestCase):
    def test_maoyan_down_falls_back_to_taopiaopiao(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        maoyan = FakeProvider("maoyan", [])
        maoyan.search_cinemas = lambda kw, city: (_ for _ in ()).throw(
            RuntimeError("maoyan down"))
        tpp = FakeProvider("taopiaopiao", [])
        tpp.search_cinemas = lambda kw, city, latitude="", longitude="": [
            {"id": "30001", "nm": "金逸示例店", "addr": "示例路"}]
        service = make_service(
            tmp.name, providers={"maoyan": maoyan, "taopiaopiao": tpp},
            mailer=FakeMailer())
        results = service.search_cinemas("letmein", 20, "金逸")
        self.assertEqual(results[0]["provider"], "taopiaopiao")
        self.assertEqual(results[0]["id"], "30001")
        # 提交时回传 provider，订阅源为淘票票单线
        name, sources = service._resolve_cinema({
            "cinema_id": "30001", "cinema_name": "金逸示例店",
            "cinema_provider": "taopiaopiao"})
        self.assertEqual([s["provider"] for s in sources],
                         ["taopiaopiao"])


class MovieSearchDegradationTest(unittest.TestCase):
    """猫眼电影搜索挂时：下拉豆瓣兜底、上映首日按片名等待。"""

    def test_release_day_create_waits_by_title_when_maoyan_down(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mailer = FakeMailer()
        maoyan = FakeProvider("maoyan", [], movies_error=True)
        service = make_service(
            tmp.name, providers={"maoyan": maoyan,
                                 "jycinema": FakeProvider(
                                     "jycinema", [])},
            mailer=mailer)
        service._douban_coming = lambda: []
        sub = service.create_subscription(form(
            preset_cinema="金逸示例店双线", cinema_id="",
            movie_title="示例大片3", movie_id="",
            mode="release_day", date="", date_to=""))
        service.verify(token_from(mailer.sent[-1], "verify"))
        stored = service.store.get(sub.id)
        self.assertEqual(stored.status, "active")
        self.assertTrue(stored.waiting_release)
        self.assertEqual(stored.movie_id, "")
        # 猫眼恢复后刷新按片名命中并补 id/定档
        maoyan.movies_error = False
        maoyan.movies = [{"id": "42", "name": "示例大片3",
                          "release_date": "2026-12-31",
                          "versions": [], "status_label": "预售"}]
        service.check_once()
        stored = service.store.get(sub.id)
        self.assertEqual(stored.movie_id, "42")
        self.assertEqual(stored.release_date, "2026-12-31")
        self.assertEqual(stored.date_from, "2026-12-31")

    def test_movie_dropdown_falls_back_to_douban(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        maoyan = FakeProvider("maoyan", [], movies_error=True)
        service = make_service(
            tmp.name, providers={"maoyan": maoyan},
            mailer=FakeMailer())
        from datetime import date as _date
        service._douban_coming = lambda: [
            ("示例大片3", _date(2026, 12, 31)),
            ("别的片", _date(2026, 12, 31))]
        results = service.search_movies("letmein", "示例大片", 20)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["release_date"], "2026-12-31")


class DependencyStatusTest(unittest.TestCase):
    def test_admin_shows_degraded_and_last_fallback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        maoyan = FakeProvider("maoyan", [], movies_error=True)
        service = make_service(
            tmp.name, providers={"maoyan": maoyan},
            mailer=FakeMailer(), admin_token="s3cret-token")
        from datetime import date as _date
        service._douban_coming = lambda: [
            ("示例大片3", _date(2026, 12, 31))]
        # 触发一次豆瓣兜底，产生降级记录与搜索失败健康状态
        service.search_movies("letmein", "示例大片", 20)
        stats = service.admin_stats("s3cret-token")
        deps = {d["feature"]: d for d in stats["dependencies"]}
        movie_dep = deps["电影搜索/定档跟踪"]
        self.assertEqual(movie_dep["state"], "降级中")
        self.assertEqual(movie_dep["last_fallback"], "豆瓣即将上映列表")
        self.assertEqual(movie_dep["fallback_count_24h"], 1)
        from cinema_watcher.web.server import render_admin_page
        page = render_admin_page(stats, "s3cret-token")
        self.assertIn("功能依赖状态", page)
        self.assertIn("降级中", page)
        self.assertIn("最近备用：豆瓣即将上映列表", page)


class AdminOpsAndRetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mailer = FakeMailer()
        self.provider = FakeProvider("maoyan", [], movies=[{
            "id": "42", "name": "示例大片3", "release_date": "",
            "versions": [], "status_label": "待定档"}])
        self.service = make_service(
            self.tmp.name, providers={"maoyan": self.provider},
            mailer=self.mailer, admin_token="s3cret-token")

    def test_waiting_reminder_sent_once_after_30_days(self):
        sub = self.service.create_subscription(form(
            movie_title="示例大片3", movie_id="42",
            mode="release_day", date="", date_to=""))
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        # 把创建时间改到 31 天前
        old = (NOW - timedelta(days=31)).isoformat()
        with self.service.store._lock:
            self.service.store._conn.execute(
                "UPDATE subscriptions SET created_at=? WHERE id=?",
                (old, sub.id))
            self.service.store._conn.commit()
        sent_before = len(self.mailer.sent)
        self.service.check_once()
        self.assertEqual(len(self.mailer.sent), sent_before + 1)
        self.assertIn("仍在等待定档", self.mailer.sent[-1]["subject"])
        self.service.check_once()  # 只发一次
        self.assertEqual(len(self.mailer.sent), sent_before + 1)

    def test_admin_cancel_and_resend_verify(self):
        sub = self.service.create_subscription(
            form(movie_title="示例大片3"))
        self.service.admin_resend_verify("s3cret-token", sub.id)
        self.assertIn("请确认您的订阅", self.mailer.sent[-1]["subject"])
        cancelled = self.service.admin_cancel_subscription(
            "s3cret-token", sub.id)
        self.assertEqual(cancelled.status, "cancelled")
        with self.assertRaises(WebError):
            self.service.admin_cancel_subscription("wrong", sub.id)

    def test_retention_purges_old_finished_only(self):
        sub = self.service.create_subscription(
            form(movie_title="示例大片3"))
        self.service.verify(token_from(self.mailer.sent[-1], "verify"))
        self.service.store.update(sub.id, status="done")
        old = (NOW - timedelta(days=400)).isoformat()
        with self.service.store._lock:
            self.service.store._conn.execute(
                "UPDATE subscriptions SET created_at=? WHERE id=?",
                (old, sub.id))
            self.service.store._conn.commit()
        self.service.check_once()
        self.assertIsNone(self.service.store.get(sub.id))

    def test_observation_analysis(self):
        store = self.service.store
        for provider, hour in (("maoyan", 10), ("taopiaopiao", 11)):
            store.record_observation(
                provider=provider, cinema_id="1",
                cinema_name="示例影城", movie_title="示例大片3",
                show_date="2026-12-31", state="absent",
                now=datetime(2026, 12, 20, 9, tzinfo=TZ))
            store.record_observation(
                provider=provider, cinema_id="1",
                cinema_name="示例影城", movie_title="示例大片3",
                show_date="2026-12-31", state="on_sale",
                now=datetime(2026, 12, 24, hour, tzinfo=TZ))
        analysis = self.service._observation_analysis()
        self.assertEqual(analysis["valid"], 2)
        self.assertEqual(analysis["cinemas"][0]["avg_lead_days"], 7.0)
        self.assertEqual(analysis["first_source"][0][0], "maoyan")
