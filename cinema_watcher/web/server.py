"""网页订阅版 HTTP 服务：http.server 标准库，单页表单 + JSON API。

路由：
  GET  /                订阅页面（中文，移动端可用）
  GET  /api/search      搜影院（需邀请码，防被当开放代理刷）
  GET  /api/movies      搜电影（需邀请码，只含热映/预售/即将上映）
  GET  /api/options     某影院某片真实排片的版本/语言可选值（需邀请码，日期可选）
  GET  /api/captcha     算术验证码题目（提交/查询订阅时用，一次性）
  POST /api/subscribe   提交订阅 -> 发验证邮件
  POST /api/query       申请查询链接（需邀请码）-> 发查询邮件
  GET  /my?token=       我的订阅列表（查询链接，30 分钟有效）
  POST /my/cancel       从查询页取消一条订阅（校验归属）
  GET  /my/edit?token=&sub_id=  修改订阅表单（预填，校验归属）
  POST /my/edit         保存修改（状态不变，不重发验证邮件）
  GET  /api/my/search   修改订阅时搜影院（查询 token 鉴权）
  GET  /admin?token=    管理统计页（未配 admin_token 时 404）
  POST /admin/invites   新建邀请码（admin token 表单鉴权）
  POST /admin/invites/revoke|restore  吊销/恢复邀请码
  GET  /favicon.ico|svg 站点图标
  GET  /verify?token=   验证确认页（POST 才真正激活，防邮件扫描器预取）
  POST /verify
  GET  /cancel?token=   取消确认页（同上）
  POST /cancel
  GET  /healthz
后台线程按 poll_interval_seconds 合并盯盘，与 web 同进程。
"""
from __future__ import annotations

import base64
import html
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse

from .. import __version__
from .config import WebConfig
from .mailer import Mailer
from .service import SubscriptionService, WebError
from .store import SubscriptionStore

log = logging.getLogger(__name__)
MAX_BODY = 16 * 1024


def _optional_positive_int(value: str, label: str) -> int | None:
    """表单可选正整数：空=None（不限），非法报错。"""
    value = (value or "").strip()
    if not value:
        return None
    try:
        number = int(value)
    except ValueError:
        raise WebError(f"{label}应为正整数，或留空表示不限") from None
    if number <= 0:
        raise WebError(f"{label}应为正整数，或留空表示不限")
    return number


def build_service(config: WebConfig, **kwargs) -> SubscriptionService:
    return SubscriptionService(
        config, SubscriptionStore(config.database),
        Mailer(config.smtp, config.outbox_dir,
               provider=config.mail_provider,
               mail_from=config.mail_from,
               resend_api_key_env=config.resend_api_key_env,
               fallback_smtp=config.mail_fallback_smtp), **kwargs)


class _Handler(BaseHTTPRequestHandler):
    server_version = f"matinee-web/{__version__}"
    protocol_version = "HTTP/1.1"

    # 由 make_server 注入
    service: SubscriptionService = None  # type: ignore[assignment]
    config: WebConfig = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # 走 logging，不刷 stderr
        log.info("%s %s", self.client_address[0], fmt % args)

    # ---- 工具 ----
    def _send(self, status: int, body: str,
              content_type: str = "text/html; charset=utf-8",
              extra_headers: dict | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _client_ip(self) -> str:
        if self.config.trust_proxy:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            raise WebError("请求体不合法", 413)
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise WebError("请求体不是合法 JSON") from None
        if not isinstance(data, dict):
            raise WebError("请求体必须是对象")
        return data

    def _read_form(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            raise WebError("请求体不合法", 413)
        parsed = parse_qs(self.rfile.read(length).decode("utf-8"))
        return {k: v[0] for k, v in parsed.items()}

    # ---- 路由 ----
    def do_GET(self):
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if parsed.path == "/":
                self._send(200, render_page(self.config))
            elif parsed.path == "/healthz":
                self._json(200, {"ok": True, "version": __version__})
            elif parsed.path == "/api/search":
                results = self.service.search_cinemas(
                    query.get("invite_code", ""), query.get("city_id", ""),
                    query.get("kw", ""))
                self._json(200, {"cinemas": results})
            elif parsed.path == "/api/movies":
                results = self.service.search_movies(
                    query.get("invite_code", ""), query.get("kw", ""),
                    query.get("city_id", ""),
                    include_undated=query.get("mode") == "release_day")
                self._json(200, {"movies": results})
            elif parsed.path == "/api/options":
                self._json(200, self.service.cinema_options(
                    query.get("invite_code", ""),
                    query.get("preset_cinema", ""),
                    query.get("cinema_id", ""),
                    query.get("movie", ""), query.get("date", "")))
            elif parsed.path in ("/verify", "/cancel"):
                self._send(200, render_confirm_page(
                    parsed.path, query.get("token", "")))
            elif parsed.path == "/api/captcha":
                self._json(200, self.service.new_captcha(
                    ip=self._client_ip()))
            elif parsed.path in ("/favicon.ico", "/favicon.svg"):
                self._send(200, _FAVICON_SVG, "image/svg+xml",
                           {"Cache-Control": "public, max-age=86400"})
            elif parsed.path == "/my":
                token = query.get("token", "")
                email, subs = self.service.list_my_subscriptions(token)
                notice = ("订阅已修改，监测条件已更新。"
                          if query.get("msg") == "updated" else "")
                self._send(200, render_my_page(email, subs, token,
                                               notice=notice))
            elif parsed.path == "/my/edit":
                token = query.get("token", "")
                sub = self.service.get_my_subscription(
                    token, query.get("sub_id", ""))
                if sub.status not in ("pending", "active"):
                    raise WebError("该订阅已结束，不能修改", 410)
                self._send(200, render_edit_page(
                    self.config, sub, token))
            elif parsed.path == "/api/my/search":
                results = self.service.search_cinemas_for_query(
                    query.get("token", ""), query.get("city_id", ""),
                    query.get("kw", ""))
                self._json(200, {"cinemas": results})
            elif parsed.path == "/admin":
                token = query.get("token", "")
                stats = self.service.admin_stats(token)
                notice = {
                    "invite_created": "邀请码已创建，见下方列表，"
                                      "把码发给对应用户即可。",
                    "invite_revoked": "邀请码已吊销，该码不能再提交订阅。",
                    "invite_restored": "邀请码已恢复。",
                }.get(query.get("msg", ""), "")
                self._send(200, render_admin_page(stats, token,
                                                  notice=notice),
                           extra_headers={
                               "X-Robots-Tag": "noindex, nofollow"})
            else:
                self._json(404, {"error": "not found"})
        except WebError as e:
            if parsed.path.startswith("/api/"):
                self._json(e.status, {"error": str(e)})
            else:
                self._send(e.status, render_message_page("出错了", str(e)))
        except Exception:  # noqa: BLE001
            log.exception("GET %s 处理失败", self.path)
            self._json(500, {"error": "服务器内部错误"})

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/subscribe":
                form = self._read_json()
                sub = self.service.create_subscription(
                    form, ip=self._client_ip())
                self._json(201, {
                    "ok": True, "id": sub.id,
                    "message": ("订阅已生效（该邀请码与邮箱此前已验证，"
                                "无需再次验证），确认邮件已发送"
                                if sub.status == "active" else
                                "订阅已提交，请查收验证邮件并点击链接确认"),
                    "target": sub.describe()})
            elif parsed.path == "/api/query":
                form = self._read_json()
                self.service.request_query_link(
                    str(form.get("invite_code", "")),
                    str(form.get("email", "")), ip=self._client_ip(),
                    captcha_id=str(form.get("captcha_id", "")),
                    captcha_answer=str(form.get("captcha_answer", "")))
                # 无论该邮箱是否有订阅都返回同一提示，不泄露
                self._json(200, {
                    "ok": True,
                    "message": "如该邮箱有订阅记录，查询链接已发送，"
                               "请查收邮件"})
            elif parsed.path == "/my/cancel":
                form = self._read_form()
                token = form.get("token", "")
                self.service.cancel_my_subscription(
                    token, form.get("sub_id", ""))
                self._redirect(f"/my?token={quote(token)}")
            elif parsed.path == "/my/edit":
                form = self._read_form()
                token = form.get("token", "")
                self.service.update_my_subscription(
                    token, form.get("sub_id", ""), form)
                self._redirect(
                    f"/my?token={quote(token)}&msg=updated")
            elif parsed.path == "/admin/invites":
                form = self._read_form()
                token = form.get("token", "")
                self.service.admin_create_invite(
                    token, label=form.get("label", ""),
                    max_uses=_optional_positive_int(
                        form.get("max_uses", ""), "最大次数"),
                    days=_optional_positive_int(
                        form.get("days", ""), "有效天数"))
                self._redirect(
                    f"/admin?token={quote(token)}&msg=invite_created")
            elif parsed.path in ("/admin/invites/revoke",
                                 "/admin/invites/restore"):
                form = self._read_form()
                token = form.get("token", "")
                revoked = parsed.path.endswith("/revoke")
                self.service.admin_set_invite_revoked(
                    token, form.get("code", ""), revoked)
                msg = "invite_revoked" if revoked else "invite_restored"
                self._redirect(f"/admin?token={quote(token)}&msg={msg}")
            elif parsed.path in ("/verify", "/cancel"):
                token = self._read_form().get("token", "")
                if parsed.path == "/verify":
                    sub = self.service.verify(token)
                    title, text = "订阅已生效", (
                        f"我们正在为您监测：{sub.describe()}。"
                        "场次开放购票后将邮件通知您，订阅随即自动结束。")
                else:
                    sub = self.service.cancel(token)
                    if sub.status == "cancelled":
                        title, text = "订阅已取消", (
                            f"已取消：{sub.describe()}。不会再收到通知。")
                    else:
                        title, text = "订阅已结束", (
                            f"该订阅已{sub.status}，无需取消："
                            f"{sub.describe()}。")
                self._send(200, render_message_page(title, text))
            else:
                self._json(404, {"error": "not found"})
        except WebError as e:
            if parsed.path.startswith("/api/"):
                self._json(e.status, {"error": str(e)})
            else:
                self._send(e.status, render_message_page("出错了", str(e)))
        except Exception:  # noqa: BLE001
            log.exception("POST %s 处理失败", self.path)
            self._json(500, {"error": "服务器内部错误"})


def make_server(config: WebConfig,
                service: SubscriptionService | None = None
                ) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (_Handler,), {
        "service": service or build_service(config),
        "config": config,
    })
    return ThreadingHTTPServer((config.host, config.port), handler)


def serve(config: WebConfig) -> None:
    """启动 web 服务 + 后台合并盯盘线程（阻塞，Ctrl-C 退出）。"""
    service = build_service(config)
    server = make_server(config, service)
    stop = threading.Event()

    def poll_loop():
        while not stop.is_set():
            try:
                service.check_once()
            except Exception:  # noqa: BLE001 - 一轮失败不能停掉盯盘
                log.exception("web 盯盘一轮失败，下一轮重试")
            stop.wait(service.next_poll_interval_seconds())

    thread = threading.Thread(target=poll_loop, daemon=True,
                              name="web-poller")
    thread.start()
    mode = "开发模式（邮件写 outbox）" if service.mailer.dev_mode \
        else f"{config.mail_provider} 发信"
    log.info("网页订阅版已启动 http://%s:%d（%s，基准轮询 %d 秒%s，数据库 %s）",
             config.host, config.port, mode,
             config.poll_interval_seconds,
             "，自适应分档" if config.adaptive_polling else "",
             config.database)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("收到中断，停止服务")
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


# ---- 页面 ----
_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#171e2e"/>'
    '<circle cx="32" cy="32" r="17" fill="#2563eb"/>'
    '<text x="32" y="40" font-size="22" font-family="sans-serif" '
    'font-weight="bold" fill="#fff" text-anchor="middle">M</text></svg>')

