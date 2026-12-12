from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import ConfigError, load_config
from .http_client import HttpClient
from .notifiers import NotificationEvent, build_notifiers, dispatch
from .providers import available_providers, get_provider
from .watcher import Watcher


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="matinee", description="Matinee")
    parser.add_argument("-c", "--config", default="config.json", help="配置文件路径")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="常驻盯盘（部署到服务器用这个）")
    p_check = sub.add_parser("check", help="只查一轮就退出（测试/配合 cron）")
    p_check.add_argument("--dry-run", action="store_true", help="不发送通知、不写状态去重以外的副作用")
    p_check.add_argument("--watch", help="只查指定的 watch id")
    sub.add_parser("validate", help="校验配置文件")
    sub.add_parser("providers", help="列出已接入的影院 provider")
    sub.add_parser("test-notify", help="给所有通知渠道发一条测试通知")
    p_probe = sub.add_parser("probe", help="直连某 provider 拉某影院未来 N 天全部场次（调试新影院用）")
    p_probe.add_argument("provider")
    p_probe.add_argument("cinema_id")
    p_probe.add_argument("--days", type=int, default=7)
    p_probe.add_argument("--cinema-name", default="")
    p_search = sub.add_parser("search", help="在支持搜索的 provider（如 maoyan）里按名找影院 id")
    p_search.add_argument("provider")
    p_search.add_argument("keyword")
    p_search.add_argument("--city-id", required=True, help="平台城市 id，如猫眼广州=20")
    # ---- 网页订阅版（多用户，与个人版并存）----
    web_cmds = {}
    for name, help_text in (
            ("web", "启动网页订阅版服务（表单+合并盯盘+邮件通知）"),
            ("web-validate", "校验 web.json 配置"),
            ("web-check-once", "网页版只跑一轮合并盯盘就退出（测试/cron）"),
            ("web-subs", "列出网页版订阅"),
            ("web-cancel", "手动取消一个网页版订阅"),
            ("web-invites", "列出邀请码（DB 一人一码 + 配置文件主码）"),
            ("web-invite-create", "新建邀请码（一人一码）"),
            ("web-invite-revoke", "吊销邀请码"),
            ("web-invite-restore", "恢复已吊销的邀请码")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", dest="web_config", default="web.json",
                       help="web 配置文件路径（默认 web.json）")
        web_cmds[name] = p
    web_cmds["web-subs"].add_argument(
        "--status", default="",
        help="只看某状态：pending/active/done/cancelled/expired")
    web_cmds["web-cancel"].add_argument("subscription_id")
    web_cmds["web-invite-create"].add_argument(
        "--label", default="", help="备注，如用户姓名")
    web_cmds["web-invite-create"].add_argument(
        "--max-uses", type=int, default=None,
        help="最大使用次数（订阅成功提交计数），不填=不限")
    web_cmds["web-invite-create"].add_argument(
        "--days", type=int, default=None,
        help="有效天数，不填=不过期")
    web_cmds["web-invite-revoke"].add_argument("code")
    web_cmds["web-invite-restore"].add_argument("code")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")

    if args.cmd.startswith("web"):
        return _web_command(args)

    if args.cmd == "providers":
        plugin_dirs = []
        try:
            plugin_dirs = load_config(args.config).plugin_dirs
        except ConfigError:
            pass
        for name, (cls, source) in available_providers(plugin_dirs).items():
            print(f"{name}\t{cls.display_name}\t[{source}]")
        return 0

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2

    if args.cmd == "validate":
        print(f"配置 OK：{len(config.watches)} 个 watch，"
              f"{len(config.notifiers)} 个通知渠道")
        for w in config.watches:
            sources = " + ".join(
                f"{src.provider}/{src.cinema_id}"
                f"（{src.label or src.cinema_name or src.provider}）"
                for src in w.sources)
            print(f"  - {w.id}: {w.cinema_name} 《{w.movie.title}》"
                  f"{w.start:%Y-%m-%d %H:%M} ~ {w.end:%Y-%m-%d %H:%M}（按开场时间）")
            print(f"      数据源[{w.trigger_policy}]: {sources}"
                  f"{' 版本=' + '/'.join(w.version_keywords) if w.version_keywords else ''}"
                  f"{' 语言=' + '/'.join(w.language_keywords) if w.language_keywords else ''}"
                  f"{' 低余票提醒开' if w.seat_alert_enabled else ''}"
                  f"{' 目标区域=' + w.seat_zone.label if w.seat_zone else ''}")
        return 0

    if args.cmd == "test-notify":
        tz = ZoneInfo(config.timezone)
        watch = config.watches[0]
        event = NotificationEvent(watch=watch, showtimes=[],
                                  checked_at=datetime.now(tz),
                                  event_type="test")
        errors = dispatch(build_notifiers(config.notifiers), event)
        print("测试通知已发送" if not errors else f"失败: {errors}")
        return 1 if errors else 0

    if args.cmd == "probe":
        from .config import MovieFilter, Watch
        tz = ZoneInfo(config.timezone)
        now = datetime.now(tz)
        watch = Watch(id="probe", provider=args.provider, cinema_id=args.cinema_id,
                      cinema_name=args.cinema_name,
                      movie=MovieFilter(title=""), start=now,
                      end=now + timedelta(days=args.days))
        http = HttpClient(timeout=config.http_timeout_seconds,
                          user_agent=config.user_agent)
        showtimes = get_provider(args.provider, http, tz, config.plugin_dirs).fetch_showtimes(watch)
        for s in sorted(showtimes, key=lambda x: x.start_time):
            print(s.describe(), f"[{s.cinema_name}]")
        print(f"共 {len(showtimes)} 场")
        return 0

    if args.cmd == "search":
        tz = ZoneInfo(config.timezone)
        http = HttpClient(timeout=config.http_timeout_seconds,
                          user_agent=config.user_agent)
        provider = get_provider(args.provider, http, tz, config.plugin_dirs)
        search = getattr(provider, "search_cinemas", None)
        if search is None:
            print(f"provider {args.provider} 不支持按名搜索影院", file=sys.stderr)
            return 2
        results = search(args.keyword, args.city_id)
        for r in results:
            print(f"{r.get('id')}\t{r.get('nm')}\t{r.get('addr', '')}")
        print(f"共 {len(results)} 家")
        return 0

    watcher = Watcher(config, dry_run=getattr(args, "dry_run", False))
    if args.cmd == "check":
        watches = [w for w in config.watches if w.enabled
                   and (not args.watch or w.id == args.watch)]
        if not watches:
            print("没有匹配的 enabled watch", file=sys.stderr)
            return 2
        exit_code = 0
        for w in watches:
            result = watcher.check_once(w)
            if result.error:
                exit_code = 1
        return exit_code

    try:
        watcher.run_forever()
    except KeyboardInterrupt:
        print("已停止")
    return 0


