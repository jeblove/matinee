import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinema_watcher.config import MovieFilter, Watch, load_config
from cinema_watcher.matching import movie_matches, showtime_matches
from cinema_watcher.models import Showtime, ShowtimeStatus
from cinema_watcher.state import StateStore

TZ = ZoneInfo("Asia/Shanghai")


def make_watch(**kw) -> Watch:
    base = dict(
        id="w1", provider="jycinema", cinema_id="1001",
        cinema_name="金逸影城（示例激光IMAX店）",
        movie=MovieFilter(title="复仇者联盟5", aliases=["复仇者联盟 5", "Avengers 5"]),
        start=datetime(2026, 12, 21, 0, 0, tzinfo=TZ),
        end=datetime(2026, 12, 21, 23, 59, 59, tzinfo=TZ),
    )
    base.update(kw)
    return Watch(**base)


def make_showtime(**kw) -> Showtime:
    base = dict(provider="jycinema", cinema_id="1001", cinema_name="金逸影城",
                movie_title="复仇者联盟5", showtime_id="s1",
                start_time=datetime(2026, 12, 21, 19, 30, tzinfo=TZ),
                hall_name="1号激光IMAX厅", version="激光IMAX", language="英语",
                price=99.0, status=ShowtimeStatus.ON_SALE)
    base.update(kw)
    return Showtime(**base)


class TestMatching(unittest.TestCase):
    def test_title_contains_and_alias(self):
        w = make_watch()
        self.assertTrue(movie_matches(w, make_showtime(movie_title="复仇者联盟5：毁灭日")))
        self.assertTrue(movie_matches(w, make_showtime(movie_title="Avengers 5")))
        self.assertFalse(movie_matches(w, make_showtime(movie_title="复仇者联盟4")))

    def test_time_range(self):
        w = make_watch()
        self.assertTrue(showtime_matches(w, make_showtime()))
        self.assertFalse(showtime_matches(w, make_showtime(
            start_time=datetime(2026, 12, 22, 0, 30, tzinfo=TZ))))

    def test_version_language_optional_filters(self):
        # 不填 = 不限
        self.assertTrue(showtime_matches(make_watch(), make_showtime(version="2D", language="国语")))
        # 填了版本只认 IMAX
        w = make_watch(version_keywords=["IMAX"])
        self.assertTrue(showtime_matches(w, make_showtime()))
        self.assertFalse(showtime_matches(w, make_showtime(
            version="2D", hall_name="3号厅", raw={})))
        # 填了语言只认英语；字段为空时可从原始文本里命中
        w = make_watch(language_keywords=["英语"])
        self.assertTrue(showtime_matches(w, make_showtime()))
        self.assertFalse(showtime_matches(w, make_showtime(language="国语", raw={})))
        self.assertTrue(showtime_matches(w, make_showtime(
            language="", raw={"lang": "英语/中字"})))
        # 排除国语版
        w = make_watch(exclude_language_keywords=["国语"])
        self.assertFalse(showtime_matches(w, make_showtime(language="国语", raw={})))


class TestState(unittest.TestCase):
    def test_dedup_and_status_transition(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(Path(d) / "state.json")
            now = datetime.now(TZ)
            not_yet = make_showtime(status=ShowtimeStatus.NOT_ON_SALE)
            # 未开售不触发
            self.assertEqual(store.diff_new("w1", [not_yet], {"on_sale"}), [])
            store.record("w1", [not_yet], now)
            # 状态变为可购 -> 触发
            on_sale = make_showtime(status=ShowtimeStatus.ON_SALE)
            self.assertEqual(len(store.diff_new("w1", [on_sale], {"on_sale"})), 1)
            store.record("w1", [on_sale], now)
            store.save()
            # 重新加载后同一场次不再重复触发
            store2 = StateStore(Path(d) / "state.json")
            self.assertEqual(store2.diff_new("w1", [on_sale], {"on_sale"}), [])


class TestConfig(unittest.TestCase):
    def test_load_example_shape(self):
        cfg = {
            "poll_interval_seconds": 300,
            "notifiers": [{"type": "console"}],
            "watches": [{
                "id": "avengers5", "provider": "jycinema",
                "cinema": {"id": "1001", "name": "金逸影城（示例激光IMAX店）"},
                "movie": {"title": "复仇者联盟5", "aliases": ["Avengers 5"]},
                "time_range": {"start": "2026-12-21T00:00:00",
                               "end": "2026-12-21T23:59:59"},
                "filters": {"version_keywords": ["IMAX"],
                            "language_keywords": ["英语"]},
            }],
        }
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            loaded = load_config(p)
        w = loaded.watches[0]
        self.assertEqual(w.version_keywords, ["IMAX"])
        self.assertEqual(w.language_keywords, ["英语"])
        self.assertEqual(w.start.tzinfo.key, "Asia/Shanghai")


if __name__ == "__main__":
    unittest.main()


class TestPluginLoading(unittest.TestCase):
    def test_external_plugin_dir(self):
        from cinema_watcher.providers import available_providers
        with tempfile.TemporaryDirectory() as d:
            plugin = Path(d) / "my_cinema.py"
            plugin.write_text(
                "from cinema_watcher.providers.base import CinemaProvider\n"
                "class MyCinema(CinemaProvider):\n"
                "    name = 'my_cinema'\n"
                "    display_name = '我的影院'\n"
                "    def fetch_showtimes(self, watch):\n"
                "        return []\n", encoding="utf-8")
            providers = available_providers([d])
            self.assertIn("my_cinema", providers)
            self.assertEqual(providers["my_cinema"][0].display_name, "我的影院")


class TestEmailNotifier(unittest.TestCase):
    def test_email_send_and_config(self):
        import os
        from unittest.mock import MagicMock, patch
        from cinema_watcher.notifiers import NotificationEvent, build_notifiers
        os.environ["TEST_SMTP_PW"] = "secret"
        notifiers = build_notifiers([{
            "type": "email", "smtp_host": "smtp.example.com", "smtp_port": 465,
            "username": "me@example.com", "password_env": "TEST_SMTP_PW",
            "to": ["me@example.com"], "use_ssl": True}])
        event = NotificationEvent(watch=make_watch(), showtimes=[make_showtime()],
                                  checked_at=datetime.now(TZ))
        with patch("cinema_watcher.notifiers.smtplib.SMTP_SSL") as mock_cls:
            smtp = mock_cls.return_value.__enter__.return_value
            notifiers[0].send(event)
            smtp.login.assert_called_once_with("me@example.com", "secret")
            msg = smtp.send_message.call_args[0][0]
            self.assertIn("复仇者联盟5", msg["Subject"])
            self.assertEqual(msg["To"], "me@example.com")

    def test_email_missing_password_env(self):
        from cinema_watcher.notifiers import build_notifiers
        with self.assertRaises(ValueError):
            build_notifiers([{"type": "email", "smtp_host": "smtp.example.com",
                              "to": "a@b.com", "password_env": "NO_SUCH_ENV_VAR_XYZ"}])
