from __future__ import annotations

import json
import logging
import os
import smtplib
import subprocess
from email.message import EmailMessage
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from .config import Watch
from .http_client import HttpClient
from .mail import MailSendError, send_via_resend
from .models import Showtime

log = logging.getLogger(__name__)


@dataclass
class NotificationEvent:
    watch: Watch
    showtimes: list[Showtime]  # 本次新触发的场次
    checked_at: datetime
    event_type: str = "tickets_on_sale"

    @property
    def title(self) -> str:
        if self.event_type == "low_seats":
            return f"⚠️ 余票不多：{self.watch.movie.title} @ {self.watch.cinema_name}"
        return f"🎬 放票了：{self.watch.movie.title} @ {self.watch.cinema_name}"

    @property
    def text(self) -> str:
        lines = [self.title]
        for s in sorted(self.showtimes, key=lambda x: x.start_time):
            lines.append("· " + s.describe())
            if s.seat_zone_info:
                lines.append(f"  {s.seat_zone_info}")
            if s.sources:
                labels = "、".join(src.get("label") or src["provider"]
                                   for src in s.sources)
                lines.append(f"  来源：{labels}")
                seen_urls = set()
                for src in s.sources:
                    url = src.get("booking_url")
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        label = src.get("label") or src["provider"]
                        lines.append(f"  {label}购票：{url}")
            elif s.booking_url:
                lines.append(f"  {s.booking_url}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "title": self.title,
            "text": self.text,
            "checked_at": self.checked_at.isoformat(),
            "watch": {
                "id": self.watch.id,
                # 兼容旧字段：指向第一个数据源
                "provider": self.watch.provider,
                "cinema_id": self.watch.cinema_id,
                "cinema_name": self.watch.cinema_name,
                "trigger_policy": self.watch.trigger_policy,
                "sources": [{
                    "source_id": src.source_id,
                    "provider": src.provider,
                    "label": src.label or src.provider,
                    "cinema_id": src.cinema_id,
                    "cinema_name": src.cinema_name,
                } for src in self.watch.sources],
                "movie_title": self.watch.movie.title,
                "seat_zone": (self.watch.seat_zone.to_dict()
                              if self.watch.seat_zone else None),
                "time_range": [self.watch.start.isoformat(), self.watch.end.isoformat()],
                "version_keywords": self.watch.version_keywords,
                "language_keywords": self.watch.language_keywords,
            },
            "showtimes": [s.to_dict() for s in self.showtimes],
        }


class Notifier(Protocol):
    """通知接口：实现 send(event) 即可接入自己的通知渠道。"""

    def send(self, event: NotificationEvent) -> None: ...


class ConsoleNotifier:
    def send(self, event: NotificationEvent) -> None:
        print(event.text, flush=True)


class WebhookNotifier:
    """通用 Webhook：POST JSON。Bark/Server酱/企业微信/Telegram bot 等
    大多能用它或在此基础上改 payload 字段接入。"""

    def __init__(self, url: str, headers: dict | None = None, timeout: int = 15,
                 user_agent: str = "matinee/0.1"):
        self.url = url
        self.headers = headers or {}
        self.http = HttpClient(timeout=timeout, user_agent=user_agent)

    def send(self, event: NotificationEvent) -> None:
        self.http.request("POST", self.url, json_body=event.to_dict(),
                          headers=self.headers)


class CommandNotifier:
    """执行外部命令，事件 JSON 从 stdin 传入，标题/正文也在环境变量里。
    例：command: ["python3", "notify.py"]，在 notify.py 里读 sys.stdin。"""

    def __init__(self, command: list[str], timeout: int = 30):
        self.command = command
        self.timeout = timeout

    def send(self, event: NotificationEvent) -> None:
        env = {**os.environ, "CINEMA_NOTIFY_TITLE": event.title,
               "CINEMA_NOTIFY_TEXT": event.text}
        subprocess.run(self.command, input=json.dumps(event.to_dict(), ensure_ascii=False),
                       text=True, env=env, timeout=self.timeout, check=True)