def _web_command(args) -> int:
    """网页订阅版子命令，与个人版 config.json 互不影响。"""
    from .web.config import WebConfigError, load_web_config
    try:
        config = load_web_config(args.web_config)
    except WebConfigError as e:
        print(f"web 配置错误: {e}", file=sys.stderr)
        return 2

    if args.cmd == "web-validate":
        if config.mail_provider == "resend":
            mode = (f"Resend API 发信（发件人 {config.mail_sender}，"
                    f"回退 SMTP {'开' if config.mail_fallback_smtp and config.smtp.configured else '关'}）")
        elif config.smtp.configured:
            mode = "SMTP 发信"
        else:
            mode = "开发模式（邮件写 outbox，不真发）"
        print(f"web 配置 OK：邀请码 {len(config.invite_codes)} 个，"
              f"监听 {config.host}:{config.port}，对外地址 "
              f"{config.public_base_url}，轮询 "
              f"{config.poll_interval_seconds} 秒，{mode}，"
              f"预置影院 {len(config.preset_cinemas)} 家，"
              f"数据库 {config.database}")
        return 0

    from .web.server import build_service, serve
    if args.cmd == "web":
        serve(config)
        return 0

    service = build_service(config)
    if args.cmd == "web-check-once":
        stats = service.check_once()
        print(f"一轮完成：活跃订阅 {stats['active']}，查数据源 "
              f"{stats['sources_fetched']} 个，通知完成 "
              f"{stats['notified']} 个，邮件失败 {stats['mail_errors']}，"
              f"数据源失败 {stats['source_errors']}，清理未验证 "
              f"{stats['deleted_pending']}，过期 {stats['expired_active']}")
        return 1 if stats["mail_errors"] else 0
    if args.cmd == "web-subs":
        subs = service.store.list(args.status)
        if not subs:
            print("没有订阅" + (f"（状态 {args.status}）" if args.status else ""))
            return 0
        for s in subs:
            print(f"{s.id}\t{s.status}\t{s.email}\t{s.describe()}"
                  f"\t创建 {s.created_at[:19]}")
        print(f"共 {len(subs)} 个")
        return 0
    if args.cmd == "web-cancel":
        sub = service.store.get(args.subscription_id)
        if sub is None:
            print(f"订阅不存在: {args.subscription_id}", file=sys.stderr)
            return 2
        if sub.status in ("pending", "active"):
            service.store.update(sub.id, status="cancelled")
            print(f"已取消 {sub.id}（{sub.email} {sub.describe()}）")
        else:
            print(f"订阅已是 {sub.status} 状态，无需取消")
        return 0
    if args.cmd.startswith("web-invite"):
        from .web.service import WebError
        try:
            if args.cmd == "web-invites":
                now = service.now()
                for code in config.invite_codes:
                    print(f"{code}\t配置文件主码，不限量\t用量 —"
                          f"\t不过期\t有效\t最后使用 —")
                invites = service.store.list_invites()
                for inv in invites:
                    print(f"{inv.code}\t{inv.label or '—'}"
                          f"\t用量 {inv.usage_label}"
                          f"\t过期 {inv.expires_at[:10] or '不过期'}"
                          f"\t{inv.status_label(now)}"
                          f"\t最后使用 {inv.last_used_at[:19] or '—'}"
                          f"\t创建 {inv.created_at[:19]}")
                print(f"共 {len(config.invite_codes)} 个主码 + "
                      f"{len(invites)} 个邀请码")
                return 0
            if args.cmd == "web-invite-create":
                inv = service.create_invite_code(
                    label=args.label, max_uses=args.max_uses,
                    days=args.days)
                print(f"邀请码已创建：{inv.code}")
                print(f"  备注：{inv.label or '—'}，"
                      f"最大次数：{inv.max_uses or '不限'}，"
                      f"过期：{inv.expires_at[:10] or '不过期'}")
                return 0
            revoked = args.cmd == "web-invite-revoke"
            inv = service.set_invite_revoked(args.code, revoked)
            print(f"邀请码{inv.code} 已{'吊销' if revoked else '恢复'}"
                  f"（备注 {inv.label or '—'}，用量 {inv.usage_label}）")
            return 0
        except WebError as e:
            print(str(e), file=sys.stderr)
            return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
