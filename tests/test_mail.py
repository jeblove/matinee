"""Resend API 发信通道：请求构造、回退、缺 Key、SMTP 兼容。"""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from cinema_watcher.mail import MailSendError, send_via_resend
from cinema_watcher.web.config import SmtpConfig, WebConfigError, load_web_config
from cinema_watcher.web.mailer import Mailer, MailError

TZ = ZoneInfo("Asia/Shanghai")


class FakeResponse:
    def __init__(self, status=200, body='{"id": "mail_123"}'):
        self.status = status
        self._body = body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code=422, body='{"message": "domain not verified"}'):
    return urllib.error.HTTPError(
        "https://api.resend.com/emails", code, "err", {},
        io.BytesIO(body.encode()))


class SendViaResendTest(unittest.TestCase):
    def test_request_shape_and_id(self):
        with patch("cinema_watcher.mail.urllib.request.urlopen",
                   return_value=FakeResponse()) as mock_open:
            mail_id = send_via_resend(
                "re_test", "Matinee <noreply@matinee.example>",
                ["a@example.com"], "主题", "正文", timeout=9)
        self.assertEqual(mail_id, "mail_123")
        req = mock_open.call_args[0][0]
        self.assertEqual(mock_open.call_args[1]["timeout"], 9)
        self.assertEqual(req.full_url, "https://api.resend.com/emails")
        self.assertEqual(req.get_method(), "POST")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["authorization"], "Bearer re_test")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertTrue(headers["user-agent"].startswith(
            "matinee/"))
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload, {
            "from": "Matinee <noreply@matinee.example>",
            "to": ["a@example.com"],
            "subject": "主题",
            "text": "正文",
        })

    def test_http_error_summary(self):
        with patch("cinema_watcher.mail.urllib.request.urlopen",
                   side_effect=http_error()):
            with self.assertRaises(MailSendError) as ctx:
                send_via_resend("re_test", "a@b.c", ["x@y.z"], "s", "t")
        self.assertIn("422", str(ctx.exception))
        self.assertIn("domain not verified", str(ctx.exception))

    def test_network_error_and_empty_key(self):
        with patch("cinema_watcher.mail.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("boom")):
            with self.assertRaises(MailSendError):
                send_via_resend("re_test", "a@b.c", ["x@y.z"], "s", "t")
        with self.assertRaises(MailSendError):
            send_via_resend("", "a@b.c", ["x@y.z"], "s", "t")


def resend_mailer(tmp, smtp=None, **kw):
    kw.setdefault("provider", "resend")
    kw.setdefault("mail_from", "Matinee <noreply@matinee.example>")
    return Mailer(smtp or SmtpConfig(), Path(tmp) / "outbox", **kw)


SMTP_OK = SmtpConfig(host="smtp.example.com", username="me@example.com",
                     from_addr="me@example.com")


class WebMailerResendTest(unittest.TestCase):
    def test_resend_success_mail_from_precedence(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"RESEND_API_KEY": "re_test"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      return_value=FakeResponse()) as mock_open:
            mailer = resend_mailer(tmp, smtp=SMTP_OK)
            self.assertFalse(mailer.dev_mode)
            self.assertIsNone(mailer.send("a@example.com", "主题", "正文"))
            self.assertEqual(mailer.last_channel, "resend")
            payload = json.loads(mock_open.call_args[0][0].data.decode())
            # mail_from 优先于 smtp.from
            self.assertEqual(payload["from"],
                             "Matinee <noreply@matinee.example>")

    def test_fallback_to_smtp_success(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"RESEND_API_KEY": "re_test",
                                        "CINEMA_SMTP_PASSWORD": "pw"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      side_effect=http_error(500, "server error")), \
                patch("cinema_watcher.web.mailer.smtplib.SMTP_SSL") as cls:
            mailer = resend_mailer(tmp, smtp=SMTP_OK)  # fallback 默认开
            self.assertIsNone(mailer.send("a@example.com", "主题", "正文"))
            self.assertEqual(mailer.last_channel, "smtp-fallback")
            server = cls.return_value.__enter__.return_value
            server.login.assert_called_once_with("me@example.com", "pw")
            server.send_message.assert_called_once()

    def test_fallback_disabled(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"RESEND_API_KEY": "re_test"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      side_effect=http_error()), \
                patch("cinema_watcher.web.mailer.smtplib.SMTP_SSL") as cls:
            mailer = resend_mailer(tmp, smtp=SMTP_OK, fallback_smtp=False)
            with self.assertRaises(MailError) as ctx:
                mailer.send("a@example.com", "主题", "正文")
            self.assertIn("422", str(ctx.exception))
            cls.assert_not_called()

    def test_both_fail_error_contains_both(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"RESEND_API_KEY": "re_test",
                                        "CINEMA_SMTP_PASSWORD": "pw"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      side_effect=http_error(500, "resend down")), \
                patch("cinema_watcher.web.mailer.smtplib.SMTP_SSL",
                      side_effect=OSError("smtp down")):
            mailer = resend_mailer(tmp, smtp=SMTP_OK)
            with self.assertRaises(MailError) as ctx:
                mailer.send("a@example.com", "主题", "正文")
            self.assertIn("resend down", str(ctx.exception))
            self.assertIn("smtp down", str(ctx.exception))

    def test_fallback_without_smtp_config(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"RESEND_API_KEY": "re_test"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      side_effect=http_error()):
            mailer = resend_mailer(tmp)  # 无 SMTP 配置，无从回退
            self.assertFalse(mailer.dev_mode)  # resend 不进 outbox
            with self.assertRaises(MailError):
                mailer.send("a@example.com", "主题", "正文")
            self.assertFalse((Path(tmp) / "outbox").exists())

    def test_missing_key_explicit_error(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {}, clear=True):
            mailer = resend_mailer(tmp, smtp=SMTP_OK)
            with self.assertRaises(MailError) as ctx:
                mailer.send("a@example.com", "主题", "正文")
            self.assertIn("RESEND_API_KEY", str(ctx.exception))

    def test_smtp_default_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            mailer = Mailer(SmtpConfig(), Path(tmp) / "outbox")
            self.assertTrue(mailer.dev_mode)  # 未配 host 仍是 outbox
            path = mailer.send("a@example.com", "主题", "正文")
            self.assertIn("正文", Path(path).read_text(encoding="utf-8"))
            self.assertEqual(mailer.last_channel, "outbox")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"CINEMA_SMTP_PASSWORD": "pw"}), \
                patch("cinema_watcher.web.mailer.smtplib.SMTP_SSL") as cls:
            mailer = Mailer(SMTP_OK, Path(tmp) / "outbox")
            mailer.send("a@example.com", "主题", "正文")
            self.assertEqual(mailer.last_channel, "smtp")
            msg = cls.return_value.__enter__.return_value \
                .send_message.call_args[0][0]
            self.assertEqual(msg["From"], "me@example.com")