_FAVICON_DATA_URI = ("data:image/svg+xml;base64,"
                     + base64.b64encode(
                         _FAVICON_SVG.encode("utf-8")).decode("ascii"))


def _head(title: str, *, description: str = "",
          noindex: bool = False) -> str:
    """统一 head：标题/OG/twitter card/favicon/样式。"""
    desc = description or (
        "Matinee 影院场次提醒：选择影院、电影与日期，"
        "场次开放购票后第一时间邮件通知您。")
    robots = ('<meta name="robots" content="noindex, nofollow">'
              if noindex else "")
    return f"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(desc, quote=True)}">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(desc, quote=True)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Matinee">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{html.escape(title, quote=True)}">
<meta name="twitter:description" content="{html.escape(desc, quote=True)}">
{robots}
<link rel="icon" type="image/svg+xml" href="{_FAVICON_DATA_URI}">
<style>{_CSS}</style>"""


def render_message_page(title: str, text: str) -> str:
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head(title + " · Matinee", noindex=True)}</head>
<body><main class="card"><h1>{html.escape(title)}</h1>
<p>{html.escape(text)}</p><p><a href="/">返回订阅页</a></p>
</main></body></html>"""


def render_confirm_page(path: str, token: str) -> str:
    if path == "/verify":
        title, button, cls = "确认订阅", "确认订阅", ""
        text = "点击下方按钮确认邮箱后，订阅将正式生效。"
    else:
        title, button, cls = "取消订阅", "确认取消", ' class="danger"'
        text = "点击下方按钮取消本次订阅，之后将不再收到通知。"
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head(title + " · Matinee", noindex=True)}</head>
<body><main class="card"><h1>{title}</h1><p>{text}</p>
<form method="post" action="{path}">
<input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<button type="submit"{cls}>{button}</button></form>
</main></body></html>"""


def render_my_page(email: str, subs: list, token: str,
                   notice: str = "") -> str:
    """查询页：该邮箱全部订阅（倒序），监测中/待验证可修改/取消。"""
    esc = lambda v: html.escape(str(v or ""))  # noqa: E731
    items = []
    for sub in subs:
        rows = [("影院", sub.cinema_name),
                ("订阅方式", "上映首日（含提前点映）"
                 if sub.mode == "release_day" and sub.include_preview
                 else "上映首日" if sub.mode == "release_day"
                 else "指定日期"),
                ("日期", sub.date_label)]
        if sub.time_from or sub.time_to:
            rows.append(("开场时间",
                         f"{sub.time_from or '00:00'}–"
                         f"{sub.time_to or '23:59'}"))
        if sub.version_keywords:
            rows.append(("版本", " / ".join(sub.version_keywords)))
        if sub.language_keywords:
            rows.append(("语言", " / ".join(sub.language_keywords)))
        if sub.seat_zone:
            rows.append(("座位区域", sub.seat_zone))
        if sub.notify_mode == "incremental":
            rows.append(("通知方式", "增量通知新增场次"))
        rows.append(("创建时间",
                     sub.created_at[:16].replace("T", " ")))
        details = "".join(
            f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in rows)
        reorder = "/?" + urlencode(sub.reorder_params())
        cancel = f"""
<div class="actions">
<a class="edit-link" href="{esc(reorder)}">一键再订</a>"""
        if sub.status in ("pending", "active"):
            cancel += f"""
<a class="edit-link" href="/my/edit?token={quote(token)}&amp;sub_id={esc(sub.id)}">修改</a>
<form method="post" action="/my/cancel"
 onsubmit="return confirm('确认取消这条订阅？')">
<input type="hidden" name="token" value="{esc(token)}">
<input type="hidden" name="sub_id" value="{esc(sub.id)}">
<button type="submit" class="cancel">取消订阅</button></form>"""
        cancel += "</div>"
        items.append(f"""
<section class="sub-item">
<div class="head"><div class="title">《{esc(sub.movie_title)}》</div>
<span class="badge {esc(sub.status)}">
{esc(SubscriptionService._status_cn(sub.status))}</span></div>
<dl>{details}</dl>{cancel}
</section>""")
    body = "".join(items) if items else (
        '<p class="empty">该邮箱暂无订阅记录。</p>')
    notice_html = (f'<div class="notice">✅ {esc(notice)}</div>'
                   if notice else "")
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head("我的订阅 · Matinee", noindex=True)}</head>
<body><main class="card">
<h1>我的订阅</h1>
<p class="sub">{esc(email)} 的全部订阅记录（共 {len(subs)} 条，
按创建时间倒序）。本链接 30 分钟内有效。</p>
{notice_html}
{body}
<p><a href="/">返回订阅页</a></p>
<footer>Powered by <a href="https://github.com/jeblove/matinee" target="_blank" rel="noopener">Matinee</a> v{__version__}</footer>
</main></body></html>"""


_ZONE_PRESETS = ("中间区", "后排中间区", "前排区", "后排区")


def render_edit_page(config: WebConfig, sub, token: str) -> str:
    """修改订阅表单：预填现值；邮箱不可改，状态保持不变。

    影院：预置下拉（当前是预置则选中）或搜索重选；都不动则沿用
    原影院。版本/语言为预填文本框（可手改，不做真实值联动）。
    """
    esc = lambda v: html.escape(str(v or ""), quote=True)  # noqa: E731
    preset_names = [p["name"] for p in config.preset_cinemas]
    is_preset = sub.cinema_name in preset_names
    presets = "".join(
        f'<option value="{esc(name)}"'
        f'{" selected" if name == sub.cinema_name else ""}>'
        f'{html.escape(name)}</option>' for name in preset_names)
    cities = "".join(
        f'<option value="{cid}">{html.escape(name)}</option>'
        for name, cid in config.cities.items())
    zone = sub.seat_zone or ""
    zone_custom = zone if zone and zone not in _ZONE_PRESETS else ""
    zone_options = ['<option value="">不限</option>']
    for name in _ZONE_PRESETS:
        zone_options.append(
            f'<option{" selected" if zone == name else ""}>{name}</option>')
    zone_options.append(
        '<option value="__custom__"'
        f'{" selected" if zone_custom else ""}>自定义坐标…</option>')
    status_cn = SubscriptionService._status_cn(sub.status)
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head("修改订阅 · Matinee", noindex=True)}</head>
<body><main class="card">
<h1>修改订阅</h1>
<p class="sub">当前状态：{status_cn}。修改后状态保持不变，
{"仍需点击验证邮件里的链接才会生效" if sub.status == "pending"
 else "将继续为您监测新条件"}；通知邮箱不可修改。</p>