class EmailNotifier:
    """邮件通知，通道 mail_provider: "smtp"（默认）| "resend"。

    SMTP：密码不要写进 config.json，用环境变量传：配置
    password_env 指明环境变量名（如 CINEMA_SMTP_PASSWORD），部署时
    在 systemd EnvironmentFile / docker env 里设置。
    QQ邮箱：smtp.qq.com:465 (use_ssl=true)，密码用授权码不是登录密码；
    Gmail：smtp.gmail.com:465 (use_ssl=true)，密码用应用专用密码；
    Outlook：smtp.office365.com:587 (use_ssl=false, starttls=true)。
    Resend：HTTPS API 发信（适合连不上境外 SMTP 的机器），Key 只走
    环境变量（resend_api_key_env，默认 RESEND_API_KEY），发件人用
    from（或 mail_from）。mail_fallback_smtp=true（默认）且配了
    smtp_host 时，Resend 失败自动回退 SMTP 再发一次。
    """

    def __init__(self, smtp_host: str, smtp_port: int, username: str,
                 password: str, from_addr: str, to_addrs: list[str],
                 use_ssl: bool = True, starttls: bool = False,
                 timeout: int = 30, subject_prefix: str = "",
                 mail_provider: str = "smtp", resend_api_key: str = "",
                 mail_fallback_smtp: bool = True):
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.username = username
        self.password = password
        self.from_addr = from_addr
        self.to_addrs = to_addrs
        self.use_ssl = use_ssl
        self.starttls = starttls
        self.timeout = timeout
        self.subject_prefix = subject_prefix
        self.mail_provider = mail_provider
        self.resend_api_key = resend_api_key
        self.mail_fallback_smtp = mail_fallback_smtp
        self.last_channel = ""

    def send(self, event: NotificationEvent) -> None:
        subject = self.subject_prefix + event.title
        if self.mail_provider == "resend":
            try:
                send_via_resend(self.resend_api_key, self.from_addr,
                                self.to_addrs, subject, event.text,
                                timeout=self.timeout)
            except MailSendError as resend_err:
                if not (self.mail_fallback_smtp and self.smtp_host):
                    raise
                log.warning("Resend 发送失败，回退 SMTP 重发: %s",
                            resend_err)
                try:
                    self._send_smtp(subject, event.text)
                except Exception as smtp_err:
                    raise RuntimeError(
                        f"{resend_err}；回退 SMTP 也失败: {smtp_err}"
                    ) from smtp_err
                self.last_channel = "smtp-fallback"
                log.info("邮件已发送(Resend 失败回退 SMTP) to=%s",
                         self.to_addrs)
                return
            self.last_channel = "resend"
            return
        self._send_smtp(subject, event.text)
        self.last_channel = "smtp"

    def _send_smtp(self, subject: str, text: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.to_addrs)
        msg.set_content(text)
        cls = smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP
        with cls(self.smtp_host, self.smtp_port, timeout=self.timeout) as smtp:
            if self.starttls and not self.use_ssl:
                smtp.starttls()
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)


def build_notifiers(specs: list[dict[str, Any]]) -> list[Notifier]:
    notifiers: list[Notifier] = []
    for spec in specs:
        t = spec.get("type")
        if t == "console":
            notifiers.append(ConsoleNotifier())
        elif t == "webhook":
            if not spec.get("url"):
                raise ValueError("webhook notifier 需要 url")
            notifiers.append(WebhookNotifier(
                spec["url"], headers=spec.get("headers"),
                timeout=int(spec.get("timeout_seconds", 15))))
        elif t == "command":
            if not spec.get("command"):
                raise ValueError("command notifier 需要 command 数组")
            notifiers.append(CommandNotifier(list(spec["command"]),
                                             int(spec.get("timeout_seconds", 30))))
        elif t == "email":
            provider = str(spec.get("mail_provider", "smtp")).lower()
            if provider not in ("smtp", "resend"):
                raise ValueError(
                    f"email notifier mail_provider 不合法: {provider!r}"
                    "（可用 smtp / resend）")
            fallback = bool(spec.get("mail_fallback_smtp", True))
            smtp_host = spec.get("smtp_host", "")
            if not spec.get("to"):
                raise ValueError("email notifier 需要 to")
            if provider == "smtp" and not smtp_host:
                raise ValueError("email notifier 需要 smtp_host")
            username = spec.get("username", "")
            from_addr = spec.get("mail_from") or spec.get("from") or username
            resend_api_key = ""
            if provider == "resend":
                if not from_addr:
                    raise ValueError(
                        "email notifier mail_provider=resend 时需要 "
                        "from（或 mail_from）作为发件人")
                key_env = spec.get("resend_api_key_env", "RESEND_API_KEY")
                resend_api_key = os.environ.get(key_env, "").strip()
                if not resend_api_key:
                    raise ValueError(
                        f"email notifier 的环境变量 {key_env} 未设置"
                        "（Resend API Key）")
            # SMTP 密码只在真的会走 SMTP 时才强制要求
            smtp_used = provider == "smtp" or (fallback and smtp_host)
            password = ""
            if spec.get("password_env"):
                password = os.environ.get(spec["password_env"], "")
                if smtp_used and not password:
                    raise ValueError(
                        f"email notifier 的环境变量 {spec['password_env']} 未设置")
            elif spec.get("password"):
                password = spec["password"]  # 不推荐：明文密码进配置文件
            to_addrs = spec["to"]
            if isinstance(to_addrs, str):
                to_addrs = [to_addrs]
            notifiers.append(EmailNotifier(
                smtp_host=smtp_host,
                smtp_port=int(spec.get("smtp_port", 465)),
                username=username,
                password=password,
                from_addr=from_addr,
                to_addrs=list(to_addrs),
                use_ssl=bool(spec.get("use_ssl", True)),
                starttls=bool(spec.get("starttls", False)),
                timeout=int(spec.get("timeout_seconds", 30)),
                subject_prefix=spec.get("subject_prefix", ""),
                mail_provider=provider,
                resend_api_key=resend_api_key,
                mail_fallback_smtp=fallback))
        else:
            raise ValueError(f"未知 notifier type: {t!r}（可用 console/webhook/command/email）")
    return notifiers


def dispatch(notifiers: list[Notifier], event: NotificationEvent) -> list[str]:
    """逐个通知；单个渠道失败不影响其他渠道，返回错误列表。"""
    errors = []
    for n in notifiers:
        try:
            n.send(event)
        except Exception as e:  # noqa: BLE001 - 通知失败不能拖垮盯盘
            log.exception("通知发送失败 (%s)", type(n).__name__)
            errors.append(f"{type(n).__name__}: {e}")
    return errors