class WebConfigResendTest(unittest.TestCase):
    def _load(self, tmp, raw, env):
        p = Path(tmp) / "web.json"
        p.write_text(json.dumps(raw), encoding="utf-8")
        with patch.dict(os.environ, env, clear=True):
            return load_web_config(p)

    def test_resend_missing_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(WebConfigError) as ctx:
                self._load(tmp, {
                    "invite_codes": ["x"], "mail_provider": "resend",
                    "mail_from": "Matinee <noreply@matinee.example>",
                }, {})
            self.assertIn("RESEND_API_KEY", str(ctx.exception))

    def test_resend_ok_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._load(tmp, {
                "invite_codes": ["x"], "mail_provider": "resend",
                "mail_from": "Matinee <noreply@matinee.example>",
                "smtp": {"host": "smtp.example.com", "username": "me@example.com",
                         "from": "me@example.com"},
            }, {"RESEND_API_KEY": "re_test"})
            self.assertEqual(cfg.mail_provider, "resend")
            self.assertTrue(cfg.mail_fallback_smtp)  # 默认开
            self.assertEqual(cfg.mail_sender,
                             "Matinee <noreply@matinee.example>")

    def test_resend_missing_sender_and_bad_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(WebConfigError):
                self._load(tmp, {
                    "invite_codes": ["x"], "mail_provider": "resend",
                }, {"RESEND_API_KEY": "re_test"})
            with self.assertRaises(WebConfigError):
                self._load(tmp, {
                    "invite_codes": ["x"], "mail_provider": "sendgrid",
                }, {})

    def test_smtp_default_config_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._load(tmp, {"invite_codes": ["x"]}, {})
            self.assertEqual(cfg.mail_provider, "smtp")
            self.assertFalse(cfg.smtp.configured)