<form method="post" action="/my/edit" id="edit_f">
<input type="hidden" name="token" value="{esc(token)}">
<input type="hidden" name="sub_id" value="{esc(sub.id)}">
<label>通知邮箱</label>
<input value="{esc(sub.email)}" disabled>
<label>影院</label>
<p class="hint" style="margin:0 0 6px">当前：{html.escape(sub.cinema_name)}
（不改影院则下面都不用动）</p>
<select name="preset_cinema" id="preset">
<option value="">— 沿用当前影院 / 自己搜 —</option>{presets}</select>
<fieldset id="cinema_search">
<label>或搜索更换影院</label>
<div class="row"><select id="city">{cities}</select>
<input id="kw" placeholder="影院关键词">
<button type="button" class="ghost" id="search">搜影院</button></div>
<div class="result" id="cinemas"></div>
</fieldset>
<label>电影名</label>
<input name="movie_title" required value="{esc(sub.movie_title)}">
<input type="hidden" name="movie_id" value="{esc(sub.movie_id)}">
<label>订阅方式</label>
<div class="result">
<label><input type="radio" name="mode" value="date"
{" checked" if sub.mode != "release_day" else ""}>
<span>指定日期<span class="addr">自己选日期范围</span></span></label>
<label><input type="radio" name="mode" value="release_day"
{" checked" if sub.mode == "release_day" else ""}>
<span>上映首日<span class="addr">不用选日期，定档后自动监测上映首日场次</span></span></label>
</div>
<label id="preview_row" class="check-row">
<input type="checkbox" name="include_preview"
 value="1"{" checked" if sub.include_preview else ""}>
<span>含提前点映<span class="addr">上映日前两周内有点映场次开票也通知</span></span></label>
<div class="row" id="date_row"><div><label>开始日期</label>
<input name="date_from" id="date_from" type="date"
{" required" if sub.mode != "release_day" else ""}
 value="{esc(sub.date_from)}"></div>
<div><label>结束日期 <span class="opt">可选，空=单日</span></label>
<input name="date_to" type="date"
 value="{esc(sub.date_to if sub.date_to != sub.date_from else '')}"></div></div>
<div class="row"><div><label>开场时间起 <span class="opt">可选</span></label>
<input name="time_from" type="time" value="{esc(sub.time_from)}"></div>
<div><label>开场时间止 <span class="opt">可选</span></label>
<input name="time_to" type="time" value="{esc(sub.time_to)}"></div></div>
<div class="row"><div><label>版本关键词 <span class="opt">可选</span></label>
<input name="version_keywords"
 value="{esc('/'.join(sub.version_keywords))}"></div>
<div><label>语言关键词 <span class="opt">可选</span></label>
<input name="language_keywords"
 value="{esc('/'.join(sub.language_keywords))}"></div></div>
<label>座位区域 <span class="opt">可选，只携带信息不作过滤</span></label>
<select id="zone">{''.join(zone_options)}</select>
<input id="zone_custom" placeholder="如 G14:I23" value="{esc(zone_custom)}"
 style="display:{'block' if zone_custom else 'none'};margin-top:8px">
<label>通知方式</label>
<div class="result">
<label><input type="radio" name="notify_mode" value="once"
{" checked" if sub.notify_mode != "incremental" else ""}>
<span>一次性<span class="addr">首批匹配场次开票通知后订阅结束</span></span></label>
<label><input type="radio" name="notify_mode" value="incremental"
{" checked" if sub.notify_mode == "incremental" else ""}>
<span>增量通知<span class="addr">之后新增的匹配场次继续通知，直到目标日期过完</span></span></label>
</div>
<input type="hidden" name="seat_zone" id="seat_zone">
<input type="hidden" name="cinema_id" id="cinema_id">
<input type="hidden" name="cinema_name" id="cinema_name">
<button type="submit">保存修改</button>
<div id="msg"></div>
</form>
<p><a href="/my?token={quote(token)}">返回我的订阅</a></p>
<footer>Powered by <a href="https://github.com/jeblove/matinee" target="_blank" rel="noopener">Matinee</a> v{__version__}</footer></main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,
  c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
const syncPreset=()=>{{$('cinema_search').disabled=!!$('preset').value;}};
$('preset').addEventListener('change',syncPreset);syncPreset();
const syncMode=()=>{{
  const releaseDay=
    document.querySelector('input[name=mode]:checked')?.value
    ==='release_day';
  $('date_row').style.display=releaseDay?'none':'';
  $('preview_row').style.display=releaseDay?'flex':'none';
  $('date_from').required=!releaseDay;
}};
document.querySelectorAll('input[name=mode]').forEach(el=>
  el.addEventListener('change',syncMode));
syncMode();
$('zone').onchange=()=>{{$('zone_custom').style.display=
  $('zone').value==='__custom__'?'block':'none';}};
