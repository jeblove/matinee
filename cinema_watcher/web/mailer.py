"""网页版邮件发送：SMTP / Resend API 真发，或开发模式写 outbox。

通道由 web.json 的 mail_provider 决定（默认 smtp，行为与旧版一致）：
- smtp：未配置 smtp.host 即开发模式，每封邮件写成 outbox 目录下
  一个 .txt（To/Subject/正文）并在日志打印，方便本地验证整条链路。
  SMTP 密码只从环境变量读（smtp.password_env），不进配置文件。
- resend：POST https://api.resend.com/emails（HTTPS，适合连不上
  境外 SMTP 的部署机），Key 只从环境变量读（resend_api_key_env，
  默认 RESEND_API_KEY）；缺 Key 明确报错，不静默降级到 outbox。
  mail_fallback_smtp=true（默认）且 SMTP 配置完整时，Resend 发送
  失败自动改用 SMTP 再发一次：回退成功视为发送成功（日志注明），
  两边都失败才抛 MailError（消息含两边错误摘要，上层会记入
  notifications 日志）。注意极端情况下 Resend 已受理但响应丢失、
  回退又发成功，收件人可能收到两封——通知场景可接受。
发件人：mail_from 优先，其次 smtp.from / smtp.username。
"""
from __future__ import annotations

import logging
import os
import smtplib
import uuid
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from ..mail import MailSendError, send_via_resend
from .config import SmtpConfig

log = logging.getLogger(__name__)


class MailError(RuntimeError):
    pass


class Mailer:
    def __init__(self, smtp: SmtpConfig, outbox_dir: str | Path, *,
                 provider: str = "smtp", mail_from: str = "",
                 resend_api_key_env: str = "RESEND_API_KEY",
                 fallback_smtp: bool = True):
        self.smtp = smtp
        self.outbox_dir = Path(outbox_dir)
        self.provider = provider
        self.mail_from = mail_from
        self.resend_api_key_env = resend_api_key_env
        self.fallback_smtp = fallback_smtp
        # 最近一次发送实际走的通道：outbox / smtp / resend / smtp-fallback
        self.last_channel = ""

    @property
    def dev_mode(self) -> bool:
        return self.provider == "smtp" and not self.smtp.configured

    @property
    def sender(self) -> str:
        return self.mail_from or self.smtp.sender

    def send(self, to: str, subject: str, body: str) -> str | None:
        """发送一封纯文本邮件。开发模式返回 outbox 文件路径，真发返回 None。"""
        if self.dev_mode:
            self.last_channel = "outbox"
            return self._write_outbox(to, subject, body)
        if self.provider == "resend":
            return self._send_resend_with_fallback(to, subject, body)
        self._send_smtp(to, subject, body)
        self.last_channel = "smtp"
        log.info("邮件已发送(SMTP) to=%s subject=%s", to, subject)
        return None

    def _send_resend_with_fallback(self, to: str, subject: str,
                                   body: str) -> None:
        api_key = os.environ.get(self.resend_api_key_env, "").strip()
        if not api_key:
            raise MailError(
                f"mail_provider=resend 但环境变量 "
                f"{self.resend_api_key_env} 为空，请设置 Resend API Key")
        if not self.sender:
            raise MailError(
                "mail_provider=resend 但未配置发件人"
                "（mail_from 或 smtp.from）")
        try:
            mail_id = send_via_resend(
                api_key, self.sender, [to], subject, body,
                timeout=self.smtp.timeout_seconds)
        except MailSendError as resend_err:
            if not (self.fallback_smtp and self.smtp.configured):
                raise MailError(str(resend_err)) from resend_err
            log.warning("Resend 发送失败，回退 SMTP 重发 to=%s: %s",
                        to, resend_err)
            try:
                self._send_smtp(to, subject, body)
            except MailError as smtp_err:
                raise MailError(
                    f"{resend_err}；回退 SMTP 也失败: {smtp_err}"
                ) from smtp_err
            self.last_channel = "smtp-fallback"
            log.info("邮件已发送(Resend 失败回退 SMTP) to=%s subject=%s",
                     to, subject)
            return None
        self.last_channel = "resend"
        log.info("邮件已发送(Resend id=%s) to=%s subject=%s",
                 mail_id, to, subject)
        return None

    def _send_smtp(self, to: str, subject: str, body: str) -> None:
        password = os.environ.get(self.smtp.password_env, "")
        if self.smtp.username and not password:
            raise MailError(
                f"SMTP 已配置但环境变量 {self.smtp.password_env} 为空，"
                "请设置邮件密码/授权码")
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        cls = smtplib.SMTP_SSL if self.smtp.use_ssl else smtplib.SMTP
        try:
            with cls(self.smtp.host, self.smtp.port,
                     timeout=self.smtp.timeout_seconds) as server:
                if self.smtp.starttls and not self.smtp.use_ssl:
                    server.starttls()
                if self.smtp.username:
                    server.login(self.smtp.username, password)
                server.send_message(msg)
        except Exception as e:  # noqa: BLE001 - 统一成 MailError 给上层处理
            raise MailError(f"SMTP 发送失败: {e}") from e

    def _write_outbox(self, to: str, subject: str, body: str) -> str:
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.outbox_dir / f"{stamp}-{uuid.uuid4().hex[:8]}.txt"
        path.write_text(
            f"To: {to}\nSubject: {subject}\n\n{body}\n", encoding="utf-8")
        log.info("[开发模式] 邮件写入 %s to=%s subject=%s\n%s",
                 path, to, subject, body)
        return str(path)
