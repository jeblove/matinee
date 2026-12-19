"""订阅业务逻辑：创建（邀请码+限流）/ 邮箱验证 / 取消 / 合并盯盘。

合并盯盘：相同数据源（provider+影院 id+选项）的活跃订阅共用一次
fetch_showtimes 查询；各订阅再按自己的电影/日期/开场时间范围/
版本/语言过滤（复用个人版 matching），双线订阅跨源合并去重
（复用 merging）。座位区域只对将要通知的订阅做 enrichment，
语义与个人版一致：只携带信息，绝不作过滤/触发条件。
通知方式：once 一次性（首次匹配到可购场次 -> 发通知邮件 ->
订阅 done 自动结束）；incremental 增量（只通知未通知过的新增
匹配场次，订阅保持 active 直到目标日期过完或用户取消，适合
影院分批放票）。邮件发送失败则保持 active，下一轮重试。
上映首日订阅定档/改档/撤档时另发一封告知邮件，不等开票。
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
from urllib.parse import urlencode
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from ..config import MovieFilter, Source, Watch
from ..http_client import HttpClient
from ..matching import normalize, showtime_matches
from ..merging import canonical_key, merge_showtimes
from ..models import Showtime, ShowtimeStatus
from ..providers import get_provider
from ..seat_zone import parse_seat_zone, summarize_zone
from .config import MAOYAN_CITY_TAOPIAOPIAO, WebConfig
from .mailer import Mailer, MailError
from .store import (InviteCode, Subscription, SubscriptionStore,
                    hash_token)

log = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class WebError(ValueError):
    """面向用户的错误，带 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _split_keywords(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [k for k in re.split(r"[\s,，、/]+", str(value or "")) if k]


class SubscriptionService:
    def __init__(self, config: WebConfig, store: SubscriptionStore,
                 mailer: Mailer,
                 provider_factory: Callable[[str], Any] | None = None,
                 now_fn: Callable[[], datetime] | None = None):
        self.config = config
        self.store = store
        self.mailer = mailer
        self.tz = config.tz
        self._now_fn = now_fn or (lambda: datetime.now(self.tz))
        self._provider_factory = provider_factory
        self._providers: dict[str, Any] = {}
        self._http = HttpClient(timeout=config.http_timeout_seconds,
                                user_agent=config.user_agent)
        # 即时检查线程与轮询可能同时命中同一订阅：发通知+标 done
        # 在锁内做并复查状态，防重复发信
        self._notify_lock = threading.Lock()
        self._immediate_threads: list[threading.Thread] = []
        # 已放票边界：(数据源key, 片名) -> 该源该片已放到的最晚日期，
        # 每轮查询顺带更新，供自适应轮询算「目标日期离边界多远」
        self._horizons: dict[tuple[str, str], date] = {}
        # 上映首日定档查询节流：猫眼电影 id（无 id 时片名）-> 上次
        # 查询时间。定档通常提前数月公布，不必每轮盯盘都查猫眼搜索
        self._release_checked: dict[str, datetime] = {}
        # 豆瓣即将上映页缓存（猫眼搜索挂时的定档兜底）：(时刻, 行列表)
        self._douban_coming_cache: tuple[datetime, list] | None = None

    def now(self) -> datetime:
        return self._now_fn()

    def _provider(self, name: str):
        if name not in self._providers:
            if self._provider_factory is not None:
                self._providers[name] = self._provider_factory(name)
            else:
                self._providers[name] = get_provider(
                    name, self._http, self.tz, self.config.plugin_dirs)
        return self._providers[name]

    # 猫眼搜索类接口（影院/电影搜索、排片选项、定档跟踪）的健康
    # 记录与场次数据源共用 source_health 与告警阈值：这类接口
    # 失效不会让已有订阅立刻报错（片名校验 fail-open、定档保持
    # 原状态重试），不记录就没人知道。注意只在有人搜索/有上映
    # 首日订阅跟踪时才有调用，无调用时不会主动探活。
    _MAOYAN_API_SOURCE = {"provider": "maoyan",
                          "cinema_id": "search-api",
                          "label": "猫眼搜索/排片接口",
                          "cinema_name": "", "provider_options": {}}

    def _record_maoyan_api(self, *, ok: bool, error: str = "") -> None:
        self._record_source_result(
            self._MAOYAN_API_SOURCE, ok=ok, error=error)

    # ---- 影院搜索（猫眼）----
    def search_cinemas(self, invite_code: str, city_id: Any,
                       keyword: str) -> list[dict]:
        self._check_invite(invite_code)
        keyword = (keyword or "").strip()
        if len(keyword) < 2:
            raise WebError("影院关键词至少 2 个字")
        try:
            city_id = int(city_id)
        except (TypeError, ValueError):
            raise WebError("请选择城市（或填猫眼城市 id）") from None
        provider = self._provider("maoyan")
        search = getattr(provider, "search_cinemas", None)
        if search is None:
            raise WebError("猫眼 provider 不支持搜索", 500)
        try:
            results = search(keyword, city_id)
        except Exception as e:  # noqa: BLE001
            self._record_maoyan_api(ok=False, error=str(e))
            fallback = self._search_cinemas_fallback(keyword, city_id)
            if fallback is not None:
                return fallback
            raise WebError(f"影院搜索失败: {e}", 502) from e
        self._record_maoyan_api(ok=True)
        return [{"id": str(r.get("id")), "name": r.get("nm") or "",
                 "addr": r.get("addr") or "", "provider": "maoyan"}
                for r in results[:20] if r.get("id")]

    def _search_cinemas_fallback(self, keyword: str,
                                 city_id: int) -> list[dict] | None:
        """猫眼影院搜索挂时用淘票票 searchCinemas 兜底。

        结果带 provider=taopiaopiao，前端提交时回传，订阅源
        直接建淘票票单线（猫眼恢复后新订阅仍自动补双线）。
        城市不在映射表或淘票票也失败返回 None。
        """
        mapping = MAOYAN_CITY_TAOPIAOPIAO.get(city_id)
        if not mapping:
            return None
        city_code, lat, lon = mapping
        try:
            search = getattr(self._provider("taopiaopiao"),
                             "search_cinemas", None)
            if search is None:
                return None
            results = search(keyword, city_code, latitude=lat,
                             longitude=lon)
        except Exception as e:  # noqa: BLE001
            log.warning("淘票票影院搜索兜底失败 %r: %s", keyword, e)
            return None
        log.info("影院搜索兜底命中（淘票票）%r -> %d 条",
                 keyword, len(results or []))
        self._log_fallback("影院搜索", "淘票票 searchCinemas")
        return [{"id": str(r.get("id")), "name": r.get("nm") or "",
                 "addr": r.get("addr") or "",
                 "provider": "taopiaopiao"}
                for r in (results or [])[:20] if r.get("id")]

    # ---- 电影搜索（猫眼，只含热映/预售/即将上映）----
    def _maoyan_search_movies(self, keyword: str, city_id: int,
                              include_undated: bool = False) -> list[dict]:
        provider = self._provider("maoyan")
        search = getattr(provider, "search_movies", None)
        if search is None:
            raise WebError("猫眼 provider 不支持电影搜索", 500)
        try:
            try:
                results = search(keyword, city_id,
                                 include_undated=include_undated)
            except TypeError:
                # 旧 provider 实现不认 include_undated，退回两参调用
                results = search(keyword, city_id)
        except Exception as e:  # noqa: BLE001 - 记录后原样抛出
            self._record_maoyan_api(ok=False, error=str(e))
            raise
        self._record_maoyan_api(ok=True)
        return results

    def search_movies(self, invite_code: str, keyword: str,
                      city_id: Any,
                      include_undated: bool = False) -> list[dict]:
        self._check_invite(invite_code)
        keyword = (keyword or "").strip()
        if len(keyword) < 2:
            raise WebError("电影关键词至少 2 个字")
        try:
            city_id = int(city_id)
        except (TypeError, ValueError):
            city_id = 20  # 电影搜索对城市不敏感，缺省广州
        try:
            results = self._maoyan_search_movies(
                keyword, city_id, include_undated)
        except WebError:
            raise
        except Exception as e:  # noqa: BLE001
            fallback = self._search_movies_fallback(keyword)
            if fallback:
                return fallback
            raise WebError(f"电影搜索失败: {e}", 502) from e
        return results[:20]

    def _search_movies_fallback(self, keyword: str) -> list[dict]:
        """猫眼电影搜索挂时，用豆瓣即将上映列表兜底下拉。

        只有近期待上映片（实测约两周），无猫眼 id：上映首日
        订阅按片名跟踪，猫眼恢复后刷新时自动补 id。
        """
        try:
            rows = self._douban_coming()
        except Exception as e:  # noqa: BLE001
            log.warning("豆瓣电影搜索兜底失败 %r: %s", keyword, e)
            return []
        wanted = normalize(keyword)
        hits = [1 for name, _ in rows if wanted in normalize(name)]
        if hits:
            self._log_fallback("电影搜索/定档跟踪", "豆瓣即将上映列表")
        return [{"id": "", "name": name,
                 "release_date": release.isoformat(),
                 "versions": [], "status_label": "即将上映"}
                for name, release in rows
                if wanted in normalize(name)][:20]

    # ---- 真实排片选项（版本/语言下拉限定为该影院真实值）----
    def cinema_options(self, invite_code: str, preset_cinema: str,
                       cinema_id: Any, movie_title: str,
                       date_str: str = "",
                       cinema_provider: str = "") -> dict:
        """某影院某片真实排片的版本/语言可选值（日期可选）。

        预置影院从 preset_cinemas 按 name 找 provider=maoyan 的
        cinema.id；自搜影院用传入的猫眼 cinema_id。返回 scope 区分
        来源："date" 目标日真实排片 / "cinema" 同影院其他已放票
        日期聚合（目标日未放票或未选日期）/ "none" 该影院暂无该片
        任何排片。has_showtimes 为 scope != "none"。earliest_date
        为该影院该片最早场次日期（无排片为空），供前端算日期下限
        （提前点映可早于上映日）。
        """
        self._check_invite(invite_code)
        movie_title = (movie_title or "").strip()
        if not movie_title:
            raise WebError("请先选择电影")
        date_str = (date_str or "").strip()
        if date_str:
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                raise WebError("日期格式应为 YYYY-MM-DD") from None
        if (cinema_provider or "").strip() == "taopiaopiao" and \
                str(cinema_id or "").strip().isdigit():
            derived = self._options_from_source(
                {"provider": "taopiaopiao",
                 "cinema_id": str(cinema_id).strip(),
                 "cinema_name": "", "provider_options": {},
                 "label": "淘票票"}, movie_title, date_str)
            if derived is not None:
                return derived
        maoyan_id = self._resolve_maoyan_cinema_id(
            (preset_cinema or "").strip(), cinema_id)
        empty = {"versions": [], "languages": [], "halls": [],
                 "has_showtimes": False, "scope": "none",
                 "earliest_date": ""}
        if maoyan_id is None:
            # 预置影院没有猫眼线，拿不到真实排片，前端按 scope=none 降级
            return empty
        provider = self._provider("maoyan")
        fetch = getattr(provider, "fetch_movie_options", None)
        if fetch is None:
            raise WebError("猫眼 provider 不支持排片选项查询", 500)
        try:
            options = fetch(maoyan_id, movie_title, date_str) or {}
        except Exception as e:  # noqa: BLE001
            self._record_maoyan_api(ok=False, error=str(e))
            fallback = self._options_fallback(
                preset_cinema, movie_title, date_str)
            if fallback is not None:
                self._log_fallback("版本/语言选项",
                                   "官网/淘票票排片推导")
                return fallback
            raise WebError(f"排片查询失败: {e}", 502) from e
        self._record_maoyan_api(ok=True)
        versions = [str(v) for v in options.get("versions") or [] if v]
        languages = [str(v) for v in options.get("languages") or [] if v]
        halls = [str(v) for v in options.get("halls") or [] if v]
        scope = options.get("scope")
        if scope not in ("date", "cinema", "none"):
            # 兼容不返回 scope 的旧 provider 实现
            count = options.get("showtime_count")
            has = bool(count) if count is not None else bool(
                versions or languages or halls)
            scope = ("date" if date_str else "cinema") if has else "none"
        earliest = self._parse_date(options.get("earliest_date"))
        return {"versions": versions, "languages": languages,
                "halls": halls, "has_showtimes": scope != "none",
                "scope": scope,
                "earliest_date": earliest.isoformat() if earliest else ""}

    def _options_fallback(self, preset_cinema: str,
                          movie_title: str,
                          date_str: str) -> dict | None:
        """猫眼排片选项接口挂时，从预置影院其他数据源的排片
        推导版本/语言/影厅（各源排片都带这些字段）。

        自搜影院没有其他源 id，无法兜底返回 None。
        """
        preset = next((c for c in self.config.preset_cinemas
                       if c.get("name") == (preset_cinema or "").strip()),
                      None)
        if not preset:
            return None
        merged = None
        for raw in preset.get("sources") or []:
            if raw.get("provider") == "maoyan":
                continue
            cinema = raw.get("cinema") or {}
            src = {"provider": raw["provider"],
                   "cinema_id": str(cinema.get("id") or ""),
                   "cinema_name": cinema.get("name", ""),
                   "provider_options": raw.get("provider_options")
                   or {},
                   "label": raw.get("label", "")}
            derived = self._options_from_source(
                src, movie_title, date_str)
            if derived is None:
                continue
            if merged is None:
                merged = derived
                continue
            for key in ("versions", "languages", "halls"):
                for value in derived[key]:
                    if value not in merged[key]:
                        merged[key].append(value)
            if derived["earliest_date"] and (
                    not merged["earliest_date"] or
                    derived["earliest_date"] < merged["earliest_date"]):
                merged["earliest_date"] = derived["earliest_date"]
            merged["has_showtimes"] = (merged["has_showtimes"]
                                       or derived["has_showtimes"])
            if merged["has_showtimes"]:
                merged["scope"] = "date" if date_str else "cinema"
        return merged

    def _options_from_source(self, src: dict, movie_title: str,
                             date_str: str) -> dict | None:
        """从单个数据源未来 14 天排片推导版本/语言/影厅选项。"""
        today = self.now().date()
        start = self._parse_date(date_str) or today
        dummy = Subscription(
            email="", sources=[], cinema_name="",
            movie_title=movie_title,
            date=start.isoformat(),
            date_from=start.isoformat(),
            date_to=(start + timedelta(days=13)).isoformat())
        shows = self._fetch_source(src, [dummy])
        if shows is None:
            return None
        wanted = normalize(movie_title)
        versions: list[str] = []
        languages: list[str] = []
        halls: list[str] = []
        earliest: date | None = None
        for show in shows:
            title = normalize(show.movie_title)
            if wanted not in title and title not in wanted:
                continue
            for bucket, value in (
                    (versions, show.version),
                    (languages, show.language),
                    (halls, show.hall_name)):
                if value and value not in bucket:
                    bucket.append(value)
            day = show.start_time.date()
            if earliest is None or day < earliest:
                earliest = day
        if earliest is None:
            return {"versions": [], "languages": [], "halls": [],
                    "has_showtimes": False, "scope": "none",
                    "earliest_date": ""}
        return {"versions": versions, "languages": languages,
                "halls": halls, "has_showtimes": True,
                "scope": "date" if date_str else "cinema",
                "earliest_date": earliest.isoformat()}

    @staticmethod
    def _parse_date(value: Any) -> date | None:
        try:
            return datetime.strptime(
                str(value or "").strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

    def _resolve_maoyan_cinema_id(self, preset_name: str,
                                  cinema_id: Any) -> str | None:
        """解析猫眼影院 id；预置无猫眼线返回 None（无真实数据）。"""
        if preset_name:
            for preset in self.config.preset_cinemas:
                if preset.get("name") == preset_name:
                    for src in preset.get("sources") or []:
                        if src.get("provider") == "maoyan":
                            cid = str((src.get("cinema") or {})
                                      .get("id") or "").strip()
                            if cid.isdigit():
                                return cid
                            raise WebError("预置影院的猫眼 id 不合法", 500)
                    return None
            raise WebError("预置影院不存在，请重新选择")
        cid = str(cinema_id or "").strip()
        if not cid.isdigit():
            raise WebError("请先搜索并选择影院")
        return cid

    def _validate_movie_title(self, movie_title: str,
                              form: dict,
                              include_undated: bool = False) -> dict | None:
        """片名必须是热映/预售/即将上映的真实电影，防填错/填不存在的。

        用猫眼电影搜索按片名查，存在同名（精确匹配）才放行，并返回
        命中的电影 dict（供日期下限校验复用 release_date）；
        表单带 movie_id（下拉点选）时优先按 id 精确匹配，同名多条
        （如上下部）不会串。include_undated 时待定档条目也算真实
        电影（上映首日订阅）。搜索接口本身失败（网络异常、provider
        不支持等）则 fail-open 放行并记日志、返回 None，避免数据源
        抖动导致用户订不了；上映首日模式拿到 None 时由调用方决定
        是否拒绝（没有 id 就没法跟踪定档）。
        """
        try:
            city_id = int(form.get("city_id") or 20)
        except (TypeError, ValueError):
            city_id = 20
        try:
            results = self._maoyan_search_movies(
                movie_title, city_id, include_undated)
        except Exception as e:  # noqa: BLE001 - 校验失败不阻断订阅
            log.warning("片名校验搜索失败，放行订阅 %r: %s",
                        movie_title, e)
            return None
        movie_id = str(form.get("movie_id") or "").strip()
        if movie_id:
            for result in results or []:
                if str(result.get("id") or "") == movie_id:
                    return result
        for result in results or []:
            if (result.get("name") or "").strip() == movie_title:
                return result
        raise WebError(
            "没找到这部正在热映/即将上映的电影，"
            "请从下拉列表里选择")

    def _validate_movie_date(self, movie_title: str, form: dict,
                             target_date: date,
                             matched: dict | None) -> None:
        """目标日期不得早于上映日，除非该影院已有更早点映排片。

        min_date 口径与前端一致：max(今天, min(release_date,
        该影院该片最早排片日))；今天/最远的校验在调用方已做。
        release_date 缺失或查询异常时 fail-open 不阻断。
        """
        release = self._parse_date(
            (matched or {}).get("release_date"))
        if release is None or target_date >= release:
            return
        earliest: date | None = None
        try:
            maoyan_id = self._resolve_maoyan_cinema_id(
                str(form.get("preset_cinema", "")).strip(),
                form.get("cinema_id"))
            if maoyan_id is not None:
                provider = self._provider("maoyan")
                fetch = getattr(provider, "fetch_movie_options", None)
                if fetch is None:
                    log.warning("maoyan provider 无 fetch_movie_options，"
                                "跳过点映日期校验: %s", movie_title)
                    return
                try:
                    options = fetch(
                        maoyan_id, movie_title,
                        target_date.isoformat()) or {}
                except Exception as e:  # noqa: BLE001
                    self._record_maoyan_api(ok=False, error=str(e))
                    raise
                self._record_maoyan_api(ok=True)
                earliest = self._parse_date(
                    options.get("earliest_date"))
        except WebError:
            raise
        except Exception as e:  # noqa: BLE001 - 校验失败不阻断订阅
            log.warning("点映日期校验查询失败，放行订阅 %r: %s",
                        movie_title, e)
            return
        if earliest is not None and target_date >= earliest:
            return  # 提前点映已能买票，放行
        if earliest is not None and earliest < release:
            raise WebError(
                f"《{movie_title}》{release.month}月{release.day}日才上映，"
                f"该影院最早点映为{earliest.month}月{earliest.day}日，"
                "请选择该日及之后的日期")
        raise WebError(
            f"《{movie_title}》{release.month}月{release.day}日才上映"
            "（该影院暂无更早点映排片），"
            "请选择上映日及之后的日期")

    def _invite_kind(self, code: str) -> str | None:
        """邀请码来源："db"（一人一码）/ "config"（主码）/ None 无效。

        先查 DB（未吊销、未过期、未达上限才算有效），再查 config
        主码（不限量，兼容旧部署）。无效不区分原因，防枚举。
        """
        code = (code or "").strip()
        if not code:
            return None
        invite = self.store.get_invite(code)
        if invite is not None and invite.is_valid(self.now()):
            return "db"
        if any(hmac.compare_digest(code, c)
               for c in self.config.invite_codes):
            return "config"
        return None

    def _check_invite(self, code: str) -> str:
        kind = self._invite_kind(code)
        if kind is None:
            raise WebError("邀请码不正确", 403)
        return kind

    # ---- 算术验证码（提交/查询订阅时，答案只存哈希、一次性）----
    CAPTCHA_TTL_MINUTES = 10
    CAPTCHA_PER_IP_PER_HOUR = 60

    @staticmethod
    def _captcha_hash(captcha_id: str, answer: str) -> str:
        return hashlib.sha256(
            f"{captcha_id}:{answer.strip()}".encode("utf-8")).hexdigest()

    def new_captcha(self, ip: str = "") -> dict:
        """生成一道算术题；关闭验证码时返回 enabled=False。"""
        if not self.config.captcha_enabled:
            return {"enabled": False}
        now = self.now()
        if ip and self.store.count_recent_captchas(
                ip, now - timedelta(hours=1)) \
                >= self.CAPTCHA_PER_IP_PER_HOUR:
            raise WebError("请求太频繁，请稍后再试", 429)
        op = secrets.choice(["+", "-", "×"])
        if op == "×":
            a, b = secrets.randbelow(8) + 2, secrets.randbelow(8) + 2
            answer = a * b
        elif op == "-":
            a, b = secrets.randbelow(15) + 5, secrets.randbelow(9) + 1
            if b > a:
                a, b = b, a
            answer = a - b
        else:
            a, b = secrets.randbelow(15) + 2, secrets.randbelow(15) + 2
            answer = a + b
        captcha_id = secrets.token_urlsafe(18)
        self.store.create_captcha(
            captcha_id, self._captcha_hash(captcha_id, str(answer)), ip,
            now, now + timedelta(minutes=self.CAPTCHA_TTL_MINUTES))
        return {"enabled": True, "id": captcha_id,
                "question": f"{a} {op} {b} = ?"}

    def _check_captcha(self, form: dict) -> None:
        if not self.config.captcha_enabled:
            return
        captcha_id = str(form.get("captcha_id", "")).strip()
        answer = str(form.get("captcha_answer", "")).strip()
        # 兼容全角数字输入
        answer = answer.translate(str.maketrans("０１２３４５６７８９",
                                                "0123456789"))
        if not captcha_id or not answer or not self.store.consume_captcha(
                captcha_id, self._captcha_hash(captcha_id, answer),
                self.now()):
            raise WebError("验证码不正确或已过期，请刷新验证码后重试")

    # ---- 订阅内容校验（新建/修改共用；不含邀请码/邮箱/限流）----
    # 含提前点映时目标范围提前的天数（范围共 14 天，封顶防逐日
    # 查询的官网线请求爆炸；点映一般提前一周内）
    PREVIEW_LEAD_DAYS = 13

    def _release_window(self, release, today,
                        include_preview: bool) -> tuple[str, str]:
        """上映首日落地范围：单日，或含点映时上映日前 13 天至上映日
        （开始不早于今天）。"""
        if not include_preview:
            target = max(release, today)
            return target.isoformat(), target.isoformat()
        start = max(today, release - timedelta(
            days=self.PREVIEW_LEAD_DAYS))
        return start.isoformat(), max(release, today).isoformat()

    def _validate_subscription_form(self, form: dict,
                                    keep: Subscription | None = None
                                    ) -> dict:
        """校验影院/电影/日期范围/时间/版本/语言/座位区域。

        keep 不为空（修改订阅）且表单没给新影院时沿用原影院。
        订阅方式 mode：date（指定日期，date_from 必填、date_to
        可空=单日，上映日/点映下限对开始日期生效）或 release_day
        （上映首日，不填日期：按猫眼上映日定档，上映日在可订窗口
        内直接落到首日单日，未定档或太远则等待中、由轮询跟踪）。
        """
        now = self.now()
        if keep is not None and not str(
                form.get("preset_cinema", "")).strip() \
                and not str(form.get("cinema_id", "")).strip():
            cinema_name, sources = keep.cinema_name, keep.sources
        else:
            cinema_name, sources = self._resolve_cinema(form)

        mode = str(form.get("mode") or "").strip() \
            or (keep.mode if keep is not None else "date")
        if mode not in ("date", "release_day"):
            raise WebError("订阅方式不正确")
        include_preview = mode == "release_day" and str(
            form.get("include_preview") or "").strip().lower() \
            in ("1", "true", "on", "yes")
        notify_mode = str(form.get("notify_mode") or "").strip() \
            or (keep.notify_mode if keep is not None else "once")
        if notify_mode not in ("once", "incremental"):
            raise WebError("通知方式不正确")

        movie_title = str(form.get("movie_title", "")).strip()
        if not movie_title or len(movie_title) > 100:
            raise WebError("请填写电影名（100 字以内）")
        matched_movie = self._validate_movie_title(
            movie_title, form, include_undated=(mode == "release_day"))
        movie_id = str((matched_movie or {}).get("id") or "")
        release = self._parse_date(
            (matched_movie or {}).get("release_date"))
        if matched_movie is None and keep is not None \
                and keep.movie_title == movie_title:
            # 搜索抖动时修改订阅沿用原电影 id/上映日，不丢跟踪
            movie_id, release = keep.movie_id, self._parse_date(
                keep.release_date)
        today = now.date()

        if mode == "release_day":
            if matched_movie is None and not movie_id:
                # 猫眼搜索故障（fail-open 返回 None）时降级：先试
                # 兜底链拿上映日，拿不到就按片名等待定档——轮询
                # 刷新按片名匹配，猫眼恢复后自动补 id 跟踪。
                # 片名填错的风险由用户承担（下拉不可用时手动输入）。
                probe = Subscription(
                    email="", sources=sources,
                    cinema_name=cinema_name,
                    movie_title=movie_title)
                release = self._fallback_release_date(
                    [probe], movie_title)
                log.info("上映首日降级创建《%s》：猫眼搜索不可用，"
                         "兜底上映日 %s", movie_title,
                         release.isoformat() if release else "待定档")
                self._log_fallback(
                    "电影搜索/定档跟踪",
                    "按片名等待定档" if release is None
                    else "兜底链上映日")
            if release is not None and release < today:
                raise WebError(
                    f"《{movie_title}》已于 {release.isoformat()} 上映，"
                    "上映首日已过，请改用指定日期订阅")
            if release is not None and release <= today + timedelta(
                    days=self.config.max_days_ahead):
                date_from_str, date_to_str = self._release_window(
                    release, today, include_preview)
            else:
                date_from_str = date_to_str = ""  # 等待定档/进窗口
        else:
            date_from_str = str(form.get("date_from")
                                or form.get("date") or "").strip()
            date_to_str = str(form.get("date_to") or "").strip() \
                or date_from_str
            try:
                date_from = datetime.strptime(
                    date_from_str, "%Y-%m-%d").date()
                date_to = datetime.strptime(
                    date_to_str, "%Y-%m-%d").date()
            except ValueError:
                raise WebError("日期格式应为 YYYY-MM-DD") from None
            if date_to < date_from:
                raise WebError("日期范围：结束日期不能早于开始日期")
            span = (date_to - date_from).days + 1
            if span > self.config.max_date_range_days:
                raise WebError(
                    f"日期范围最多 {self.config.max_date_range_days} 天"
                    f"（当前 {span} 天），请缩小范围")
            if date_from < today:
                raise WebError("目标日期已过去")
            if date_to > today + timedelta(
                    days=self.config.max_days_ahead):
                raise WebError(
                    f"目标日期太远（最多提前 "
                    f"{self.config.max_days_ahead} 天）")
            self._validate_movie_date(
                movie_title, form, date_from, matched_movie)

        time_from = str(form.get("time_from", "")).strip()
        time_to = str(form.get("time_to", "")).strip()
        for label, value in (("开始时间", time_from), ("结束时间", time_to)):
            if value and not _TIME_RE.match(value):
                raise WebError(f"{label}格式应为 HH:MM")
        if time_from and time_to and time_from > time_to:
            raise WebError("开场时间范围：开始不能晚于结束")

        seat_zone = str(form.get("seat_zone", "")).strip()
        if seat_zone:
            try:
                parse_seat_zone(seat_zone, where="seat_zone")
            except ValueError as e:
                raise WebError(str(e)) from e

        return {
            "cinema_name": cinema_name, "sources": sources,
            "movie_title": movie_title,
            "date_from": date_from_str, "date_to": date_to_str,
            "mode": mode, "movie_id": movie_id,
            "release_date": release.isoformat() if release else "",
            "include_preview": include_preview,
            "notify_mode": notify_mode,
            "time_from": time_from, "time_to": time_to,
            "version_keywords": _split_keywords(
                form.get("version_keywords")),
            "language_keywords": _split_keywords(
                form.get("language_keywords")),
            "seat_zone": seat_zone,
        }

    # ---- 创建订阅 ----
    def create_subscription(self, form: dict, ip: str = "") -> Subscription:
        invite_code = str(form.get("invite_code", "")).strip()
        invite_kind = self._check_invite(invite_code)
        # 验证码先于限流计数校验：答错不消耗提交额度、不留订阅
        self._check_captcha(form)
        now = self.now()

        email = str(form.get("email", "")).strip().lower()
        if not _EMAIL_RE.match(email) or len(email) > 254:
            raise WebError("邮箱格式不正确")

        # 限流：IP / 邮箱提交频率 + 每邮箱未结束订阅上限
        since = now - timedelta(hours=1)
        if ip and self.store.count_recent(ip=ip, since=since) \
                >= self.config.submit_per_ip_per_hour:
            raise WebError("提交太频繁，请稍后再试", 429)
        if self.store.count_recent(email=email, since=since) \
                >= self.config.submit_per_email_per_hour:
            raise WebError("该邮箱提交太频繁，请稍后再试", 429)
        if self.store.count_open_for_email(email) \
                >= self.config.max_active_per_email:
            raise WebError(
                f"该邮箱已有 {self.config.max_active_per_email} 个"
                "未结束的订阅，先取消旧的再订", 429)

        fields = self._validate_subscription_form(form)
        # 用量计数：校验全过、即将落库时原子占用一次（并发不超扣）；
        # 占用失败说明码刚被吊销/用完，与无效码同一提示。查询链接
        # 申请不计数，config 主码不限量不计数。
        if invite_kind == "db" and not self.store.try_consume_invite(
                invite_code, now):
            raise WebError("邀请码不正确", 403)
        # 已验证配对免验证：同一邀请码+邮箱验证过且在有效期内，
        # 直接生效（邀请码有效性/验证码/限流上面都已照常校验）
        invite_hash = hash_token(invite_code)
        skip_verify = self.store.verified_pair_valid(
            invite_hash, email, now,
            self.config.verified_pair_ttl_days)
        sub = Subscription(email=email, date=fields["date_from"],
                           ip=ip, invite_hash=invite_hash,
                           status="active" if skip_verify else "pending",
                           verified_at=now.isoformat()
                           if skip_verify else "",
                           **fields)
        verify_token = secrets.token_urlsafe(32)
        cancel_token = secrets.token_urlsafe(32)
        self.store.create(sub, verify_token, cancel_token, now)
        try:
            if skip_verify:
                self.mailer.send(
                    email,
                    f"【Matinee】订阅已生效：《{sub.movie_title}》"
                    f"{sub.date_label} · {sub.cinema_name}",
                    self._activated_body(sub, cancel_token))
            else:
                self.mailer.send(
                    email,
                    f"【Matinee】请确认您的订阅：《{sub.movie_title}》"
                    f"{sub.date_label} · {sub.cinema_name}",
                    self._verify_body(sub, verify_token, cancel_token))
        except MailError as e:
            self.store.delete(sub.id)
            if invite_kind == "db":
                self.store.release_invite(invite_code)
            raise WebError(f"邮件发送失败，请稍后再试（{e}）", 502) from e
        if skip_verify:
            # 每次使用刷新配对有效期；已开售场次立刻通知
            self.store.remember_verified_pair(invite_hash, email, now)
            self._spawn_immediate_check(sub.id)
        log.info("新订阅 %s id=%s email=%s %s",
                 sub.status, sub.id[:8], email, sub.describe())
        return sub

    def _resolve_cinema(self, form: dict) -> tuple[str, list[dict]]:
        """预置影院（可双线）或猫眼搜索选中的影院，二选一。"""
        preset_name = str(form.get("preset_cinema", "")).strip()
        if preset_name:
            for preset in self.config.preset_cinemas:
                if preset.get("name") == preset_name:
                    sources = [{
                        "provider": src["provider"],
                        "label": src.get("label", ""),
                        "cinema_id": str(src["cinema"]["id"]),
                        "cinema_name": src["cinema"].get("name", ""),
                        "provider_options": dict(
                            src.get("provider_options") or {}),
                    } for src in preset["sources"]]
                    return preset_name, sources
            raise WebError("预置影院不存在，请重新选择")
        cinema_id = str(form.get("cinema_id", "")).strip()
        cinema_name = str(form.get("cinema_name", "")).strip()
        if not cinema_id.isdigit() or not cinema_name:
            raise WebError("请先搜索并选择影院")
        if str(form.get("cinema_provider", "")).strip() == \
                "taopiaopiao":
            # 猫眼搜索故障时经淘票票搜到的影院：淘票票单线订阅
            return cinema_name, [{
                "provider": "taopiaopiao", "label": "淘票票",
                "cinema_id": cinema_id, "cinema_name": cinema_name,
                "provider_options": {},
            }]
        sources = [{
            "provider": "maoyan", "label": "猫眼",
            "cinema_id": cinema_id, "cinema_name": cinema_name,
            "provider_options": {},
        }]
        # 自动补淘票票线：猫眼与淘票票是国内仅有的两个独立第三方
        # 票务数据源，放票先后不定，双线并行谁先放谁通知。解析
        # 失败（城市不在映射表/没搜到同名影院/接口故障）只降级为
        # 猫眼单线，绝不阻塞订阅。
        tpp = self._resolve_taopiaopiao_source(form, cinema_name)
        if tpp is not None:
            sources.append(tpp)
        return cinema_name, sources

    def _resolve_taopiaopiao_source(
            self, form: dict, cinema_name: str) -> dict | None:
        try:
            city_id = int(form.get("city_id") or 0)
        except (TypeError, ValueError):
            return None
        params = MAOYAN_CITY_TAOPIAOPIAO.get(city_id)
        if params is None:
            return None
        city_code, latitude, longitude = params
        try:
            provider = self._provider("taopiaopiao")
            search = getattr(provider, "search_cinemas", None)
            if search is None:
                return None
            results = search(cinema_name, city_code, latitude, longitude)
        except Exception as e:  # noqa: BLE001 - 补源失败不阻塞订阅
            log.warning("淘票票补源解析失败（%s）: %s", cinema_name, e)
            return None
        # 只接受同名（或互为子串）的影院，避免补错店
        for item in results or []:
            name = (item.get("nm") or "").strip()
            if name and (name == cinema_name or name in cinema_name
                         or cinema_name in name):
                log.info("淘票票补源: %s -> id=%s %s",
                         cinema_name, item.get("id"), name)
                return {
                    "provider": "taopiaopiao", "label": "淘票票",
                    "cinema_id": str(item["id"]),
                    "cinema_name": name,
                    "provider_options": {},
                }
        log.info("淘票票未搜到同名影院，不补源: %s", cinema_name)
        return None

    # ---- 验证 / 取消 ----
    def verify(self, token: str) -> Subscription:
        sub = self.store.by_token("verify", token)
        if sub is None:
            raise WebError("验证链接无效或已过期，请重新订阅", 404)
        if sub.status == "active":
            return sub
        if sub.status != "pending":
            raise WebError(f"该订阅状态为{self._status_cn(sub.status)}，"
                           "验证链接不再有效", 410)
        created = datetime.fromisoformat(sub.created_at)
        if self.now() - created > timedelta(
                hours=self.config.verify_ttl_hours):
            self.store.delete(sub.id)
            raise WebError("验证链接已过期，请重新订阅", 410)
        self.store.update(sub.id, status="active",
                          verified_at=self.now().isoformat())
        sub.status = "active"
        # 记下已验证配对：同一邀请码+邮箱有效期内再订免验证
        if self.config.verified_pair_ttl_days > 0:
            self.store.remember_verified_pair(
                sub.invite_hash, sub.email, self.now())
        log.info("订阅已激活 id=%s %s", sub.id[:8], sub.describe())
        # 已开售即时反馈：异步立刻查一次，不阻塞激活页面；
        # 检查失败不影响激活，后续轮询照常
        self._spawn_immediate_check(sub.id)
        return sub

    def _spawn_immediate_check(self, sub_id: str) -> None:
        if not self.config.immediate_check_on_verify:
            return
        thread = threading.Thread(
            target=self._immediate_check_quietly, args=(sub_id,),
            daemon=True, name=f"immediate-check-{sub_id[:8]}")
        self._immediate_threads.append(thread)
        thread.start()

    def _immediate_check_quietly(self, sub_id: str) -> None:
        try:
            self.check_subscription_now(sub_id)
        except Exception:  # noqa: BLE001 - 即时检查失败等轮询兜底
            log.exception("激活后即时检查失败 id=%s，等轮询兜底",
                          sub_id[:8])

    def check_subscription_now(self, sub_id: str) -> bool:
        """立刻查一条活跃订阅：已有匹配场次在售就发通知并结束。

        返回是否已通知。订阅不存在/非 active 直接返回 False。
        """
        sub = self.store.get(sub_id)
        if sub is None or sub.status != "active":
            return False
        if sub.mode == "release_day":
            # 激活即时查一次定档：已定档且进窗口就落到首日继续查场次
            self._refresh_release_dates([sub], force=True)
            if sub.waiting_release:
                return False
        fetched: dict[str, list[Showtime] | None] = {}
        for src in sub.sources:
            fetched[self._source_key(src)] = self._fetch_source(
                src, [sub])
        self._record_observations([sub], fetched, self.now())
        matched = self._new_showtimes(
            sub, self._match_for_sub(sub, fetched))
        if not matched:
            return False
        if sub.seat_zone:
            self._enrich_seat_zone(sub, matched)
        return self._try_notify(sub, matched, self.now()) == "notified"

    def cancel(self, token: str) -> Subscription:
        sub = self.store.by_token("cancel", token)
        if sub is None:
            raise WebError("取消链接无效", 404)
        if sub.status in ("pending", "active"):
            self.store.update(sub.id, status="cancelled")
            sub.status = "cancelled"
            log.info("订阅已取消 id=%s %s", sub.id[:8], sub.describe())
        return sub

    @staticmethod
    def _status_cn(status: str) -> str:
        return {"pending": "待验证", "active": "监测中",
                "done": "已通知", "cancelled": "已取消",
                "expired": "已过期"}.get(status, status)

    # ---- 查询我的订阅（邮箱验证链接）----
    QUERY_TOKEN_TTL_MINUTES = 30

    def request_query_link(self, invite_code: str, email: str,
                           ip: str = "", captcha_id: str = "",
                           captcha_answer: str = "") -> None:
        """申请查询链接：发邮件到该邮箱，链接 30 分钟有效。

        无论该邮箱是否有订阅都发同一封邮件、调用方返回同一提示，
        不泄露邮箱是否存在订阅（无订阅时点开链接看到空列表）。
        限流复用订阅提交的 per-IP/per-email 阈值，防刷邮件。
        """
        self._check_invite(invite_code)
        self._check_captcha({"captcha_id": captcha_id,
                             "captcha_answer": captcha_answer})
        email = (email or "").strip().lower()
        if not _EMAIL_RE.match(email) or len(email) > 254:
            raise WebError("邮箱格式不正确")
        now = self.now()
        since = now - timedelta(hours=1)
        if ip and self.store.count_recent_query(ip=ip, since=since) \
                >= self.config.submit_per_ip_per_hour:
            raise WebError("提交太频繁，请稍后再试", 429)
        if self.store.count_recent_query(email=email, since=since) \
                >= self.config.submit_per_email_per_hour:
            raise WebError("该邮箱提交太频繁，请稍后再试", 429)
        token = secrets.token_urlsafe(32)
        self.store.create_query_token(
            email, token, ip, now,
            now + timedelta(minutes=self.QUERY_TOKEN_TTL_MINUTES))
        try:
            self.mailer.send(
                email, "【Matinee】您的订阅查询链接",
                self._query_link_body(token))
        except MailError as e:
            raise WebError(f"查询邮件发送失败，请稍后再试（{e}）",
                           502) from e
        log.info("查询链接已发送 email=%s", email)

    def _query_link_body(self, token: str) -> str:
        base = self.config.public_base_url
        return (
            "您好，您申请了查询 Matinee 订阅记录。\n\n"
            "请点击下方链接查看该邮箱的全部订阅"
            f"（链接 {self.QUERY_TOKEN_TTL_MINUTES} 分钟内有效，"
            "可多次打开；再次申请查询链接后，本链接将失效）：\n"
            f"{base}/my?token={token}\n\n"
            "如非您本人操作，忽略本邮件即可，您的订阅不受影响。\n\n"
            "Matinee\n")

    def _email_for_query_token(self, token: str) -> str:
        email = self.store.email_for_query_token(token, self.now())
        if email is None:
            raise WebError(
                "查询链接无效或已过期，请回到订阅页重新申请", 410)
        return email

    def list_my_subscriptions(
            self, token: str) -> tuple[str, list[Subscription]]:
        """查询链接 -> (邮箱, 该邮箱全部订阅，创建时间倒序)。"""
        email = self._email_for_query_token(token)
        return email, self.store.list_for_email(email)

    def cancel_my_subscription(self, token: str,
                               sub_id: str) -> Subscription:
        """从查询页取消一条订阅；必须属于 token 对应邮箱。"""
        email = self._email_for_query_token(token)
        sub = self.store.get((sub_id or "").strip())
        if sub is None or sub.email != email:
            # 不区分「不存在」与「不是你的」，防探测他人订阅 id
            raise WebError("订阅不存在", 404)
        if sub.status in ("pending", "active"):
            self.store.update(sub.id, status="cancelled")
            sub.status = "cancelled"
            log.info("订阅已取消（查询页） id=%s %s",
                     sub.id[:8], sub.describe())
        return sub

    def get_my_subscription(self, token: str,
                            sub_id: str) -> Subscription:
        """查询页取一条自己的订阅（修改表单预填用）。"""
        email = self._email_for_query_token(token)
        sub = self.store.get((sub_id or "").strip())
        if sub is None or sub.email != email:
            raise WebError("订阅不存在", 404)
        return sub

    def update_my_subscription(self, token: str, sub_id: str,
                               form: dict) -> Subscription:
        """修改自己的订阅：邮箱/状态不变，不重发验证邮件。

        校验与新建一致；pending 改完仍待验证，active 改完继续监测
        并立刻查一次（改到已开售场次马上通知）。
        """
        sub = self.get_my_subscription(token, sub_id)
        if sub.status not in ("pending", "active"):
            raise WebError(
                f"该订阅状态为{self._status_cn(sub.status)}，不能修改",
                410)
        fields = self._validate_subscription_form(form, keep=sub)
        self.store.update_fields(sub.id, **fields)
        updated = self.store.get(sub.id)
        assert updated is not None
        log.info("订阅已修改（查询页） id=%s %s",
                 updated.id[:8], updated.describe())
        if updated.status == "active":
            self._spawn_immediate_check(updated.id)
        return updated

    def search_cinemas_for_query(self, token: str, city_id: Any,
                                 keyword: str) -> list[dict]:
        """修改订阅时搜影院：用查询 token 鉴权（无需邀请码）。"""
        self._email_for_query_token(token)
        keyword = (keyword or "").strip()
        if len(keyword) < 2:
            raise WebError("影院关键词至少 2 个字")
        try:
            city_id = int(city_id)
        except (TypeError, ValueError):
            raise WebError("请选择城市（或填猫眼城市 id）") from None
        provider = self._provider("maoyan")
        search = getattr(provider, "search_cinemas", None)
        if search is None:
            raise WebError("猫眼 provider 不支持搜索", 500)
        try:
            results = search(keyword, city_id)
        except Exception as e:  # noqa: BLE001
            self._record_maoyan_api(ok=False, error=str(e))
            raise WebError(f"影院搜索失败: {e}", 502) from e
        self._record_maoyan_api(ok=True)
        return [{"id": str(r.get("id")), "name": r.get("nm") or "",
                 "addr": r.get("addr") or ""}
                for r in results[:20] if r.get("id")]

    # ---- 管理统计 ----
    @staticmethod
    def mask_email(email: str) -> str:
        """邮箱打码：露前 3 位与末位，够区分不同用户又不露全址
        （如 249***8@qq.com）；本地部分太短时只露首位。"""
        local, _, domain = (email or "").partition("@")
        if not domain:
            return "***"
        if len(local) <= 4:
            return f"{local[:1]}***@{domain}"
        return f"{local[:3]}***{local[-1]}@{domain}"

    def _check_admin(self, token: str) -> None:
        """admin 鉴权；未配置 admin_token 或 token 不对一律 404，
        不暴露管理页是否存在。"""
        expected = self.config.admin_token
        if not expected or not token or not hmac.compare_digest(
                token, expected):
            raise WebError("not found", 404)

    def _log_fallback(self, feature: str, fallback: str) -> None:
        """记录一次备用/降级启用（admin 依赖面板展示，失败不阻断）。"""
        try:
            self.store.log_fallback(feature, fallback, self.now())
        except Exception:  # noqa: BLE001
            log.exception("降级记录写入失败 %s/%s", feature, fallback)

    def _dependency_status(self) -> list[dict]:
        """各功能主依赖实时状态（admin 面板）。

        状态由数据源健康表推导：相关线连续失败 >0 即「降级中」，
        并附最近一次备用启用记录与近 24 小时启用次数。
        """
        health = self.store.list_source_health()
        search_row = next(
            (h for h in health if h["provider"] == "maoyan"
             and h["cinema_id"] == "search-api"), None)
        search_failing = bool(
            search_row and search_row["consecutive_failures"])
        schedule_rows = [h for h in health
                         if not (h["provider"] == "maoyan"
                                 and h["cinema_id"] == "search-api")]
        schedule_failing = [h for h in schedule_rows
                            if h["consecutive_failures"]]
        fallbacks = self.store.recent_fallbacks(200)
        cutoff = (self.now() - timedelta(hours=24)).isoformat()

        def last(feature: str) -> tuple[str, str, int]:
            hits = [f for f in fallbacks if f["feature"] == feature]
            recent = [f for f in hits if f["created_at"] >= cutoff]
            if not hits:
                return "", "", 0
            return (hits[0]["fallback"], hits[0]["created_at"],
                    len(recent))

        def row(feature, primary, fallback_desc, degraded, detail):
            name, at, count = last(feature)
            return {"feature": feature, "primary": primary,
                    "fallback": fallback_desc,
                    "state": "降级中" if degraded else "正常",
                    "detail": detail, "last_fallback": name,
                    "last_fallback_at": at,
                    "fallback_count_24h": count}

        search_detail = (
            f"猫眼搜索接口连续失败 "
            f"{search_row['consecutive_failures']} 轮"
            if search_failing else "猫眼搜索接口正常")
        return [
            row("放票监测", "官网+猫眼+淘票票三线排片",
                "任一线先放即通知",
                bool(schedule_failing) and len(schedule_failing)
                >= len(schedule_rows) and schedule_rows,
                (f"{len(schedule_failing)}/{len(schedule_rows)} "
                 "条排片线连续失败" if schedule_failing
                 else f"{len(schedule_rows)} 条排片线正常")),
            row("电影搜索/定档跟踪", "猫眼搜索接口",
                "淘票票 openDay → 豆瓣即将上映 → 按片名等待",
                search_failing, search_detail),
            row("影院搜索", "猫眼影院搜索",
                "淘票票 searchCinemas",
                search_failing, search_detail),
            row("版本/语言选项", "猫眼排片选项接口",
                "从官网/淘票票排片推导",
                search_failing, search_detail),
            row("发信", "Resend", "foxmail SMTP 自动回退",
                False, "双路发信（回退自动进行）"),
        ]

    def admin_stats(self, token: str) -> dict:
        """管理页数据（统计 + 邀请码列表 + 近 14 天趋势）。"""
        self._check_admin(token)
        counts = self.store.count_by_status()
        now = self.now()
        today = now.date()
        daily_raw = self.store.daily_counts(
            (today - timedelta(days=13)).isoformat())
        daily = []
        for offset in range(13, -1, -1):
            day = today - timedelta(days=offset)
            entry = daily_raw.get(day.isoformat(),
                                  {"subs": 0, "notif_ok": 0,
                                   "notif_err": 0})
            daily.append({"date": day.isoformat(), **entry})
        return {
            "counts": counts,
            "total": sum(counts.values()),
            "recent_subscriptions": self.store.recent(20),
            "recent_notifications": self.store.recent_notifications(20),
            "source_health": self.store.list_source_health(),
            "invite_codes": self.store.list_invites(),
            "config_invite_codes": list(self.config.invite_codes),
            "daily": daily,
            "observations": self.store.count_observations(),
            "dependencies": self._dependency_status(),
            "verified_pairs": self.store.list_verified_pairs(50),
            "observation_analysis": self._observation_analysis(),
            "now": now,
        }

    # ---- 邀请码管理（admin 页与 CLI 共用）----
    _INVITE_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

    def create_invite_code(self, label: str = "",
                           max_uses: int | None = None,
                           days: int | None = None,
                           code: str = "") -> InviteCode:
        """新建一人一码：码自动生成 matinee- + 8 位小写字母数字。

        max_uses/days 可空（不限次/不过期）；code 仅供测试或
        管理员指定，正常走自动生成。不能与 config 主码重名，
        否则吊销 DB 码后主码仍能放行、吊销失效。
        """
        label = (label or "").strip()
        if len(label) > 100:
            raise WebError("备注太长（100 字以内）")
        for name, value in (("最大次数", max_uses), ("有效天数", days)):
            if value is not None and (not isinstance(value, int)
                                      or value <= 0):
                raise WebError(f"{name}应为正整数，或留空表示不限")
        now = self.now()
        expires_at = (now + timedelta(days=days)).isoformat() \
            if days else ""
        for _ in range(10):
            candidate = (code or "").strip() or "matinee-" + "".join(
                secrets.choice(self._INVITE_ALPHABET) for _ in range(8))
            if candidate in self.config.invite_codes:
                raise WebError("该码与配置文件主码相同，不能创建")
            try:
                invite = self.store.create_invite(
                    candidate, label, max_uses, expires_at, now)
            except sqlite3.IntegrityError:
                if code:
                    raise WebError("该邀请码已存在") from None
                continue  # 自动生成撞码，换一个重试
            log.info("邀请码已创建 code=%s label=%s max_uses=%s days=%s",
                     invite.code, label, max_uses, days)
            return invite
        raise WebError("邀请码生成失败，请重试", 500)

    def set_invite_revoked(self, code: str, revoked: bool) -> InviteCode:
        code = (code or "").strip()
        if code in self.config.invite_codes:
            raise WebError("配置文件主码不可吊销（改 web.json 移除）")
        if not self.store.set_invite_revoked(code, revoked):
            raise WebError("邀请码不存在", 404)
        invite = self.store.get_invite(code)
        assert invite is not None
        log.info("邀请码%s code=%s", "已吊销" if revoked else "已恢复",
                 code)
        return invite

    def admin_create_invite(self, token: str, label: str = "",
                            max_uses: int | None = None,
                            days: int | None = None) -> InviteCode:
        self._check_admin(token)
        return self.create_invite_code(label, max_uses, days)

    def admin_set_invite_revoked(self, token: str, code: str,
                                 revoked: bool) -> InviteCode:
        self._check_admin(token)
        return self.set_invite_revoked(code, revoked)

    def admin_cancel_subscription(self, token: str,
                                  sub_id: str) -> Subscription:
        """admin 手动取消订阅（待验证/监测中均可）。"""
        self._check_admin(token)
        sub = self.store.get(sub_id)
        if sub is None:
            raise WebError("订阅不存在", 404)
        if sub.status in ("pending", "active"):
            self.store.update(sub.id, status="cancelled")
            sub.status = "cancelled"
            log.info("admin 取消订阅 id=%s %s", sub.id[:8],
                     sub.describe())
        return sub

    def admin_resend_verify(self, token: str,
                            sub_id: str) -> Subscription:
        """admin 重发验证邮件（换新验证/取消链接，旧链接失效）。"""
        self._check_admin(token)
        sub = self.store.get(sub_id)
        if sub is None:
            raise WebError("订阅不存在", 404)
        if sub.status != "pending":
            raise WebError("只有待验证订阅可以重发验证邮件")
        verify_token = secrets.token_urlsafe(32)
        cancel_token = secrets.token_urlsafe(32)
        self.store.set_tokens(sub.id, verify_token, cancel_token)
        try:
            self.mailer.send(
                sub.email,
                f"【Matinee】请确认您的订阅：《{sub.movie_title}》"
                f"{sub.date_label} · {sub.cinema_name}",
                self._verify_body(sub, verify_token, cancel_token))
        except MailError as e:
            raise WebError(f"邮件发送失败（{e}）", 502) from e
        log.info("admin 重发验证邮件 id=%s", sub.id[:8])
        return sub

    def _observation_analysis(self) -> dict:
        """放票观测初步统计（admin 面板）。

        只统计有完整区间（开票前查过未开票、后查到可购）的
        观测：平均提前天数、常见放票时刻、哪条源先放。
        样本少时只给条数，不下结论。
        """
        rows = [r for r in self.store.list_observations(2000)
                if r["first_on_sale_at"] and r["last_not_on_sale_at"]]
        total = self.store.count_observations()
        if not rows:
            return {"total": total, "valid": 0, "cinemas": [],
                    "first_source": []}
        by_cinema: dict[str, dict] = {}
        first_source: dict[str, int] = {}
        # 同一影院/电影/日期多源时，最早 first_on_sale 的源算先放
        groups: dict[tuple, list[dict]] = {}
        for r in rows:
            groups.setdefault(
                (r["cinema_name"], r["movie_title"], r["show_date"]),
                []).append(r)
        for group in groups.values():
            earliest = min(g["first_on_sale_at"] for g in group)
            for g in group:
                if g["first_on_sale_at"] == earliest:
                    first_source[g["provider"]] = \
                        first_source.get(g["provider"], 0) + 1
                    break
        for r in rows:
            entry = by_cinema.setdefault(r["cinema_name"], {
                "cinema": r["cinema_name"], "samples": 0,
                "lead_days": [], "hours": []})
            try:
                on_sale = datetime.fromisoformat(r["first_on_sale_at"])
                show_day = date.fromisoformat(r["show_date"])
            except ValueError:
                continue
            entry["samples"] += 1
            entry["lead_days"].append((show_day - on_sale.date()).days)
            entry["hours"].append(on_sale.hour)
        cinemas = []
        for entry in sorted(by_cinema.values(),
                            key=lambda e: -e["samples"]):
            leads = entry.pop("lead_days")
            hours = entry.pop("hours")
            entry["avg_lead_days"] = (
                round(sum(leads) / len(leads), 1) if leads else None)
            entry["common_hour"] = (
                max(set(hours), key=hours.count) if hours else None)
            cinemas.append(entry)
        return {"total": total, "valid": len(rows),
                "cinemas": cinemas,
                "first_source": sorted(
                    first_source.items(), key=lambda kv: -kv[1])}

    def _send_waiting_reminders(
            self, subs: list[Subscription]) -> int:
        """等待定档超时提醒：无档期且等待超过阈值，发一次邮件。

        防片名填错/片子无声撤档时静默等待；已知远期档期的
        不提醒。发送失败不标记，下一轮重试。
        """
        days = self.config.waiting_remind_days
        if days <= 0:
            return 0
        now = self.now()
        sent = 0
        for sub in subs:
            if not sub.waiting_release or sub.release_date:
                continue
            if sub.waiting_reminded_at:
                continue
            try:
                created = datetime.fromisoformat(sub.created_at)
            except ValueError:
                continue
            if (now - created).days < days:
                continue
            body = (
                f"您好，您订阅的《{sub.movie_title}》上映首日提醒"
                f"已等待 {(now - created).days} 天，仍未查到定档"
                "信息。\n\n"
                f"  {sub.describe()}\n\n"
                "可能原因：影片尚未定档、档期推迟，或片名填写"
                "有误。订阅仍在继续等待，定档后会邮件告知、"
                "开票即通知。\n"
                "如片名有误或不再需要，可到订阅页「查询我的"
                f"订阅」修改或取消：{self.config.public_base_url}/"
                "\n\nMatinee\n")
            try:
                self.mailer.send(
                    sub.email,
                    f"【Matinee】《{sub.movie_title}》仍在等待定档",
                    body)
            except MailError as e:
                log.warning("等待定档提醒发送失败 id=%s: %s",
                            sub.id[:8], e)
                continue
            self.store.update(
                sub.id, waiting_reminded_at=now.isoformat())
            self.store.log_notification(
                subscription_id=sub.id, email=sub.email,
                kind="release", status="ok",
                detail=f"等待定档超时提醒（{days} 天）", now=now)
            sent += 1
        return sent

    # ---- 邮件正文 ----
    @staticmethod
    def _notify_mode_sentence(sub: Subscription) -> str:
        if sub.notify_mode == "incremental":
            return ("场次开放购票后，我们会发送通知邮件至此邮箱；"
                    "此为增量通知订阅，之后新增的匹配场次也会继续"
                    "通知，直到目标日期过完或您取消订阅。")
        return ("场次开放购票后，我们会发送通知邮件至此邮箱，"
                "订阅随即自动结束（一次性订阅）。")

    def _verify_body(self, sub: Subscription, verify_token: str,
                     cancel_token: str) -> str:
        base = self.config.public_base_url
        return (
            f"您好，感谢您订阅 Matinee 场次提醒：\n\n  {sub.describe()}\n\n"
            f"请点击下方链接确认订阅，确认后我们将开始为您监测场次（链接 {self.config.verify_ttl_hours} "
            f"小时内有效）：\n{base}/verify?token={verify_token}\n\n"
            f"{self._notify_mode_sentence(sub)}\n"
            f"如需取消订阅，可随时点击：{base}/cancel?token={cancel_token}\n\n"
            "如非您本人订阅，忽略本邮件即可，订阅不会生效。\n\n"
            "Matinee\n")

    def _activated_body(self, sub: Subscription,
                        cancel_token: str) -> str:
        base = self.config.public_base_url
        return (
            f"您好，您的 Matinee 订阅已生效：\n\n  {sub.describe()}\n\n"
            "该邀请码与邮箱此前已完成验证，本次订阅无需再次验证，"
            f"我们已开始为您监测场次。{self._notify_mode_sentence(sub)}\n"
            f"如需取消订阅，可随时点击：{base}/cancel?token={cancel_token}\n\n"
            "如非您本人订阅，请点击上方取消链接取消本次订阅。\n\n"
            "Matinee\n")

    def _notify_body(self, sub: Subscription,
                     showtimes: list[Showtime]) -> str:
        incremental = sub.notify_mode == "incremental"
        head = ("您订阅的场次有新增开放购票" if incremental
                else "您订阅的场次已开放购票")
        lines = [f"{head}：{sub.cinema_name}《{sub.movie_title}》"
                 f"{sub.date_label} 以下场次可购：", ""]
        ordered = sorted(showtimes, key=lambda x: x.start_time)
        multi_day = len({s.start_time.date() for s in ordered}) > 1
        current_day = None
        for s in ordered:
            if multi_day and s.start_time.date() != current_day:
                current_day = s.start_time.date()
                lines.append(f"【{current_day.isoformat()}】")
            lines.append(f"- {s.describe()}")
            if s.seat_zone_info:
                lines.append(f"  {s.seat_zone_info}")
            for src in (s.sources or []):
                if src.get("booking_url"):
                    lines.append(
                        f"  购票（{src.get('label') or src.get('provider')}）："
                        f"{src['booking_url']}")
            if not s.sources and s.booking_url:
                lines.append(f"  购票：{s.booking_url}")
        reorder = (f"{self.config.public_base_url}/?"
                   + urlencode(sub.reorder_params()))
        if incremental:
            tail = ("此为增量通知订阅：订阅继续监测中，之后新增的"
                    "匹配场次会再发邮件通知（已通知过的场次不会"
                    "重复通知），直到目标日期过完或您取消订阅。"
                    "如需取消，可到订阅页「查询我的订阅」操作："
                    f"{self.config.public_base_url}/")
        else:
            tail = ("本次为一次性订阅，通知后已自动结束；"
                    "如需监测其他场次，可一键再订（已预填影院/电影/"
                    f"版本等条件）：{reorder}")
        lines += ["",
                  "热门场次座位售出较快，建议尽快前往购票页选座。",
                  tail, "", "Matinee"]
        return "\n".join(lines) + "\n"

    def next_poll_interval_seconds(self) -> int:
        """自适应轮询间隔：多因素分档，取最勤的一档。

        因素一「距目标日期」：>7 天 1800 秒；4-7 天 900 秒；
        2-3 天基准间隔；1 天内 120 秒。
        因素二「目标日期离已放票边界」：影院放票是滚动/分批推进的，
        目标日期只比当前已放到的最晚日期多 1 天时，下一次放票
        大概率直接就是它（哪怕距目标还有一周，如预售大片），
        故差 1 天 120 秒、差 2-3 天基准间隔、差 4-7 天 900 秒、
        更远 1800 秒。边界由每轮查询顺带记录（_horizons），
        尚未查到该片任何场次时只用因素一。
        无活跃订阅或关掉 adaptive_polling 时用基准间隔。
        """
        base = self.config.poll_interval_seconds
        if not self.config.adaptive_polling:
            return base
        subs = self.store.active()
        if not subs:
            return base

        def tier(days: int) -> int:
            if days <= 1:
                return 120
            if days <= 3:
                return base
            if days <= 7:
                return 900
            return 1800

        today = self.now().date()
        best = None
        for sub in subs:
            if sub.waiting_release:
                # 等定档的订阅不需要勤轮询，定档查询本身有节流
                best = 1800 if best is None else min(best, 1800)
                continue
            try:
                target = datetime.strptime(
                    sub.date_from or sub.date, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            cand = tier((target - today).days)
            for src in sub.sources:
                horizon = self._horizons.get(
                    (self._source_key(src), sub.movie_title))
                if horizon is not None:
                    cand = min(cand, tier((target - horizon).days))
            best = cand if best is None else min(best, cand)
        return best if best is not None else base

    # ---- 上映首日：定档跟踪 ----
    RELEASE_CHECK_SECONDS = 6 * 3600       # 等待定档时最勤查询间隔
    RELEASE_CHECK_NEAR_SECONDS = 3600      # 已落首日且临近时查改期

    def _refresh_release_dates(self, subs: list[Subscription],
                               force: bool = False) -> int:
        """刷新上映首日订阅的定档状态，返回有变化的订阅数。

        按猫眼电影 id（无 id 按片名）合并查询，节流见上；查询失败
        保持原状态等下一轮。上映日进入可订窗口（max_days_ahead）
        即把目标日期落到上映首日单日，之后走普通场次监测；改期
        （提前/延后/撤档）同步修正目标日期，延后出窗口则回到等待。
        定档时上映日已过（突发上映）落到今天，仍能赶上当天场次。
        """
        targets = [s for s in subs if s.mode == "release_day"]
        if not targets:
            return 0
        now = self.now()
        today = now.date()
        groups: dict[str, list[Subscription]] = {}
        for sub in targets:
            groups.setdefault(sub.movie_id or sub.movie_title,
                              []).append(sub)
        changed = 0
        for key, group in groups.items():
            near = any(
                s.date_from and self._parse_date(s.date_from)
                and (self._parse_date(s.date_from) - today).days <= 14
                for s in group)
            interval = (self.RELEASE_CHECK_NEAR_SECONDS if near
                        else self.RELEASE_CHECK_SECONDS)
            last = self._release_checked.get(key)
            if not force and last is not None and \
                    (now - last).total_seconds() < interval:
                continue
            self._release_checked[key] = now
            title = group[0].movie_title
            matched = None
            try:
                results = self._maoyan_search_movies(
                    title, 20, include_undated=True)
            except Exception as e:  # noqa: BLE001 - 转兜底链
                log.warning("上映首日定档查询失败 %r: %s，转兜底",
                            title, e)
                results = None
            for result in results or []:
                if key and str(result.get("id") or "") == key:
                    matched = result
                    break
            if matched is None:
                for result in results or []:
                    name = normalize(result.get("name") or "")
                    wanted = normalize(title)
                    if name and (name == wanted or wanted in name):
                        matched = result
                        break
            if matched is not None:
                release = self._parse_date(matched.get("release_date"))
            else:
                # 猫眼不可用/未命中：淘票票 openDay -> 豆瓣即将上映。
                # 兜底查不到不等于撤档，保持原状态等下一轮。
                release = self._fallback_release_date(group, title)
                if release is None:
                    log.warning("上映首日定档查询未命中 %r（id=%s）"
                                "且兜底无数据，保持原状态", title, key)
                    continue
                matched = {}
            for sub in group:
                if release is None:
                    new_from = new_to = ""
                elif release > today + timedelta(
                        days=self.config.max_days_ahead):
                    new_from = new_to = ""
                else:
                    new_from, new_to = self._release_window(
                        release, today, sub.include_preview)
                new_release = release.isoformat() if release else ""
                if (sub.release_date, sub.date_from, sub.date_to) == \
                        (new_release, new_from, new_to):
                    continue
                old_release = sub.release_date
                self.store.update(
                    sub.id, release_date=new_release, date=new_from,
                    date_from=new_from, date_to=new_to,
                    movie_id=str(matched.get("id") or sub.movie_id))
                log.info("上映首日定档更新 id=%s 《%s》上映日 %s -> %s，"
                         "目标日期 %s", sub.id[:8], title,
                         old_release or "待定档",
                         new_release or "待定档", new_from or "等待中")
                sub.release_date = new_release
                sub.date = sub.date_from = new_from
                sub.date_to = new_to
                changed += 1
                # 定档/改档/撤档发告知邮件（只在上映日本身变化时；
                # 仅进入可订窗口落日期不发，避免与开票通知重复打扰）
                if old_release != new_release:
                    self._send_release_change_mail(
                        sub, old_release, new_release)
        return changed

    def _fallback_release_date(
            self, group: list[Subscription],
            title: str) -> date | None:
        """猫眼搜索不可用时的定档兜底链。

        1) 淘票票排片 showVos.openDay：仅该影院已排片时有；
        2) 豆瓣「即将上映」页：仅近期待上映列表内有（实测
           2026-12-20 只有 11 条、覆盖约两周）。
        两者都查不到返回 None（不作撤档证据）。
        """
        for sub in group:
            for src in sub.sources:
                if src.get("provider") != "taopiaopiao":
                    continue
                try:
                    fetch = getattr(self._provider("taopiaopiao"),
                                    "fetch_release_date", None)
                    if fetch is None:
                        continue
                    found = self._parse_date(fetch(
                        str(src["cinema_id"]), title))
                except Exception as e:  # noqa: BLE001
                    log.warning("淘票票 openDay 兜底失败 %r: %s",
                                title, e)
                    continue
                if found is not None:
                    log.info("定档兜底命中（淘票票 openDay）%r -> %s",
                             title, found)
                    self._log_fallback("电影搜索/定档跟踪",
                                       "淘票票 openDay")
                    return found
        try:
            for name, release in self._douban_coming():
                if normalize(title) in normalize(name):
                    log.info("定档兜底命中（豆瓣即将上映）%r -> %s",
                             title, release)
                    self._log_fallback("电影搜索/定档跟踪",
                                       "豆瓣即将上映页")
                    return release
        except Exception as e:  # noqa: BLE001
            log.warning("豆瓣即将上映兜底失败 %r: %s", title, e)
        return None

    def _douban_coming(self) -> list[tuple[str, date]]:
        """豆瓣即将上映页 [(片名, 上映日)]，缓存 6 小时。

        页面只给「M月D日」，年份按与今天的距离推断（列表均为
        未来日期，跨年时月份小于当前月即下一年）。
        """
        now = self.now()
        cache = self._douban_coming_cache
        if cache and (now - cache[0]).total_seconds() < 6 * 3600:
            return cache[1]
        _, text, _ = self._http.request(
            "GET", "https://movie.douban.com/coming",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; "
                     "Win64; x64) AppleWebKit/537.36 Chrome/131.0 "
                     "Safari/537.36"})
        today = now.date()
        rows: list[tuple[str, date]] = []
        for month, day, name in re.findall(
                r"<td>\s*(\d+)月(\d+)日\s*</td>\s*<td>\s*"
                r"<a[^>]*>([^<]+)</a>", text):
            try:
                release = date(today.year, int(month), int(day))
            except ValueError:
                continue
            if (today - release).days > 180:
                release = date(today.year + 1, int(month), int(day))
            rows.append((name.strip(), release))
        self._douban_coming_cache = (now, rows)
        return rows

    def _send_release_change_mail(self, sub: Subscription,
                                  old_release: str,
                                  new_release: str) -> None:
        """上映首日订阅定档/改档/撤档告知；发送失败只记日志，
        不阻塞监测（状态已落库，不重试以免重复告知）。"""
        if not old_release and new_release:
            subject = (f"【Matinee】《{sub.movie_title}》已定档"
                       f" {new_release}，将监测上映首日场次")
            what = f"已定档，上映日为 {new_release}"
        elif old_release and not new_release:
            subject = (f"【Matinee】《{sub.movie_title}》档期变更："
                       "上映日待定，订阅继续等待")
            what = f"原上映日 {old_release} 已撤档，现为待定档"
        else:
            subject = (f"【Matinee】《{sub.movie_title}》档期变更："
                       f"上映日改为 {new_release}")
            what = f"上映日由 {old_release} 改为 {new_release}"
        if sub.waiting_release:
            follow = ("进入可订窗口后将自动监测"
                      f"{'含提前点映的' if sub.include_preview else ''}"
                      "上映首日场次，开票即邮件通知您。")
        else:
            follow = (f"已开始监测{sub.date_label}的场次，"
                      "开票即邮件通知您。")
        body = (
            f"您好，您订阅的《{sub.movie_title}》{what}。\n\n"
            f"  {sub.describe()}\n\n{follow}\n"
            "如需修改或取消订阅，可到订阅页「查询我的订阅」操作："
            f"{self.config.public_base_url}/\n\nMatinee\n")
        try:
            self.mailer.send(sub.email, subject, body)
        except MailError as e:
            self.store.log_notification(
                subscription_id=sub.id, email=sub.email,
                kind="release", status="error", detail=str(e),
                now=self.now())
            log.error("定档告知邮件失败 id=%s email=%s: %s",
                      sub.id[:8], sub.email, e)
            return
        self.store.log_notification(
            subscription_id=sub.id, email=sub.email, kind="release",
            status="ok", detail=subject, now=self.now())
        log.info("定档告知已发送 id=%s %s -> %s",
                 sub.id[:8], old_release or "待定档",
                 new_release or "待定档")

    # ---- 合并监测一轮 ----
    def check_once(self) -> dict:
        now = self.now()
        cleaned = self.store.cleanup(
            now, self.config.verify_ttl_hours,
            self.config.verified_pair_ttl_days,
            self.config.retention_days)
        subs = self.store.active()
        stats = {"active": len(subs), "sources_fetched": 0,
                 "notified": 0, "mail_errors": 0, "source_errors": 0,
                 "release_waiting": 0, "release_updated": 0,
                 **cleaned}
        if not subs:
            return stats
        stats["release_updated"] = self._refresh_release_dates(subs)
        stats["waiting_reminded"] = self._send_waiting_reminders(subs)
        subs = [s for s in subs if not s.waiting_release]
        stats["release_waiting"] = stats["active"] - len(subs)
        if not subs:
            log.info("web 监测一轮: %s", stats)
            return stats

        # 按数据源分组：同一数据源只查一次（日期范围取组内并集）
        groups: dict[str, dict] = {}
        for sub in subs:
            for src in sub.sources:
                key = self._source_key(src)
                group = groups.setdefault(key, {"source": src, "subs": []})
                group["subs"].append(sub)

        fetched: dict[str, list[Showtime] | None] = {}
        for key, group in groups.items():
            fetched[key] = self._fetch_source(group["source"], group["subs"])
            stats["sources_fetched"] += 1
            if fetched[key] is None:
                stats["source_errors"] += 1

        for key, shows in fetched.items():
            for s in shows or []:
                d = s.start_time.date()
                hk = (key, s.movie_title)
                if hk not in self._horizons or d > self._horizons[hk]:
                    self._horizons[hk] = d

        self._record_observations(subs, fetched, now)
        for sub in subs:
            matched = self._new_showtimes(
                sub, self._match_for_sub(sub, fetched))
            if not matched:
                continue
            if sub.seat_zone:
                self._enrich_seat_zone(sub, matched)
            result = self._try_notify(sub, matched, now)
            if result == "notified":
                stats["notified"] += 1
            elif result == "mail_error":
                stats["mail_errors"] += 1
        log.info("web 盯盘一轮: %s", stats)
        return stats

    def _record_observations(
            self, subs: list[Subscription],
            fetched: dict[str, list[Showtime] | None],
            now: datetime) -> None:
        """把本轮查询结果记为放票观测（只记有订阅盯的组合）。

        每条订阅的每个数据源、目标范围内每一天记一个状态：
        absent/present/on_sale。多个订阅盯同一组合时合并取最强
        状态。数据源查询失败（None）不记，避免把故障记成未放票。
        记录失败只记日志，不影响通知主流程。
        """
        rank = {"absent": 0, "present": 1, "on_sale": 2}
        best: dict[tuple, tuple[str, dict, str]] = {}
        for sub in subs:
            start = self._parse_date(sub.date_from)
            end = self._parse_date(sub.date_to)
            if start is None or end is None:
                continue
            wanted = normalize(sub.movie_title)
            for src in sub.sources:
                shows = fetched.get(self._source_key(src))
                if shows is None:
                    continue
                day = start
                while day <= end:
                    state = "absent"
                    for show in shows:
                        if show.start_time.date() != day:
                            continue
                        title = normalize(show.movie_title)
                        if wanted not in title and title not in wanted:
                            continue
                        state = ("on_sale" if show.status
                                 == ShowtimeStatus.ON_SALE
                                 else "present")
                        if state == "on_sale":
                            break
                    key = (src["provider"], str(src["cinema_id"]),
                           sub.movie_title, day.isoformat())
                    if key not in best or \
                            rank[state] > rank[best[key][0]]:
                        best[key] = (state, src, sub.cinema_name)
                    day += timedelta(days=1)
        for (provider, cinema_id, title, show_date), \
                (state, src, cinema_name) in best.items():
            try:
                self.store.record_observation(
                    provider=provider, cinema_id=cinema_id,
                    cinema_name=src.get("cinema_name") or cinema_name,
                    movie_title=title, show_date=show_date,
                    state=state, now=now)
            except Exception:  # noqa: BLE001 - 观测不拖垮通知
                log.exception("放票观测记录失败 %s:%s %s %s",
                              provider, cinema_id, title, show_date)

    @staticmethod
    def _showtime_key(sub: Subscription, s: Showtime) -> str:
        """增量通知去重标识：影院 + 片名/开场时间/影厅（canonical
        key 去掉版本大类——同一影厅同一时间只有一场，版本标注
        差异不应让同一场被当成新增重复通知）。"""
        return sub.cinema_name + "|" + canonical_key(s).rsplit("|", 1)[0]

    def _new_showtimes(self, sub: Subscription,
                       matched: list[Showtime]) -> list[Showtime]:
        """增量模式只留未通知过的场次；一次性模式原样返回。"""
        if sub.notify_mode != "incremental" or not sub.notified_keys:
            return matched
        seen = set(sub.notified_keys)
        return [s for s in matched
                if self._showtime_key(sub, s) not in seen]

    def _try_notify(self, sub: Subscription,
                    matched: list[Showtime], now: datetime) -> str:
        """发通知邮件；一次性模式通知后结束，增量模式记录已通知
        场次后继续监测。

        返回 "notified" / "mail_error"（保持 active 下轮重试）/
        "skipped"（已被即时检查/轮询另一方处理或已取消）/
        "no_new"（增量模式无新增场次）。
        锁内复查状态与已通知集合，防即时检查与轮询重复发信。
        """
        with self._notify_lock:
            current = self.store.get(sub.id)
            if current is None or current.status != "active":
                return "skipped"
            incremental = current.notify_mode == "incremental"
            if incremental:
                matched = self._new_showtimes(current, matched)
                if not matched:
                    return "no_new"
            subject = (
                f"【Matinee】《{sub.movie_title}》新增场次开放购票："
                f"{sub.date_label} · {sub.cinema_name}"
                if incremental else
                f"【Matinee】《{sub.movie_title}》已开放购票："
                f"{sub.date_label} · {sub.cinema_name}")
            try:
                self.mailer.send(
                    sub.email, subject, self._notify_body(sub, matched))
            except MailError as e:
                self.store.log_notification(
                    subscription_id=sub.id, email=sub.email,
                    kind="notify", status="error", detail=str(e),
                    now=now)
                log.error("通知邮件失败，订阅保持 active 下轮重试 "
                          "id=%s email=%s: %s", sub.id[:8], sub.email, e)
                return "mail_error"
            summary = "；".join(s.describe() for s in matched[:5])
            if incremental:
                keys = list(current.notified_keys)
                for s in matched:
                    key = self._showtime_key(current, s)
                    if key not in keys:
                        keys.append(key)
                self.store.update(
                    sub.id, notified_at=now.isoformat(),
                    notified_summary=summary,
                    notified_keys_json=json.dumps(
                        keys, ensure_ascii=False))
                sub.notified_keys = keys
            else:
                self.store.update(sub.id, status="done",
                                  notified_at=now.isoformat(),
                                  notified_summary=summary)
            self.store.log_notification(
                subscription_id=sub.id, email=sub.email, kind="notify",
                status="ok", detail=summary, now=now)
            log.info("订阅已通知%s id=%s email=%s 场次=%d",
                     "（增量，继续监测）" if incremental else "并完成",
                     sub.id[:8], sub.email, len(matched))
            return "notified"

    @staticmethod
    def _source_key(src: dict) -> str:
        return "|".join([src["provider"], str(src["cinema_id"]),
                         json.dumps(src.get("provider_options") or {},
                                    sort_keys=True)])

    def _fetch_source(self, src: dict,
                      subs: list[Subscription]) -> list[Showtime] | None:
        """查一个数据源在组内日期并集内的全部场次；失败返回 None。

        每次查询结果都记入数据源健康状态：连续失败达阈值给
        admin_email 发告警（只发一次），恢复后重置并可发恢复通知。
        """
        start = datetime.combine(
            min(datetime.strptime(s.date_from, "%Y-%m-%d").date()
                for s in subs),
            time.min, tzinfo=self.tz)
        end = datetime.combine(
            max(datetime.strptime(s.date_to, "%Y-%m-%d").date()
                for s in subs),
            time(23, 59, 59), tzinfo=self.tz)
        watch = Watch(
            id=f"web-{src['provider']}-{src['cinema_id']}",
            movie=MovieFilter(title=""), start=start, end=end,
            sources=[Source(provider=src["provider"],
                            cinema_id=str(src["cinema_id"]),
                            cinema_name=src.get("cinema_name", ""),
                            provider_options=dict(
                                src.get("provider_options") or {}),
                            label=src.get("label", ""))],
            cinema_name=src.get("cinema_name", ""))
        try:
            provider = self._provider(src["provider"])
            showtimes = provider.fetch_showtimes(watch)
        except Exception as e:  # noqa: BLE001 - 单源失败不拖垮其他订阅
            log.warning("数据源 %s:%s 查询失败: %s",
                        src["provider"], src["cinema_id"], e)
            self._record_source_result(src, ok=False, error=str(e))
            return None
        log.info("数据源 %s:%s 场次 %d（供 %d 个订阅共用）",
                 src["provider"], src["cinema_id"],
                 len(showtimes), len(subs))
        self._record_source_result(src, ok=True)
        return showtimes

    def _record_source_result(self, src: dict, *, ok: bool,
                              error: str = "") -> None:
        """更新数据源健康状态，必要时发失败告警/恢复通知。

        告警邮件发送失败不影响轮询，且不标记已告警（下一轮失败
        时重试）；未配 admin_email 只记日志。
        """
        now = self.now()
        key = self._source_key(src)
        prev = self.store.get_source_health(key) or {}
        label = src.get("label") or src["provider"]
        name = src.get("cinema_name") or ""
        base = {"provider": src["provider"],
                "cinema_id": str(src["cinema_id"]),
                "label": f"{label} {name}".strip(),
                "last_checked_at": now.isoformat()}
        if ok:
            was_alerted = bool(prev.get("alerted"))
            failures_before = int(prev.get("consecutive_failures") or 0)
            self.store.upsert_source_health(
                key, **base, consecutive_failures=0, last_error="",
                last_success_at=now.isoformat(), alerted=0)
            if was_alerted and self.config.admin_email:
                self._send_admin_mail(
                    f"【Matinee】数据源已恢复：{base['label']}",
                    f"数据源 {src['provider']}:{src['cinema_id']}"
                    f"（{base['label']}）已恢复正常查询。\n"
                    f"此前连续失败 {failures_before} 轮，"
                    f"恢复时间 {now.strftime('%Y-%m-%d %H:%M:%S')}。\n\n"
                    "Matinee\n", kind="recovery")
            return
        failures = int(prev.get("consecutive_failures") or 0) + 1
        alerted = bool(prev.get("alerted"))
        threshold = self.config.failure_alert_threshold
        if failures >= threshold and not alerted:
            if self.config.admin_email:
                sent = self._send_admin_mail(
                    f"【Matinee】数据源连续失败告警：{base['label']}",
                    f"数据源 {src['provider']}:{src['cinema_id']}"
                    f"（{base['label']}）已连续失败 {failures} 轮"
                    f"（阈值 {threshold} 轮）。\n"
                    f"最近错误：{error[:300]}\n"
                    f"时间：{now.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                    "该数据源的订阅暂时查不到新场次，其他数据源不受"
                    "影响；恢复后会再发一封恢复通知。\n\nMatinee\n",
                    kind="alert")
                alerted = sent  # 发失败则下一轮再试，不算已告警
            else:
                log.warning("数据源 %s:%s 连续失败 %d 轮（未配 "
                            "admin_email，只记日志）",
                            src["provider"], src["cinema_id"], failures)
                alerted = True
        self.store.upsert_source_health(
            key, **base, consecutive_failures=failures,
            last_error=error[:500], alerted=1 if alerted else 0)

    def _send_admin_mail(self, subject: str, body: str, *,
                         kind: str) -> bool:
        try:
            self.mailer.send(self.config.admin_email, subject, body)
        except MailError as e:
            self.store.log_notification(
                email=self.config.admin_email, kind=kind,
                status="error", detail=str(e), now=self.now())
            log.error("管理员告警邮件发送失败（不影响轮询）: %s", e)
            return False
        self.store.log_notification(
            email=self.config.admin_email, kind=kind, status="ok",
            detail=subject, now=self.now())
        return True

    def _sub_watch(self, sub: Subscription) -> Watch:
        # 日期范围整段放行，开场时间窗按天在 _match_for_sub 里过滤
        # （多日时不能把中间几天的凌晨也算进时间窗）
        start = datetime.combine(
            datetime.strptime(sub.date_from, "%Y-%m-%d").date(),
            time.min, tzinfo=self.tz)
        end = datetime.combine(
            datetime.strptime(sub.date_to, "%Y-%m-%d").date(),
            time(23, 59, 59), tzinfo=self.tz)
        return Watch(
            id=sub.id, movie=MovieFilter(title=sub.movie_title),
            start=start, end=end,
            sources=[Source(provider=s["provider"],
                            cinema_id=str(s["cinema_id"]),
                            cinema_name=s.get("cinema_name", ""),
                            provider_options=dict(
                                s.get("provider_options") or {}),
                            label=s.get("label", ""))
                     for s in sub.sources],
            cinema_name=sub.cinema_name,
            version_keywords=sub.version_keywords,
            language_keywords=sub.language_keywords,
            seat_zone=sub.seat_zone or None)

    @staticmethod
    def _parse_hhmm(value: str, default: time) -> time:
        if not value:
            return default
        hour, minute = value.split(":")
        return time(int(hour), int(minute))

    def _match_for_sub(self, sub: Subscription,
                       fetched: dict[str, list[Showtime] | None]
                       ) -> list[Showtime]:
        watch = self._sub_watch(sub)
        candidates: list[Showtime] = []
        for src in sub.sources:
            showtimes = fetched.get(self._source_key(src))
            if not showtimes:
                continue
            label = src.get("label") or src["provider"]
            for original in showtimes:
                # 深拷贝：同一批场次被多个订阅共用，enrichment 不能串扰
                s = copy.deepcopy(original)
                s.sources = [{
                    "source_id": f"{src['provider']}:{src['cinema_id']}",
                    "provider": src["provider"], "label": label,
                    "cinema_id": str(src["cinema_id"]),
                    "cinema_name": s.cinema_name or src.get("cinema_name", ""),
                    "booking_url": s.booking_url,
                    "showtime_id": s.showtime_id,
                    "status": s.status.value,
                }]
                candidates.append(s)
        time_from = self._parse_hhmm(sub.time_from, time.min)
        time_to = self._parse_hhmm(sub.time_to, time(23, 59, 59))
        matched = [s for s in merge_showtimes(candidates)
                   if s.status == ShowtimeStatus.ON_SALE
                   and showtime_matches(watch, s)
                   and time_from <= s.start_time.time() <= time_to]
        return sorted(matched, key=lambda s: s.start_time)

    def _enrich_seat_zone(self, sub: Subscription,
                          showtimes: list[Showtime]) -> None:
        """给将通知的场次补座位区域信息（失败/不支持照常通知）。"""
        zone = parse_seat_zone(sub.seat_zone)
        for s in showtimes:
            candidates: list[str] = []
            for name in ([(s.seat_map_ref or {}).get("provider"), s.provider]
                         + [src.get("provider") for src in s.sources]):
                if name and name not in candidates:
                    candidates.append(name)
            seats, error = None, None
            for name in candidates:
                try:
                    fetch = getattr(self._provider(name),
                                    "fetch_seat_map", None)
                    if not callable(fetch):
                        continue
                    seats = fetch(s)
                except Exception as e:  # noqa: BLE001
                    error = str(e) or type(e).__name__
                    seats = None
                    continue
                if seats is not None:
                    error = None
                    break
            if seats is not None:
                s.seat_zone_info, s.seat_zone_summary = summarize_zone(
                    seats, zone)
            elif error:
                s.seat_zone_info = (f"目标区域 {zone.label}："
                                    f"座位信息查询失败（{error}）")
            else:
                s.seat_zone_info = (f"目标区域 {zone.label}："
                                    "数据源无座位图信息")