$('search').onclick=async()=>{{
  const kw=$('kw').value.trim();
  const m=$('msg');
  if(kw.length<2){{m.textContent='影院关键词至少 2 个字';
    m.className='err';return;}}
  $('search').disabled=true;
  try{{
    const params=new URLSearchParams({{token:{json.dumps(token)},
      city_id:$('city').value,kw:kw}});
    const r=await fetch('/api/my/search?'+params);
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'搜索失败');
    if(!d.cinemas.length){{m.textContent='没搜到，换个关键词试试';
      m.className='err';return;}}
    $('cinemas').innerHTML=d.cinemas.map((c,i)=>
      `<label><input type="radio" name="cinema_pick" value="${{c.id}}"
        data-name="${{esc(c.name)}}" ${{i===0?'checked':''}}>
        <span>${{esc(c.name)}}<span class="addr">${{esc(c.addr||'')}}</span>
        </span></label>`).join('');
    m.textContent='已选好新影院，保存后生效';m.className='ok';
  }}catch(e){{m.textContent=e.message;m.className='err';}}
  $('search').disabled=false;
}};
$('edit_f').onsubmit=()=>{{
  $('seat_zone').value=$('zone').value==='__custom__'
    ?$('zone_custom').value.trim():$('zone').value;
  const picked=document.querySelector('input[name=cinema_pick]:checked');
  if(picked&&!$('preset').value){{
    $('cinema_id').value=picked.value;
    $('cinema_name').value=picked.dataset.name;
  }}
}};
</script></body></html>"""


def render_admin_page(stats: dict, token: str = "",
                      notice: str = "") -> str:
    """管理统计页（服务端渲染，邮箱打码，noindex；含邀请码管理）。"""
    esc = lambda v: html.escape(str(v or ""))  # noqa: E731
    counts = stats["counts"]
    cards = [("总订阅", stats["total"])] + [
        (SubscriptionService._status_cn(s), counts.get(s, 0))
        for s in ("pending", "active", "done", "cancelled", "expired")]
    stat_html = "".join(
        f'<div class="stat"><div class="num">{n}</div>'
        f'<div class="lbl">{esc(label)}</div></div>'
        for label, n in cards)
    sub_rows = "".join(
        f"<tr><td>{esc(SubscriptionService.mask_email(s.email))}</td>"
        f"<td>{esc(s.cinema_name)}《{esc(s.movie_title)}》<br>"
        f"{esc(s.date_label)}</td>"
        f"<td>{esc(SubscriptionService._status_cn(s.status))}</td>"
        f"<td>{esc(s.created_at[:16].replace('T', ' '))}</td></tr>"
        for s in stats["recent_subscriptions"]) or \
        '<tr><td colspan="4">暂无订阅</td></tr>'
    notif_rows = "".join(
        f"<tr><td>{esc(n['created_at'][:16].replace('T', ' '))}</td>"
        f"<td>{esc(n['kind'])}</td><td>{esc(n['status'])}</td>"
        f"<td>{esc(SubscriptionService.mask_email(n['email']))}<br>"
        f"{esc(n['detail'][:80])}</td></tr>"
        for n in stats["recent_notifications"]) or \
        '<tr><td colspan="4">暂无通知记录</td></tr>'
    health_rows = "".join(
        f"<tr><td>{esc(h['label'] or h['provider'])}<br>"
        f"{esc(h['provider'])}:{esc(h['cinema_id'])}</td>"
        f"<td>{h['consecutive_failures']}</td>"
        f"<td>{esc((h['last_checked_at'] or '')[:16].replace('T', ' '))}"
        f"<br>{esc(h['last_error'][:80])}</td></tr>"
        for h in stats["source_health"]) or \
        '<tr><td colspan="3">暂无轮询记录</td></tr>'
    now = stats.get("now")
    token_field = (f'<input type="hidden" name="token" '
                   f'value="{esc(token)}">')
    invite_rows = ""
    for code in stats.get("config_invite_codes") or []:
        invite_rows += (
            f"<tr><td><code>{esc(code)}</code></td>"
            "<td>配置文件主码，不限量</td><td>—</td><td>不过期</td>"
            "<td>有效</td><td>—</td><td></td></tr>")
    for inv in stats.get("invite_codes") or []:
        status = inv.status_label(now) if now else ""
        action = "restore" if inv.revoked else "revoke"
        action_label = "恢复" if inv.revoked else "吊销"
        action_class = "ghost small" if inv.revoked else "cancel small"
        invite_rows += (
            f"<tr><td><code>{esc(inv.code)}</code></td>"
            f"<td>{esc(inv.label) or '—'}</td>"
            f"<td>{esc(inv.usage_label)}</td>"
            f"<td>{esc(inv.expires_at[:10]) or '不过期'}</td>"
            f"<td>{esc(status)}</td>"
            f"<td>{esc(inv.last_used_at[:16].replace('T', ' ')) or '—'}</td>"
            f'<td><form method="post" action="/admin/invites/{action}">'
            f"{token_field}"
            f'<input type="hidden" name="code" value="{esc(inv.code)}">'
            f'<button type="submit" class="{action_class}">'
            f"{action_label}</button></form></td></tr>")
    if not invite_rows:
        invite_rows = '<tr><td colspan="7">暂无邀请码</td></tr>'
    notice_html = (f'<p class="notice">{esc(notice)}</p>'
                   if notice else "")
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head("管理统计 · Matinee", noindex=True)}</head>
<body><main class="card" style="max-width:760px">
<h1>Matinee 管理统计</h1>
{notice_html}
<div class="stat-grid">{stat_html}</div>
<h2>邀请码管理</h2>
<p class="hint">一人一码发给受邀用户：用量只在订阅成功提交时 +1
（查询链接申请不计数），达到上限/过期/吊销后该码不能再提交订阅。
配置文件主码不限量、不可吊销（改 web.json 移除）。</p>
<table class="admin"><tr><th>邀请码</th><th>备注</th><th>用量</th>
<th>过期</th><th>状态</th><th>最后使用</th><th></th></tr>{invite_rows}</table>
<form method="post" action="/admin/invites" class="invite-form">
{token_field}
<div><label>备注（如用户姓名）</label>
<input name="label" maxlength="100" placeholder="如：小明"></div>
<div><label>最大次数 <span class="opt">（可空=不限）</span></label>
<input name="max_uses" inputmode="numeric" placeholder="如 5"></div>
<div><label>有效天数 <span class="opt">（可空=不过期）</span></label>
<input name="days" inputmode="numeric" placeholder="如 30"></div>
<button type="submit">新建邀请码</button>
</form>
<h2>最近 20 条订阅</h2>
<table class="admin"><tr><th>邮箱</th><th>影院/电影/日期</th>
<th>状态</th><th>创建时间</th></tr>{sub_rows}</table>
<h2>最近通知记录</h2>
<table class="admin"><tr><th>时间</th><th>类型</th><th>结果</th>
<th>收件人/摘要</th></tr>{notif_rows}</table>
<h2>数据源轮询状态</h2>
<table class="admin"><tr><th>数据源</th><th>连续失败</th>
<th>最近检查/错误</th></tr>{health_rows}</table>
<footer>Powered by <a href="https://github.com/jeblove/matinee" target="_blank" rel="noopener">Matinee</a> v{__version__}</footer>
</main></body></html>"""


