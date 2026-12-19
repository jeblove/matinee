"""网页订阅版配置（web.json）。与个人版 config.json 完全独立。

邀请码与邮件密钥不建议写进文件：邀请码可用环境变量
CINEMA_INVITE_CODES（逗号分隔，可多个）注入，SMTP 密码只走
环境变量（smtp.password_env 指明变量名，默认 CINEMA_SMTP_PASSWORD），
Resend API Key 同样只走环境变量（resend_api_key_env，默认
RESEND_API_KEY）。
发信通道 mail_provider: "smtp"（默认）| "resend"（HTTPS API，
适合连不上境外 SMTP 的部署机）。smtp 模式未配置 smtp.host 时
进入开发模式：邮件写入本地 outbox 目录；resend 模式缺 Key
直接报错，不静默降级。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

# 猫眼常用城市 id（2026-12-12 实测搜索核对）。不在列表里的城市，
# 页面上可手动填城市 id（猫眼城市页 URL 里能看到），或在
# web.json 的 extra_cities 里补充 {"城市名": id}。
MAOYAN_CITIES: dict[str, int] = {
    "北京": 1, "上海": 10, "广州": 20, "深圳": 30, "天津": 40,
    "西安": 42, "重庆": 45, "杭州": 50, "南京": 55, "武汉": 57,
    "成都": 59, "青岛": 60, "大连": 65, "长沙": 70, "苏州": 80,
    "东莞": 91, "佛山": 92,
}

# 猫眼城市 id -> 淘票票搜索参数（国标行政区划码, 纬度, 经度），
# 经纬度为城市中心近似值。网页版搜索选中的影院据此自动补一条
# 淘票票数据源（与猫眼双线并行，谁先放票谁通知）；不在表内的
# 城市只用猫眼单线，不影响订阅。
MAOYAN_CITY_TAOPIAOPIAO: dict[int, tuple[str, str, str]] = {
    1: ("110100", "39.90", "116.40"),    # 北京
    10: ("310100", "31.23", "121.47"),   # 上海
    20: ("440100", "23.13", "113.26"),   # 广州
    30: ("440300", "22.54", "114.06"),   # 深圳
    40: ("120100", "39.13", "117.20"),   # 天津
    42: ("610100", "34.34", "108.94"),   # 西安
    45: ("500100", "29.56", "106.55"),   # 重庆
    50: ("330100", "30.27", "120.15"),   # 杭州
    55: ("320100", "32.06", "118.80"),   # 南京
    57: ("420100", "30.59", "114.31"),   # 武汉
    59: ("510100", "30.67", "104.06"),   # 成都
    60: ("370200", "36.07", "120.38"),   # 青岛
    65: ("210200", "38.91", "121.61"),   # 大连
    70: ("430100", "28.23", "112.94"),   # 长沙
    80: ("320500", "31.30", "120.59"),   # 苏州
    91: ("441900", "23.02", "113.75"),   # 东莞
    92: ("440600", "23.02", "113.12"),   # 佛山
}


class WebConfigError(ValueError):
    pass


@dataclass
class SmtpConfig:
    host: str = ""
    port: int = 465
    username: str = ""
    password_env: str = "CINEMA_SMTP_PASSWORD"
    from_addr: str = ""
    use_ssl: bool = True
    starttls: bool = False
    timeout_seconds: int = 20

    @property
    def configured(self) -> bool:
        return bool(self.host)

    @property
    def sender(self) -> str:
        return self.from_addr or self.username


@dataclass
class WebConfig:
    invite_codes: list[str] = field(default_factory=list)
    host: str = "127.0.0.1"
    port: int = 8765
    # 对外访问地址（邮件里验证/取消链接的前缀），如 https://tickets.example.com
    # 留空则按 http://host:port 生成（本地开发够用，上线务必填真实域名）
    base_url: str = ""
    database: str = "data/web.db"
    outbox_dir: str = "data/outbox"
    poll_interval_seconds: int = 300
    # 自适应轮询（v0.11.0，v0.11.1 加已放票边界因素）：按距目标日期
    # 与目标离已放边界的距离分档取更勤者（差 1 天 2 分钟起），
    # poll_interval_seconds 为基准档；关掉则恒定基准间隔。
    adaptive_polling: bool = True
    timezone: str = "Asia/Shanghai"
    http_timeout_seconds: int = 20
    plugin_dirs: list[str] = field(default_factory=list)
    user_agent: str = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/126.0 Safari/537.36 matinee/0.1")
    smtp: SmtpConfig = field(default_factory=SmtpConfig)
    # 发信通道（v0.9.0）：smtp=现有 SMTP；resend=Resend HTTPS API
    mail_provider: str = "smtp"
    mail_from: str = ""                  # 发件人（优先于 smtp.from；
    #                                      resend 模式必填或用 smtp.from）
    resend_api_key_env: str = "RESEND_API_KEY"  # Resend Key 的环境变量名
    mail_fallback_smtp: bool = True      # resend 失败时回退 SMTP 再发一次
    #                                      （需 smtp 配置完整；默认开）
    # 预置影院（可选）：[{name, sources:[{provider,label,cinema:{id,name},
    # provider_options}]}]，页面上可直接选，如金逸示例店官网+猫眼双线。
    preset_cinemas: list[dict[str, Any]] = field(default_factory=list)
    extra_cities: dict[str, int] = field(default_factory=dict)
    # 防滥用（邀请制够用）
    max_active_per_email: int = 5        # 每邮箱同时待验证+活跃订阅上限
    submit_per_ip_per_hour: int = 10     # 每 IP 每小时提交上限
    submit_per_email_per_hour: int = 5   # 每邮箱每小时提交上限
    verify_ttl_hours: int = 48           # 未验证订阅保留时长
    max_days_ahead: int = 60             # 目标日期最远可订天数
    trust_proxy: bool = False            # 反向代理后才设 true（读 X-Forwarded-For）
    # v0.8.0 新增
    admin_email: str = ""                # 数据源连续失败告警收件人（空=只记日志）
    failure_alert_threshold: int = 6     # 同一数据源连续失败几轮发告警
    max_date_range_days: int = 14        # 多日期订阅的日期范围跨度上限（天）
    captcha_enabled: bool = True         # 提交/查询订阅的算术验证码开关
    admin_token: str = ""                # /admin 管理统计页 token（空=该页 404；
    #                                      也可走环境变量 CINEMA_ADMIN_TOKEN）
    immediate_check_on_verify: bool = True  # 激活后立即查一次（已开售马上通知）
    # 已验证配对免验证（v0.14.0）：同一邀请码+邮箱验证过一次后，
    # 有效期内再订免邮箱验证直接生效（每次使用刷新有效期）；0=关闭
    verified_pair_ttl_days: int = 180
    # 数据保留：已结束订阅/通知记录保留天数（0=永久保留）；
    # 放票观测不清理。用户量小默认留一年。
    retention_days: int = 365
    # 上映首日等待定档超过此天数仍无档期，发一次提醒邮件
    # （防片名填错静默等待）；0=关闭。
    waiting_remind_days: int = 30

    @property
    def mail_sender(self) -> str:
        """实际发件人：mail_from 优先，其次 smtp.from / smtp.username。"""
        return self.mail_from or self.smtp.sender

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def cities(self) -> dict[str, int]:
        merged = dict(MAOYAN_CITIES)
        merged.update(self.extra_cities)
        return merged

    @property
    def public_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"


def load_web_config(path: str | Path) -> WebConfig:
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise WebConfigError(
            f"web 配置文件不存在: {p}（可从 web.example.json 复制一份改）") from e
    except json.JSONDecodeError as e:
        raise WebConfigError(f"web 配置文件不是合法 JSON: {e}") from e
    if not isinstance(raw, dict):
        raise WebConfigError("web 配置根节点必须是对象")

    invite_codes = [str(c).strip() for c in raw.get("invite_codes", [])
                    if str(c).strip()]
    env_codes = os.environ.get("CINEMA_INVITE_CODES", "")
    invite_codes += [c.strip() for c in env_codes.split(",") if c.strip()]
    if not invite_codes:
        raise WebConfigError(
            "未配置邀请码：web.json 里填 invite_codes 数组，"
            "或设置环境变量 CINEMA_INVITE_CODES（逗号分隔，可多个）")

    smtp_raw = raw.get("smtp") or {}
    if not isinstance(smtp_raw, dict):
        raise WebConfigError("smtp 必须是对象")
    smtp = SmtpConfig(
        host=str(smtp_raw.get("host", "")).strip(),
        port=int(smtp_raw.get("port", 465)),
        username=str(smtp_raw.get("username", "")).strip(),
        password_env=str(smtp_raw.get("password_env",
                                      "CINEMA_SMTP_PASSWORD")),
        from_addr=str(smtp_raw.get("from", "")).strip(),
        use_ssl=bool(smtp_raw.get("use_ssl", True)),
        starttls=bool(smtp_raw.get("starttls", False)),
        timeout_seconds=int(smtp_raw.get("timeout_seconds", 20)),
    )
    if smtp.configured and not smtp.sender:
        raise WebConfigError("smtp 已配置 host 时需要 username 或 from")

    presets = raw.get("preset_cinemas") or []
    if not isinstance(presets, list):
        raise WebConfigError("preset_cinemas 必须是数组")
    for i, preset in enumerate(presets):
        if not isinstance(preset, dict) or not preset.get("name") \
                or not preset.get("sources"):
            raise WebConfigError(
                f"preset_cinemas[{i}] 需要 name 与非空 sources 数组")
        for j, src in enumerate(preset["sources"]):
            cinema = (src or {}).get("cinema") or {}
            if not src.get("provider") or "id" not in cinema:
                raise WebConfigError(
                    f"preset_cinemas[{i}].sources[{j}] 需要 provider 与 cinema.id")

    cfg = WebConfig(
        invite_codes=invite_codes,
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 8765)),
        base_url=str(raw.get("base_url", "")).strip(),
        database=str(raw.get("database", "data/web.db")),
        outbox_dir=str(raw.get("outbox_dir", "data/outbox")),
        poll_interval_seconds=int(raw.get("poll_interval_seconds", 300)),
        adaptive_polling=bool(raw.get("adaptive_polling", True)),
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        http_timeout_seconds=int(raw.get("http_timeout_seconds", 20)),
        plugin_dirs=list(raw.get("plugin_dirs", [])),
        smtp=smtp,
        mail_provider=str(raw.get("mail_provider", "smtp")).strip().lower(),
        mail_from=str(raw.get("mail_from", "")).strip(),
        resend_api_key_env=str(raw.get("resend_api_key_env",
                                       "RESEND_API_KEY")).strip()
        or "RESEND_API_KEY",
        mail_fallback_smtp=bool(raw.get("mail_fallback_smtp", True)),
        preset_cinemas=presets,
        extra_cities={str(k): int(v) for k, v in
                      (raw.get("extra_cities") or {}).items()},
        max_active_per_email=int(raw.get("max_active_per_email", 5)),
        submit_per_ip_per_hour=int(raw.get("submit_per_ip_per_hour", 10)),
        submit_per_email_per_hour=int(
            raw.get("submit_per_email_per_hour", 5)),
        verify_ttl_hours=int(raw.get("verify_ttl_hours", 48)),
        max_days_ahead=int(raw.get("max_days_ahead", 60)),
        trust_proxy=bool(raw.get("trust_proxy", False)),
        admin_email=str(raw.get("admin_email", "")).strip(),
        failure_alert_threshold=int(
            raw.get("failure_alert_threshold", 6)),
        max_date_range_days=int(raw.get("max_date_range_days", 14)),
        captcha_enabled=bool(raw.get("captcha_enabled", True)),
        admin_token=(os.environ.get("CINEMA_ADMIN_TOKEN", "").strip()
                     or str(raw.get("admin_token", "")).strip()),
        immediate_check_on_verify=bool(
            raw.get("immediate_check_on_verify", True)),
        verified_pair_ttl_days=int(
            raw.get("verified_pair_ttl_days", 180)),
        retention_days=int(raw.get("retention_days", 365)),
        waiting_remind_days=int(raw.get("waiting_remind_days", 30)),
    )
    if raw.get("user_agent"):
        cfg.user_agent = str(raw["user_agent"])
    if not (1 <= cfg.port <= 65535):
        raise WebConfigError(f"port 不合法: {cfg.port}")
    if cfg.poll_interval_seconds < 10:
        raise WebConfigError("poll_interval_seconds 不能小于 10 秒")
    if cfg.base_url and not cfg.base_url.startswith(("http://", "https://")):
        raise WebConfigError("base_url 应以 http:// 或 https:// 开头")
    try:
        ZoneInfo(cfg.timezone)
    except Exception as e:
        raise WebConfigError(f"未知时区: {cfg.timezone}") from e
    for name in ("max_active_per_email", "submit_per_ip_per_hour",
                 "submit_per_email_per_hour", "verify_ttl_hours",
                 "max_days_ahead", "failure_alert_threshold",
                 "max_date_range_days"):
        if getattr(cfg, name) < 1:
            raise WebConfigError(f"{name} 必须 >= 1")
    if cfg.verified_pair_ttl_days < 0:
        raise WebConfigError("verified_pair_ttl_days 不能为负数（0=关闭）")
    if cfg.retention_days < 0 or cfg.waiting_remind_days < 0:
        raise WebConfigError(
            "retention_days/waiting_remind_days 不能为负数（0=关闭）")
    if cfg.admin_email and "@" not in cfg.admin_email:
        raise WebConfigError("admin_email 格式不正确")
    if cfg.mail_provider not in ("smtp", "resend"):
        raise WebConfigError(
            f"mail_provider 不合法: {cfg.mail_provider!r}"
            "（可用 smtp / resend）")
    if cfg.mail_provider == "resend":
        if not cfg.mail_sender:
            raise WebConfigError(
                "mail_provider=resend 时需要 mail_from（或 smtp.from）"
                "作为发件人，如 \"Matinee <noreply@example.com>\"")
        if not os.environ.get(cfg.resend_api_key_env, "").strip():
            raise WebConfigError(
                f"mail_provider=resend 但环境变量 "
                f"{cfg.resend_api_key_env} 未设置/为空，"
                "请设置 Resend API Key 后再启动")
    return cfg
