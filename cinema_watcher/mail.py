"""Resend API 发信（网页版与个人版 email 通知共用）。

背景：有些部署机网络连不上境外 SMTP（587/465 被掐），但 HTTPS
正常。Resend 的 API 发信走 https://api.resend.com/emails，
Bearer 鉴权，Key 只从环境变量读、不进配置文件。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import __version__

RESEND_API_URL = "https://api.resend.com/emails"


class MailSendError(RuntimeError):
    pass


def send_via_resend(api_key: str, from_addr: str,
                    to_addrs: list[str], subject: str, text: str,
                    timeout: int = 20) -> str | None:
    """经 Resend API 发一封纯文本邮件，返回 Resend 邮件 id（可能为 None）。

    非 2xx / 网络错误统一抛 MailSendError，消息里带状态码与
    响应摘要，方便上层记入日志/notifications。
    """
    if not api_key:
        raise MailSendError("Resend API Key 为空（检查环境变量是否设置）")
    payload = json.dumps({
        "from": from_addr,
        "to": list(to_addrs),
        "subject": subject,
        "text": text,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        RESEND_API_URL, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": f"matinee/{__version__}",
        })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        raise MailSendError(
            f"Resend 发送失败 HTTP {e.code}: {body[:300]}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise MailSendError(f"Resend 发送失败: {e}") from e
    if not (200 <= status < 300):
        raise MailSendError(
            f"Resend 发送失败 HTTP {status}: {body[:300]}")
    try:
        return json.loads(body).get("id")
    except (json.JSONDecodeError, AttributeError):
        return None