_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,"PingFang SC",
"Microsoft YaHei",sans-serif;background:#0f1420;color:#e8ecf4;
display:flex;justify-content:center;padding:24px 14px}
.card{width:100%;max-width:560px;background:#171e2e;border:1px solid #26314a;
border-radius:16px;padding:26px 22px;box-shadow:0 12px 40px rgba(0,0,0,.45)}
h1{font-size:22px;margin:0 0 6px}.sub{color:#9aa7bf;font-size:14px;
margin:0 0 20px;line-height:1.6}label{display:block;font-size:14px;
color:#c4cee2;margin:16px 0 6px}label .opt{color:#7c8aa5;font-size:12px}
input,select{width:100%;padding:11px 12px;border-radius:10px;
border:1px solid #2c3a57;background:#0f1626;color:#e8ecf4;font-size:15px}
.row{display:flex;gap:10px}.row>*{flex:1}button{width:100%;margin-top:22px;
padding:13px;border:0;border-radius:10px;background:#2563eb;color:#fff;
font-size:16px;font-weight:600;cursor:pointer}
button:hover:not(:disabled){background:#1d4ed8}
button:disabled{opacity:.55}
/* 红色只用于删除/取消等危险操作 */
button.danger{background:#c62f3b}
button.danger:hover:not(:disabled){background:#a92531}
button.ghost{background:#24314d;margin-top:0;width:auto;padding:11px 16px;
font-size:14px;white-space:nowrap}
button.ghost:hover:not(:disabled){background:#2c3a57}.hint{font-size:12px;color:#7c8aa5;
margin-top:6px;line-height:1.5}.result{margin-top:10px}
.result label{display:flex;gap:8px;align-items:flex-start;background:#0f1626;
border:1px solid #2c3a57;border-radius:10px;padding:10px 12px;margin:8px 0;
cursor:pointer}.result input{width:auto;margin-top:3px}
.result .addr{display:block;color:#7c8aa5;font-size:12px;margin-top:2px}
.check-row{display:flex;gap:8px;align-items:flex-start;background:#0f1626;
border:1px solid #2c3a57;border-radius:10px;padding:10px 12px;
margin:8px 0;cursor:pointer}
.check-row input{width:auto;margin-top:3px;flex:none}
.check-row .addr{display:block;color:#7c8aa5;font-size:12px;margin-top:2px}
#msg{margin-top:16px;padding:12px;border-radius:10px;font-size:14px;
display:none;line-height:1.6}#msg.ok{display:block;background:#123524;
color:#8fe3b0}#msg.err{display:block;background:#3d1620;color:#ff9aa8}
a{color:#7db4ff}
footer{margin-top:18px;text-align:center;color:#5b6a85;font-size:12px}
fieldset{border:0;margin:0;padding:0;min-width:0}
fieldset:disabled{opacity:.38}
fieldset:disabled label{cursor:not-allowed}
input:disabled,select:disabled,button:disabled{cursor:not-allowed}
input:disabled{opacity:.38}
h2{font-size:17px;margin:28px 0 4px;padding-top:20px;
border-top:1px solid #26314a}
#query_msg{margin-top:14px;padding:12px;border-radius:10px;font-size:14px;
display:none;line-height:1.6}#query_msg.ok{display:block;background:#123524;
color:#8fe3b0}#query_msg.err{display:block;background:#3d1620;
color:#ff9aa8}
.sub-item{background:#0f1626;border:1px solid #2c3a57;border-radius:12px;
padding:14px 16px;margin:12px 0}
.sub-item .head{display:flex;justify-content:space-between;gap:10px;
align-items:flex-start}
.sub-item .title{font-size:16px;font-weight:600;line-height:1.5}
.badge{flex:none;font-size:12px;padding:3px 10px;border-radius:999px;
background:#24314d;color:#c4cee2}
.badge.active{background:#123524;color:#8fe3b0}
.badge.pending{background:#3a2f10;color:#ffd479}
.sub-item dl{margin:10px 0 0;font-size:14px;line-height:1.7}
.sub-item dt{float:left;color:#7c8aa5;margin-right:8px}
.sub-item dd{margin:0;color:#e8ecf4}
.sub-item form{margin:0}
button.cancel{width:auto;margin-top:12px;padding:8px 16px;font-size:14px;
background:#3d1620;color:#ff9aa8;border:1px solid #7a2b3a}
button.cancel:hover:not(:disabled){background:#4d1b28}
.empty{color:#9aa7bf;font-size:15px;line-height:1.7;margin:18px 0}
/* 字段清除按钮：有值才显示（JS 控制 hidden），不占版面 */
.field{position:relative;flex:1;min-width:0}
.field input{padding-right:40px}
.clear-btn{position:absolute;right:4px;top:50%;transform:translateY(-50%);
width:32px;height:32px;margin:0;padding:0;border-radius:50%;
background:transparent;color:#9aa7bf;font-size:15px;line-height:1;
font-weight:400}
.clear-btn:hover{color:#c4cee2;background:#24314d}
.clear-btn[hidden],.clear-link[hidden],#cinema_clear[hidden]{display:none}
.label-row{display:flex;justify-content:space-between;align-items:center;
gap:10px}
.clear-link{width:auto;margin:0;padding:4px 8px;background:transparent;
color:#9aa7bf;font-size:13px;font-weight:400;white-space:nowrap}
.clear-link:hover:not(:disabled){background:transparent;color:#c4cee2}
#cinema_clear{margin-top:8px;padding:8px 14px;font-size:13px}
.notice{margin:0 0 14px;padding:12px;border-radius:10px;font-size:14px;
background:#123524;color:#8fe3b0;line-height:1.6}
.actions{display:flex;gap:10px;align-items:center;margin-top:12px}
.actions form{margin:0}
.actions button.cancel{margin-top:0}
.edit-link{display:inline-block;padding:8px 16px;border-radius:10px;
background:#24314d;color:#e8ecf4;font-size:14px;text-decoration:none}
.captcha-row{display:flex;gap:10px;align-items:center;margin-top:6px}
.captcha-row .q{flex:none;font-size:16px;font-weight:600;color:#e8ecf4;
background:#0f1626;border:1px solid #2c3a57;border-radius:10px;
padding:11px 14px;white-space:nowrap}
.captcha-row input{flex:1;min-width:0}
#onsale_hint{color:#8fe3b0}
table.admin{width:100%;border-collapse:collapse;font-size:13px;
margin:10px 0 4px}
table.admin th,table.admin td{text-align:left;padding:7px 8px;
border-bottom:1px solid #26314a;vertical-align:top;line-height:1.5}
table.admin th{color:#7c8aa5;font-weight:600;white-space:nowrap}
.stat-grid{display:flex;flex-wrap:wrap;gap:10px;margin:12px 0}
.stat-grid .stat{background:#0f1626;border:1px solid #2c3a57;
border-radius:12px;padding:12px 16px;min-width:88px;text-align:center}
.stat-grid .num{font-size:22px;font-weight:700}
.stat-grid .lbl{font-size:12px;color:#7c8aa5;margin-top:2px}
table.admin code{font-size:12px;color:#e8ecf4;word-break:break-all}
table.admin form{margin:0}
button.small{width:auto;margin-top:0;padding:6px 12px;font-size:13px}
.invite-form{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;
align-items:end;margin-top:14px}
.invite-form label{margin-top:0}
.invite-form button{margin-top:0;grid-column:1/-1}
@media (max-width:560px){.invite-form{grid-template-columns:1fr}}
"""


def render_page(config: WebConfig) -> str:
    cities = "".join(
        f'<option value="{cid}">{html.escape(name)}</option>'
        for name, cid in config.cities.items())
    presets = "".join(
        f'<option value="{html.escape(p["name"], quote=True)}">'
        f'{html.escape(p["name"])}</option>'
        for p in config.preset_cinemas)
    preset_block = f"""
<label>预置影院 <span class="opt">（选了就不用下面搜索）</span></label>
<select id="preset"><option value="">— 不用预置，自己搜 —</option>{presets}</select>
""" if presets else '<input type="hidden" id="preset" value="">'
    captcha_block = """
<label>验证码</label>
<div class="captcha-row"><span class="q" id="captcha_q">加载中…</span>
<input id="captcha_answer" inputmode="numeric" autocomplete="off"
 placeholder="请输入计算结果" required>
<button type="button" class="ghost" id="captcha_refresh">换一题</button></div>
""" if config.captcha_enabled else ""
    query_captcha_block = """
<label>验证码</label>
<div class="captcha-row"><span class="q" id="query_captcha_q">加载中…</span>
<input id="query_captcha_answer" inputmode="numeric" autocomplete="off"
 placeholder="请输入计算结果">
<button type="button" class="ghost" id="query_captcha_refresh">换一题</button></div>
""" if config.captcha_enabled else ""
    return f"""<!DOCTYPE html><html lang="zh-CN"><head>
{_head("Matinee · 影院场次提醒")}</head><body>
<main class="card">
<h1>Matinee</h1>
<p class="sub">影院场次提醒：选择影院与电影，再选指定日期或上映首日，
场次开放购票后第一时间邮件通知您。默认一次性订阅，也可选增量通知
持续接收新增场次；无需注册账号。</p>
<form id="f">
<label>邀请码</label>
<input id="invite" required autocomplete="off" placeholder="向管理员索取">
<label>通知邮箱</label>
<input id="email" type="email" required placeholder="you@example.com">
{preset_block}
<fieldset id="cinema_search">
<label>城市</label>
<div class="row"><select id="city">{cities}</select>
<div class="field"><input id="city_id" inputmode="numeric"
 placeholder="其他城市填猫眼城市id（可选）">
<button type="button" class="clear-btn" data-clear="city_id"
 aria-label="清除城市id" hidden>✕</button></div>
</div>
<label>影院关键词</label>
<div class="row"><div class="field"><input id="kw"
 placeholder="如：金逸影城示例店">
<button type="button" class="clear-btn" data-clear="kw"
 aria-label="清除影院关键词" hidden>✕</button></div>
<button type="button" class="ghost" id="search">搜影院</button></div>
<div class="result" id="cinemas"></div>
<button type="button" class="ghost" id="cinema_clear" hidden>
✕ 清除已选影院，重新搜索</button>
</fieldset>
<label>电影名</label>
<div class="field"><input id="movie" required autocomplete="off"
 placeholder="输入片名，从下拉列表里选（只含热映/即将上映）">
<button type="button" class="clear-btn" data-clear="movie"
 aria-label="清除电影名" hidden>✕</button></div>
<div class="hint" id="movie_hint"></div>
<div class="result" id="movies"></div>
<label>订阅方式</label>
<div class="result" id="mode_pick">
<label><input type="radio" name="mode" value="date" checked>
<span>指定日期<span class="addr">自己选日期范围</span></span></label>
<label><input type="radio" name="mode" value="release_day">
<span>上映首日<span class="addr">不用选日期，定档后自动监测上映首日场次</span></span></label>
</div>
<label id="preview_row" class="check-row" style="display:none">
<input type="checkbox" id="include_preview">
<span>含提前点映<span class="addr">上映日前两周内有点映场次开票也通知</span></span></label>
<div class="hint" id="mode_hint"></div>
<div class="row" id="date_row"><div><label>开始日期</label>
<div class="field"><input id="date" type="date" required>
<button type="button" class="clear-btn" data-clear="date"
 aria-label="清除开始日期" hidden>✕</button></div></div>
<div><label>结束日期 <span class="opt">可选，空=单日，最多 {config.max_date_range_days} 天</span></label>
<div class="field"><input id="date_to" type="date">
<button type="button" class="clear-btn" data-clear="date_to"
 aria-label="清除结束日期" hidden>✕</button></div></div></div>
<div class="hint" id="onsale_hint"></div>
<div class="row"><div><label>开场时间起 <span class="opt">可选</span></label>
<div class="field"><input id="time_from" type="time">
<button type="button" class="clear-btn" data-clear="time_from"
 aria-label="清除开场时间范围" hidden>✕</button></div></div>
<div><label>开场时间止 <span class="opt">可选</span></label>
<div class="field"><input id="time_to" type="time">
<button type="button" class="clear-btn" data-clear="time_to"
 aria-label="清除开场时间范围" hidden>✕</button></div></div></div>
<div class="hint" id="date_hint"></div>
<div class="row"><div><label>版本关键词 <span class="opt">可选，可下拉选也可自己填</span></label>
<div class="field"><input id="version" list="version_options"
 placeholder="先选电影" disabled>
<button type="button" class="clear-btn" data-clear="version"
 aria-label="清除版本关键词" hidden>✕</button></div>
<datalist id="version_options"></datalist></div>
<div><label>语言关键词 <span class="opt">可选，可下拉选也可自己填</span></label>
<div class="field"><input id="language" list="language_options"
 placeholder="先选电影" disabled>
<button type="button" class="clear-btn" data-clear="language"
 aria-label="清除语言关键词" hidden>✕</button></div>
<datalist id="language_options"></datalist></div></div>
<div class="hint" id="options_hint"></div>
<label class="label-row"><span>座位区域
<span class="opt">可选，只在通知里告诉你该区域座位情况，不作过滤</span></span>
<button type="button" class="clear-link" id="zone_clear" hidden>清除</button></label>
<select id="zone"><option value="">不限</option><option>中间区</option>
<option>后排中间区</option><option>前排区</option><option>后排区</option>
<option value="__custom__">自定义坐标…</option></select>
<input id="zone_custom" placeholder="如 G14:I23" style="display:none;margin-top:8px">
<label>通知方式</label>
<div class="result" id="notify_pick">
<label><input type="radio" name="notify_mode" value="once" checked>
<span>一次性<span class="addr">首批匹配场次开票通知后订阅结束</span></span></label>
<label><input type="radio" name="notify_mode" value="incremental">
<span>增量通知<span class="addr">分批放票时，之后新增的匹配场次继续通知，直到目标日期过完</span></span></label>
</div>
{captcha_block}
<button type="submit" id="submit">订阅场次提醒</button>
<div id="msg"></div>
<p class="hint">提交后我们将向您的邮箱发送验证邮件，点击链接确认后订阅生效；
验证邮件内附取消链接。时间范围按电影<b>开场时间</b>匹配。</p>
<p class="hint" id="remember_hint"></p>
</form>
<h2>查询我的订阅</h2>
<p class="sub">填写订阅时用的邮箱（邀请码用上方填写的），我们会发送
查询链接到该邮箱，点开即可查看全部订阅及状态。</p>
<label>邮箱</label>
<input id="query_email" type="email" placeholder="you@example.com">
{query_captcha_block}
<button type="button" id="query_btn">发送查询链接</button>
<div id="query_msg"></div>
<footer>Powered by <a href="https://github.com/jeblove/matinee" target="_blank" rel="noopener">Matinee</a> v{__version__}</footer></main>
<script>
const $=id=>document.getElementById(id);
const msg=(t,ok)=>{{const m=$('msg');m.textContent=t;m.className=ok?'ok':'err';}};
const esc=s=>String(s??'').replace(/[&<>"']/g,
  c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
// 清除按钮只在字段有值时显示；程序化改值后也要调一次同步显隐
function syncClearButtons(){{
  document.querySelectorAll('[data-clear]').forEach(b=>{{
    const el=$(b.dataset.clear);b.hidden=!(el&&el.value);}});
  $('zone_clear').hidden=!($('zone').value||$('zone_custom').value);
  $('cinema_clear').hidden=
    !document.querySelector('input[name=cinema]:checked');
}}
// 版本/语言可选值只来自真实数据，不放通用预设凑数：
// 该影院真实排片（scope=date/cinema）> 电影本身的版本（scope=none
// 或影院未定时）；语言无真实数据时只给最常见的原版/国语兜底。
const FALLBACK_LANGUAGES=['原版','国语'];
const fillOptions=(id,values)=>{{document.getElementById(id).innerHTML=
  [...new Set(values)].map(v=>`<option value="${{esc(v)}}">`).join('');}};
let pickedMovieName='',pickedMovieVersions=[],pickedMovieId='';
let pickedReleaseDate='',earliestCinemaDate='';
const currentMode=()=>
  document.querySelector('input[name=mode]:checked')?.value||'date';
// 上映首日模式隐藏日期选择（定档后服务端自动落到首日），
// 电影搜索包含待定档条目；切回指定日期恢复。
const syncMode=()=>{{
  const releaseDay=currentMode()==='release_day';
  $('date_row').style.display=releaseDay?'none':'';
  $('preview_row').style.display=releaseDay?'flex':'none';
  $('date').required=!releaseDay;
  $('mode_hint').textContent=releaseDay
    ?'上映首日订阅：电影未定档也可以订，定档且进入可订窗口后'
     +'自动监测上映首日当天的场次，开票即邮件通知。':'';
  $('movie').placeholder=releaseDay
    ?'输入片名，从下拉列表里选（含待定档）'
    :'输入片名，从下拉列表里选（只含热映/即将上映）';
}};
document.querySelectorAll('input[name=mode]').forEach(el=>
  el.addEventListener('change',()=>{{
    syncMode();
    // 模式变了，电影候选口径不同，触发一次重新搜索
    $('movie').dispatchEvent(new Event('input'));
  }}));
syncMode();
// 日期下限：max(今天, min(上映日, 该影院该片最早排片日))。
// 上映日前不可选，除非该影院已有提前点映排片（earliestCinemaDate
// 来自 /api/options 的 earliest_date）；未选电影/无上映日时只限今天。
const MAX_DAYS_AHEAD={config.max_days_ahead};
const dateStr=d=>d.getFullYear()+'-'+
  String(d.getMonth()+1).padStart(2,'0')+'-'+
  String(d.getDate()).padStart(2,'0');
const cnDate=s=>{{const p=s.split('-');
  return Number(p[1])+'月'+Number(p[2])+'日';}};
const updateDateLimits=()=>{{
  const today=dateStr(new Date());
  const maxDate=new Date();maxDate.setDate(maxDate.getDate()+MAX_DAYS_AHEAD);
  let min=today,reason='';
  if(pickedReleaseDate){{
    const floor=(earliestCinemaDate&&earliestCinemaDate<pickedReleaseDate)
      ?earliestCinemaDate:pickedReleaseDate;
    if(floor>min)min=floor;
    reason=(earliestCinemaDate&&earliestCinemaDate<pickedReleaseDate)
      ?'《'+pickedMovieName+'》'+cnDate(pickedReleaseDate)+
       '上映，该影院有提前点映，最早可选 '+min
      :(pickedReleaseDate>today
        ?'《'+pickedMovieName+'》'+cnDate(pickedReleaseDate)+
         '上映，最早可选 '+min
        :'《'+pickedMovieName+'》已上映，最早可选 '+min);
  }}
  $('date').min=min;
  $('date').max=dateStr(maxDate);
  $('date_to').min=$('date').value||min;
  $('date_to').max=dateStr(maxDate);
  if($('date_to').value&&$('date').value&&
     $('date_to').value<$('date').value)$('date_to').value='';
  let cleared='';
  if($('date').value&&$('date').value<min){{
    cleared='已清空早于最早可选日期的「'+$('date').value+'」；';
    $('date').value='';
  }}
  $('date_hint').textContent=cleared+reason;
  syncClearButtons();
}};
let optionsTimer=null,optionsSeq=0;
const applyFallbackOptions=()=>{{
  fillOptions('version_options',pickedMovieVersions);
  fillOptions('language_options',FALLBACK_LANGUAGES);
}};
const clearIfNotIn=(id,values,label,cleared,strict=false)=>{{
  const v=$(id).value.trim();
  if(v&&(strict||values.length)&&
     !values.some(x=>x.toLowerCase()===v.toLowerCase())){{
    $(id).value='';cleared.push(label+'「'+v+'」');syncClearButtons();
  }}
}};
// 未选定电影前版本/语言禁用；选定后启用。电影+影院齐备即按真实
// 排片限定可选值（日期可空：目标日有排片用目标日，否则聚合该
// 影院该片其他已放票日期）；仍可手填。
const refreshOptions=()=>{{
  // 禁用/启用即时生效，不等防抖
  const movieNow=$('movie').value.trim();
  $('version').disabled=!movieNow;
  $('language').disabled=!movieNow;
  $('version').placeholder=movieNow?'如 IMAX':'先选电影';
  $('language').placeholder=movieNow?'如 原版':'先选电影';
  clearTimeout(optionsTimer);
  optionsTimer=setTimeout(async()=>{{
    const invite=$('invite').value.trim();
    const preset=$('preset').value;
    const picked=document.querySelector('input[name=cinema]:checked');
    const movie=$('movie').value.trim();
    const date=$('date').value;
    const enabled=!!movie;
    $('version').disabled=!enabled;
    $('language').disabled=!enabled;
    $('version').placeholder=enabled?'如 IMAX':'先选电影';
    $('language').placeholder=enabled?'如 原版':'先选电影';
    if(!enabled){{
      optionsSeq++;earliestCinemaDate='';updateDateLimits();
      fillOptions('version_options',[]);
      fillOptions('language_options',[]);
      $('options_hint').textContent='';
      $('onsale_hint').textContent='';syncClearButtons();return;
    }}
    if(!invite||(!preset&&!picked)){{
      optionsSeq++;earliestCinemaDate='';updateDateLimits();
      $('onsale_hint').textContent='';
      applyFallbackOptions();
      const cleared=[];
      clearIfNotIn('version',pickedMovieVersions,'版本',cleared);
      clearIfNotIn('language',FALLBACK_LANGUAGES,'语言',cleared);
      $('options_hint').textContent=(!preset&&!picked)
        ?'选好影院后，版本/语言将按该影院真实排片限定。'
        :'填好邀请码后，版本/语言将按该影院真实排片限定。';
      return;
    }}
    const seq=++optionsSeq;
    try{{
      const params=new URLSearchParams({{invite_code:invite,
        preset_cinema:preset,cinema_id:picked?picked.value:'',
        movie:movie,date:date}});
      const r=await fetch('/api/options?'+params);
      const d=await r.json();
      if(seq!==optionsSeq)return;
      if(!r.ok)throw new Error(d.error||'排片查询失败');
      earliestCinemaDate=d.earliest_date||'';
      updateDateLimits();
      const scope=d.scope||(d.has_showtimes?'date':'none');
      // 已开售提示：只在目标日确有排片时显示，不误导
      $('onsale_hint').textContent=(scope==='date'&&date)
        ?'该日已有场次在售，订阅激活后将立即通知您。':'';
      if(scope==='date'||scope==='cinema'){{
        fillOptions('version_options',d.versions||[]);
        fillOptions('language_options',d.languages||[]);
        const cleared=[];
        clearIfNotIn('version',d.versions||[],'版本',cleared,true);
        clearIfNotIn('language',d.languages||[],'语言',cleared,true);
        $('options_hint').textContent=(scope==='date'
          ?'该影院该日已有排片，版本/语言可选值已按真实排片限定'
          :'该日尚未放票，版本/语言可选值已按该影院该片已放票'+
           '日期的真实排片限定')+'（仍可手填）'+(cleared.length
            ?'；已清空不在真实排片中的'+cleared.join('、'):'')+'。';
      }}else{{
        applyFallbackOptions();
        const cleared=[];
        clearIfNotIn('version',pickedMovieVersions,'版本',cleared);
        clearIfNotIn('language',FALLBACK_LANGUAGES,'语言',cleared);
        $('options_hint').textContent='该影院暂无《'+movie+
          '》任何排片，版本暂按电影版本、语言暂按原版/国语提供'+
          '选项，放票后以实际排片为准。';
      }}
    }}catch(e){{
      if(seq!==optionsSeq)return;
      earliestCinemaDate='';updateDateLimits();
      $('onsale_hint').textContent='';
      applyFallbackOptions();
      $('options_hint').textContent=
        '真实排片查询失败，暂按电影版本与原版/国语提供选项。';
    }}
  }},300);
}};
const syncPreset=()=>{{
  const usePreset=!!$('preset').value;
  $('cinema_search').disabled=usePreset;
  if(usePreset)$('cinemas').innerHTML='';
  syncClearButtons();
  refreshOptions();
}};
$('preset').addEventListener('change',syncPreset);
syncPreset();
updateDateLimits();
$('invite').addEventListener('input',refreshOptions);
$('date').addEventListener('change',()=>{{updateDateLimits();
  refreshOptions();}});
$('cinemas').addEventListener('change',refreshOptions);
let movieTimer=null,movieSeq=0;
$('movie').addEventListener('input',()=>{{
  clearTimeout(movieTimer);
  const kw=$('movie').value.trim();
  if(kw!==pickedMovieName){{
    pickedMovieName='';pickedMovieVersions=[];pickedMovieId='';
    pickedReleaseDate='';earliestCinemaDate='';
    applyFallbackOptions();updateDateLimits();
  }}
  refreshOptions();
  if(kw.length<2){{$('movies').innerHTML='';$('movie_hint').textContent='';return;}}
  if(!$('invite').value.trim()){{
    $('movies').innerHTML='';
    $('movie_hint').textContent='先填邀请码，才能搜索电影并从下拉列表里选';
    return;
  }}
  $('movie_hint').textContent='搜索中…';
  movieTimer=setTimeout(async()=>{{
    const seq=++movieSeq;
    try{{
      const city=$('city_id').value.trim()||$('city').value;
      const r=await fetch('/api/movies?invite_code='+
        encodeURIComponent($('invite').value.trim())+'&city_id='+
        encodeURIComponent(city)+'&kw='+encodeURIComponent(kw)+
        '&mode='+encodeURIComponent(currentMode()));
      const d=await r.json();
      if(seq!==movieSeq)return;
      if(!r.ok)throw new Error(d.error||'电影搜索失败');
      if(!d.movies.length){{
        $('movies').innerHTML='';
        $('movie_hint').textContent=
          '没找到正在热映/即将上映的同名电影，换个关键词试试';
        return;
      }}
      $('movie_hint').textContent='点选一部电影：';
      $('movies').innerHTML=d.movies.map((m,i)=>
        `<label><input type="radio" name="movie_pick" value="${{i}}">
          <span>${{esc(m.name)}}
          <span class="addr">${{esc(m.status_label||'')}}
          ${{m.release_date?'· '+esc(m.release_date)+' 上映':'· 待定档'}}
          ${{(m.versions||[]).length?'· '+esc(m.versions.join(' / ')):''}}
          </span></span></label>`).join('');
      document.querySelectorAll('input[name=movie_pick]').forEach(el=>{{
        el.onchange=()=>{{
          const m=d.movies[Number(el.value)];
          $('movie').value=m.name;
          pickedMovieName=m.name;
          pickedMovieId=m.id||'';
          pickedMovieVersions=m.versions||[];
          pickedReleaseDate=m.release_date||'';
          earliestCinemaDate='';
          applyFallbackOptions();
          updateDateLimits();
          $('movies').innerHTML='';
          $('movie_hint').textContent='已选《'+m.name+'》'+
            ((m.versions||[]).length
              ?'，该片版本已加入版本关键词下拉：'+m.versions.join(' / ')
              :'');
          syncClearButtons();
          refreshOptions();
        }};
      }});
    }}catch(e){{
      if(seq===movieSeq)$('movie_hint').textContent=e.message+
        (currentMode()==='release_day'
          ?'。上映首日订阅依赖电影搜索跟踪定档，请稍后再试'
          :'。可手动输入完整片名继续订阅（指定日期模式）');
    }}
  }},400);
}});
$('zone').onchange=()=>{{$('zone_custom').style.display=
  $('zone').value==='__custom__'?'block':'none';syncClearButtons();}};
// ---- 清除按钮 ----
document.addEventListener('input',syncClearButtons);
document.addEventListener('change',syncClearButtons);
const clearMovie=()=>{{
  clearTimeout(movieTimer);movieSeq++;
  $('movie').value='';pickedMovieName='';pickedMovieVersions=[];
  pickedMovieId='';pickedReleaseDate='';earliestCinemaDate='';
  $('movies').innerHTML='';$('movie_hint').textContent='';
  $('version').value='';$('language').value='';
  fillOptions('version_options',[]);fillOptions('language_options',[]);
  $('options_hint').textContent='';
  updateDateLimits();refreshOptions();syncClearButtons();
  $('movie').focus();
}};
document.querySelectorAll('[data-clear]').forEach(b=>{{
  b.onclick=()=>{{
    const id=b.dataset.clear;
    if(id==='movie')return clearMovie();
    if(id==='time_from'||id==='time_to'){{
      // 开场时间范围起止一起清
      $('time_from').value='';$('time_to').value='';
    }}else if(id==='date'){{
      $('date').value='';refreshOptions();
    }}else{{
      $(id).value='';$(id).focus();
    }}
    syncClearButtons();
  }};
}});
$('zone_clear').onclick=()=>{{
  $('zone').value='';$('zone_custom').value='';
  $('zone_custom').style.display='none';syncClearButtons();
}};
$('cinema_clear').onclick=()=>{{
  document.querySelectorAll('input[name=cinema]')
    .forEach(r=>{{r.checked=false;}});
  $('cinemas').innerHTML='';
  syncClearButtons();refreshOptions();$('kw').focus();
}};
syncClearButtons();
$('search').onclick=async()=>{{
  const kw=$('kw').value.trim();
  if(!$('invite').value.trim())return msg('先填邀请码',false);
  if(kw.length<2)return msg('影院关键词至少 2 个字',false);
  $('search').disabled=true;msg('搜索中…',true);
  try{{
    const city=$('city_id').value.trim()||$('city').value;
    const r=await fetch('/api/search?invite_code='+
      encodeURIComponent($('invite').value.trim())+'&city_id='+
      encodeURIComponent(city)+'&kw='+encodeURIComponent(kw));
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'搜索失败');
    if(!d.cinemas.length){{$('cinemas').innerHTML='';syncClearButtons();return msg('没搜到，换个关键词或城市试试',false);}}
    $('cinemas').innerHTML=d.cinemas.map((c,i)=>
      `<label><input type="radio" name="cinema" value="${{c.id}}"
        data-name="${{c.name.replace(/"/g,'&quot;')}}" ${{i===0?'checked':''}}>
        <span>${{c.name}}<span class="addr">${{c.addr||''}}</span></span></label>`).join('');
    msg('选好影院后填下面信息提交',true);
    syncClearButtons();
    refreshOptions();
  }}catch(e){{msg(e.message+
    '。影院搜索暂时不可用时，预置影院仍可直接选择订阅',false);}}
  $('search').disabled=false;
}};
// ---- 算术验证码（一次性，提交后无论成败都换一题）----
const CAPTCHA_ENABLED={str(config.captcha_enabled).lower()};
const captchas={{}};
async function loadCaptcha(prefix){{
  if(!CAPTCHA_ENABLED)return;
  try{{
    const r=await fetch('/api/captcha');
    const d=await r.json();
    if(!r.ok||!d.enabled)throw new Error(d.error||'验证码加载失败');
    captchas[prefix]=d.id;
    $(prefix+'_q').textContent=d.question;
    $(prefix+'_answer').value='';
  }}catch(e){{$(prefix+'_q').textContent='加载失败，点换一题';}}
}}
if(CAPTCHA_ENABLED){{
  loadCaptcha('captcha');loadCaptcha('query_captcha');
  $('captcha_refresh').onclick=()=>loadCaptcha('captcha');
  $('query_captcha_refresh').onclick=()=>loadCaptcha('query_captcha');
}}
// 记住上次选择：订阅成功后把邀请码/邮箱/影院/方式/时间/版本等
// 存本机浏览器 localStorage，下次打开自动填（不存电影/日期/验证码，
// 不上传服务端）。一键再订参数优先于记住的值（其 IIFE 在后面执行）。
const REMEMBER_KEY='matinee-remember-v1';
function rememberForm(){{
  try{{
    const picked=document.querySelector('input[name=cinema]:checked');
    localStorage.setItem(REMEMBER_KEY,JSON.stringify({{
      invite:$('invite').value.trim(),email:$('email').value.trim(),
      preset:$('preset').value,city:$('city').value,
      city_id:$('city_id').value.trim(),
      cinema_id:picked?picked.value:'',
      cinema_name:picked?picked.dataset.name:'',
      mode:currentMode(),
      include_preview:$('include_preview').checked,
      notify_mode:document.querySelector(
        'input[name=notify_mode]:checked')?.value||'once',
      time_from:$('time_from').value,time_to:$('time_to').value,
      version:$('version').value.trim(),
      language:$('language').value.trim(),
      zone:$('zone').value,zone_custom:$('zone_custom').value.trim()}}));
  }}catch(e){{/* localStorage 不可用则静默跳过 */}}
}}
(()=>{{
  let saved=null;
  try{{saved=JSON.parse(localStorage.getItem(REMEMBER_KEY)||'null');}}
  catch(e){{saved=null;}}
  if(!saved||typeof saved!=='object')return;
  if(saved.invite)$('invite').value=saved.invite;
  if(saved.email){{$('email').value=saved.email;
    $('query_email').value=saved.email;}}
  if(saved.city&&[...$('city').options].some(o=>o.value===saved.city))
    $('city').value=saved.city;
  if(saved.city_id)$('city_id').value=saved.city_id;
  const preset=$('preset');
  if(saved.preset&&preset&&
     [...preset.options].some(o=>o.value===saved.preset)){{
    preset.value=saved.preset;
    preset.dispatchEvent(new Event('change'));
  }}else if(saved.cinema_id&&saved.cinema_name){{
    $('cinemas').innerHTML=
      `<label><input type="radio" name="cinema" value="${{esc(saved.cinema_id)}}"
        data-name="${{esc(saved.cinema_name)}}" checked>
        <span>${{esc(saved.cinema_name)}}</span></label>`;
  }}
  if(saved.mode==='release_day'){{
    document.querySelector('input[name=mode][value=release_day]').checked=true;
    syncMode();
  }}
  if(saved.include_preview)$('include_preview').checked=true;
  if(saved.notify_mode==='incremental')
    document.querySelector(
      'input[name=notify_mode][value=incremental]').checked=true;
  for(const id of ['time_from','time_to'])
    if(saved[id])$(id).value=saved[id];
  if(saved.version)$('version').value=saved.version;
  if(saved.language)$('language').value=saved.language;
  if(saved.zone&&[...$('zone').options].some(o=>o.value===saved.zone)){{
    $('zone').value=saved.zone;
    if(saved.zone==='__custom__'){{
      $('zone_custom').style.display='block';
      $('zone_custom').value=saved.zone_custom||'';
    }}
  }}
  $('remember_hint').innerHTML=
    '已填入上次订阅的邀请码/邮箱/影院等（只存本机浏览器）。'+
    '<button type="button" class="clear-link" id="remember_clear">'+
    '清除记住的信息</button>';
  $('remember_clear').onclick=()=>{{
    try{{localStorage.removeItem(REMEMBER_KEY);}}catch(e){{}}
    $('remember_hint').textContent='已清除，下次打开不再自动填入。';
  }};
  syncClearButtons();
}})();
// 一键再订预填：通知邮件/查询页链接带参数进来，预填影院/电影/
// 方式/版本等条件，邀请码、邮箱、日期仍由用户填。
(()=>{{
  const q=new URLSearchParams(location.search);
  if(!q.get('movie_title')&&!q.get('cinema_name'))return;
  const preset=$('preset');
  if(preset&&[...preset.options].some(o=>o.value===q.get('cinema_name'))){{
    preset.value=q.get('cinema_name');
    preset.dispatchEvent(new Event('change'));
  }}else if(q.get('cinema_id')){{
    $('cinemas').innerHTML=
      `<label><input type="radio" name="cinema" value="${{esc(q.get('cinema_id'))}}"
        data-name="${{esc(q.get('cinema_name')||'')}}" checked>
        <span>${{esc(q.get('cinema_name')||'')}}</span></label>`;
  }}
  if(q.get('movie_title'))$('movie').value=q.get('movie_title');
  if(q.get('mode')==='release_day'){{
    document.querySelector('input[name=mode][value=release_day]').checked=true;
    syncMode();
  }}
  if(q.get('include_preview'))$('include_preview').checked=true;
  if(q.get('notify_mode')==='incremental')
    document.querySelector(
      'input[name=notify_mode][value=incremental]').checked=true;
  for(const id of ['time_from','time_to'])
    if(q.get(id))$(id).value=q.get(id);
  if(q.get('version_keywords')){{
    $('version').disabled=false;
    $('version').value=q.get('version_keywords');}}
  if(q.get('language_keywords')){{
    $('language').disabled=false;
    $('language').value=q.get('language_keywords');}}
  const zone=q.get('seat_zone');
  if(zone){{
    if([...$('zone').options].some(o=>o.value===zone))$('zone').value=zone;
    else{{$('zone').value='__custom__';
      $('zone_custom').style.display='block';
      $('zone_custom').value=zone;}}
  }}
  msg('已按上次订阅预填，填邀请码和邮箱'
    +(currentMode()==='release_day'?'':'、选日期')+'即可提交',true);
  syncClearButtons();
}})();
$('f').onsubmit=async(e)=>{{
  e.preventDefault();
  const picked=document.querySelector('input[name=cinema]:checked');
  const zone=$('zone').value==='__custom__'?$('zone_custom').value.trim():$('zone').value;
  const body={{
    invite_code:$('invite').value.trim(),email:$('email').value.trim(),
    preset_cinema:$('preset').value,
    cinema_id:picked?picked.value:'',cinema_name:picked?picked.dataset.name:'',
    city_id:$('city_id').value.trim()||$('city').value,
    movie_title:$('movie').value.trim(),movie_id:pickedMovieId,
    mode:currentMode(),include_preview:$('include_preview').checked?'1':'',
    notify_mode:document.querySelector(
      'input[name=notify_mode]:checked')?.value||'once',
    date:$('date').value,
    date_to:$('date_to').value,
    time_from:$('time_from').value,time_to:$('time_to').value,
    version_keywords:$('version').value.trim(),
    language_keywords:$('language').value.trim(),seat_zone:zone,
    captcha_id:captchas.captcha||'',
    captcha_answer:CAPTCHA_ENABLED?$('captcha_answer').value.trim():''}};
  $('submit').disabled=true;
  try{{
    const r=await fetch('/api/subscribe',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},body:JSON.stringify(body)}});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'提交失败');
    rememberForm();
    msg('✅ '+d.message+'（'+d.target+'）',true);
  }}catch(err){{msg(err.message,false);}}
  $('submit').disabled=false;
  loadCaptcha('captcha');
}};
$('query_btn').onclick=async()=>{{
  const qmsg=(t,ok)=>{{const m=$('query_msg');
    m.textContent=t;m.className=ok?'ok':'err';}};
  if(!$('invite').value.trim())return qmsg('先填上方邀请码',false);
  const email=$('query_email').value.trim();
  if(!email)return qmsg('请填写邮箱',false);
  $('query_btn').disabled=true;
  try{{
    const r=await fetch('/api/query',{{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{invite_code:$('invite').value.trim(),
        email:email,captcha_id:captchas.query_captcha||'',
        captcha_answer:CAPTCHA_ENABLED
          ?$('query_captcha_answer').value.trim():''}})}});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'提交失败');
    qmsg('✅ '+d.message,true);
  }}catch(err){{qmsg(err.message,false);}}
  $('query_btn').disabled=false;
  loadCaptcha('query_captcha');
}};
</script></body></html>"""