class PersonalEmailResendTest(unittest.TestCase):
    def _event(self):
        from cinema_watcher.config import MovieFilter, Source, Watch
        from cinema_watcher.models import Showtime
        from cinema_watcher.notifiers import NotificationEvent
        watch = Watch(
            id="w1", movie=MovieFilter(title="复仇者联盟5"),
            start=datetime(2026, 12, 21, tzinfo=TZ),
            end=datetime(2026, 12, 21, 23, 59, tzinfo=TZ),
            sources=[Source(provider="maoyan", cinema_id="1",
                            cinema_name="测试影院")],
            cinema_name="测试影院")
        showtime = Showtime(
            provider="maoyan", cinema_id="1", cinema_name="测试影院",
            movie_title="复仇者联盟5",
            start_time=datetime(2026, 12, 21, 14, 40, tzinfo=TZ),
            hall_name="IMAX厅", version="IMAX2D", language="原版")
        return NotificationEvent(watch=watch, showtimes=[showtime],
                                 checked_at=datetime.now(TZ))

    def test_resend_without_smtp_host(self):
        from cinema_watcher.notifiers import build_notifiers
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      return_value=FakeResponse()) as mock_open:
            notifiers = build_notifiers([{
                "type": "email", "mail_provider": "resend",
                "from": "Matinee <noreply@matinee.example>",
                "to": ["me@example.com"]}])
            notifiers[0].send(self._event())
            self.assertEqual(notifiers[0].last_channel, "resend")
            payload = json.loads(mock_open.call_args[0][0].data.decode())
            self.assertEqual(payload["to"], ["me@example.com"])
            self.assertIn("复仇者联盟5", payload["subject"])

    def test_resend_missing_key_rejected_at_build(self):
        from cinema_watcher.notifiers import build_notifiers
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                build_notifiers([{
                    "type": "email", "mail_provider": "resend",
                    "from": "Matinee <noreply@matinee.example>",
                    "to": "me@example.com"}])
            self.assertIn("RESEND_API_KEY", str(ctx.exception))

    def test_resend_fallback_to_smtp(self):
        from cinema_watcher.notifiers import build_notifiers
        with patch.dict(os.environ, {"RESEND_API_KEY": "re_test",
                                     "TEST_SMTP_PW": "pw"}), \
                patch("cinema_watcher.mail.urllib.request.urlopen",
                      side_effect=http_error(500, "down")), \
                patch("cinema_watcher.notifiers.smtplib.SMTP_SSL") as cls:
            notifiers = build_notifiers([{
                "type": "email", "mail_provider": "resend",
                "from": "Matinee <noreply@matinee.example>",
                "smtp_host": "smtp.example.com", "username": "me@example.com",
                "password_env": "TEST_SMTP_PW", "to": ["me@example.com"]}])
            notifiers[0].send(self._event())
            self.assertEqual(notifiers[0].last_channel, "smtp-fallback")
            cls.return_value.__enter__.return_value \
                .send_message.assert_called_once()

    def test_smtp_default_still_requires_host(self):
        from cinema_watcher.notifiers import build_notifiers
        with self.assertRaises(ValueError):
            build_notifiers([{"type": "email", "to": "me@example.com"}])


if __name__ == "__main__":
    unittest.main()
