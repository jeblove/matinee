"""淘票票插件：一个插件覆盖淘票票上几乎所有影院。

数据来源：淘票票移动站 mtop 网关（免登录，2026-12-13 实测）
- 排片：mtop.film.MtopScheduleAPI.getNewCinemaSchedules v2.0
  参数 {"cinemaId": <影院id>, "platform": 8}，一次返回该影院全部
  影片、全部日期的场次（showVos + showScheduleMap），本地按时间过滤。
  未放票的日期不会出现，即「目标日期+片名出现」= 已放票。
- 找影院：mtop.film.MtopSearchAPI.searchCinemas v7.5
  参数 {"keyword", "platform": 8, "latitude", "longitude", "cityCode"}，
  cityCode 为国标行政区划码（如广州 440100），经纬度填城市中心即可。
  也可用 CLI：python -m cinema_watcher search taopiaopiao 示例影城 --city-id 440100

mtop H5 签名（阿里系长期公开的网关协议，无需账号）：
1. 首次请求返回 FAIL_SYS_TOKEN_EMPTY 并下发 _m_h5_tk/_m_h5_tk_enc cookie；
2. sign = md5(token & t & appKey & data)，appKey 为公开值 12574478，
   token 为 _m_h5_tk cookie 值下划线前一段；
3. 带 cookie 重发即成功。token 过期时服务端再下发新 cookie，
   本插件自动重走一遍（最多重试 2 次）。

配置方式（二选一）：
1. cinema.id 直接填淘票票影院 id（纯数字），如 "30001"。
2. cinema.id 填影院名关键词，并在 provider_options 里填 city_code
   （国标码），可选 latitude/longitude，插件先搜索解析成 id。

注意：
- 票价为明文（分），tradePrice/100 即通知显示价；未登录时是未享受
  优惠的价格（响应含 noLoginTip），可能高于官网/登录价，仅供参考。
- showVersion 把语言与版本合并在一个字段（如「原版 IMAX2D」），
  本插件按已知语言词拆分；拆不出的整体放 version，匹配层会回退
  到原始文本找关键词。
- 无余票数、无座位图（座位接口需登录态），语义与猫眼线一致：
  余票/区域信息靠官网线补，缺失时通知照常发出并注明。
- sellFlag 实测可购场次为 0；非 0 视为不可购（停售/售罄样本未
  实测到，如发现映射不准，改 _status() 一处即可）。
- 这是非公开接口，api 名/版本号可能随前端发版变更（可用
  provider_options 的 schedule_api_version/search_api_version 覆盖）；
  轮询间隔别太短（建议 >=120 秒），避免触发风控。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta

from ..config import Watch
from ..http_client import ProviderError
from ..models import Showtime, ShowtimeStatus
from .base import CinemaProvider

log = logging.getLogger(__name__)

_GATEWAY = "https://acs.m.taopiaopiao.com/h5"
_APP_KEY = "12574478"  # mtop H5 公开 appKey
_SCHEDULE_API = "mtop.film.MtopScheduleAPI.getNewCinemaSchedules"
_SEARCH_API = "mtop.film.MtopSearchAPI.searchCinemas"
_HEADERS = {
    "Referer": "https://m.taopiaopiao.com/",
    "Accept": "application/json",
}
# showVersion 里的语言词（拆分用，长词在前避免子串误拆）
_LANGUAGE_WORDS = [
    "原版", "国语", "普通话", "英语", "英文", "粤语", "广东话",
    "日语", "韩语", "法语", "德语", "俄语", "西班牙语", "泰语",
    "印度语", "中文",
]
_COOKIE_RE = re.compile(r"(_m_h5_tk(?:_enc)?)=([^;\s]+)")


class TaopiaopiaoProvider(CinemaProvider):
    name = "taopiaopiao"
    display_name = "淘票票（覆盖全国影院）"
    source_label = "淘票票"

    def __init__(self, http, tz):
        super().__init__(http, tz)
        self._cookies: dict[str, str] = {}  # _m_h5_tk / _m_h5_tk_enc

    # ---- mtop 网关调用（签名 + cookie token 自动续期）----
    def _mtop(self, api: str, version: str, payload: dict) -> dict:
        data = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":"))
        last_ret = ""
        for _ in range(3):
            t = str(int(time.time() * 1000))
            token = self._cookies.get("_m_h5_tk", "").split("_")[0]
            sign = hashlib.md5(
                f"{token}&{t}&{_APP_KEY}&{data}".encode()).hexdigest()
            headers = dict(_HEADERS)
            if self._cookies:
                headers["Cookie"] = "; ".join(
                    f"{k}={v}" for k, v in self._cookies.items())
            _, text, resp_headers = self.http.request(
                "GET", f"{_GATEWAY}/{api}/{version}/",
                params={"jsv": "2.7.2", "appKey": _APP_KEY, "t": t,
                        "sign": sign, "api": api, "v": version,
                        "type": "originaljson", "dataType": "json",
                        "data": data},
                headers=headers)
            # 服务端下发/刷新 token cookie 时保存（同名头已换行合并）
            for name, value in _COOKIE_RE.findall(
                    resp_headers.get("Set-Cookie", "")):
                self._cookies[name] = value
            try:
                body = json.loads(text)
            except json.JSONDecodeError as e:
                raise ProviderError(
                    f"淘票票 {api} 返回的不是 JSON: {text[:300]!r}") from e
            ret = (body.get("ret") or [""])[0]
            if ret.startswith("SUCCESS"):
                return (body.get("data") or {}).get("returnValue") or {}
            last_ret = ret
            if "TOKEN" not in ret and "SESSION" not in ret:
                break
            # token 为空/过期：已拿到新 cookie，带上重发
        raise ProviderError(f"淘票票 {api} 调用失败: {last_ret}")

    # ---- 影院搜索（供 CLI、按名配置与网页版补源使用）----
    def search_cinemas(self, keyword: str, city_code: int | str,
                       latitude: str = "", longitude: str = "",
                       api_version: str = "7.5") -> list[dict]:
        """按名搜影院。返回 [{id, nm, addr, city, schedule_count}]，
        字段名与猫眼 search_cinemas 对齐（id/nm/addr），CLI 通用。"""
        rv = self._mtop(_SEARCH_API, api_version, {
            "keyword": keyword, "platform": 8,
            "latitude": str(latitude or ""), "longitude": str(longitude or ""),
            "cityCode": str(city_code)})
        result = []
        for item in rv.get("cinemas") or []:
            if not item.get("cinemaId"):
                continue
            result.append({
                "id": str(item["cinemaId"]),
                "nm": item.get("cinemaName") or "",
                "addr": item.get("address") or "",
                "city": item.get("city") or "",
                "schedule_count": item.get("scheduleCount") or 0,
            })
        return result

    def _resolve_cinema_id(self, watch: Watch) -> str:
        cid = str(watch.cinema_id).strip()
        if cid.isdigit():
            return cid
        opts = watch.provider_options
        city_code = opts.get("city_code")
        if city_code is None:
            raise ProviderError(
                "taopiaopiao 按影院名配置时需要在 provider_options 里填 "
                "city_code（国标行政区划码，如广州=440100），或把 "
                "cinema.id 直接填淘票票影院数字 id")
        results = self.search_cinemas(
            cid, city_code,
            latitude=str(opts.get("latitude") or ""),
            longitude=str(opts.get("longitude") or ""),
            api_version=str(opts.get("search_api_version") or "7.5"))
        if not results:
            raise ProviderError(
                f"淘票票在 city_code={city_code} 没搜到影院 {cid!r}")
        first = results[0]
        log.info("taopiaopiao 影院名 %r 解析为 id=%s %s",
                 cid, first["id"], first["nm"])
        return first["id"]

    @staticmethod
    def _split_version(show_version: str) -> tuple[str, str]:
        """「原版 IMAX2D」-> (语言=原版, 版本=IMAX2D)。"""
        text = (show_version or "").strip()
        for word in _LANGUAGE_WORDS:
            if word in text:
                version = text.replace(word, " ").strip()
                version = re.sub(r"\s+", " ", version)
                return word, version
        return "", text

    @staticmethod
    def _status(item: dict) -> ShowtimeStatus:
        if item.get("sellFlag") == 0:
            return ShowtimeStatus.ON_SALE
        return ShowtimeStatus.NOT_ON_SALE

    def fetch_release_date(self, cinema_id: str,
                           movie_title: str) -> str:
        """从排片响应 showVos 的 openDay 取上映日（YYYY-MM-DD）。

        淘票票没有电影搜索接口（2026-12-20 实测多个候选 API 名
        均不存在），这是定档跟踪的后段兜底：仅当该影院已排了
        这部片时才有数据，未排片/未定档返回空串。
        """
        from ..matching import normalize
        rv = self._mtop(_SCHEDULE_API, "2.0", {
            "cinemaId": int(cinema_id), "platform": 8})
        wanted = normalize(movie_title)
        for show in rv.get("showVos") or []:
            title = normalize(show.get("showName") or "")
            if wanted and (wanted in title or title in wanted):
                return str(show.get("openDay") or "")[:10]
        return ""

    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        cinema_id = self._resolve_cinema_id(watch)
        version = str(watch.provider_options.get(
            "schedule_api_version") or "2.0")
        rv = self._mtop(_SCHEDULE_API, version, {
            "cinemaId": int(cinema_id), "platform": 8})
        cinema_vo = rv.get("cinemaVo") or {}
        cinema_name = cinema_vo.get("cinemaName") or watch.cinema_name
        booking_url = cinema_vo.get("cinemaDetailUrl") or (
            "https://m.taopiaopiao.com/movies/cinemas/detail.html"
            f"?cinemaid={cinema_id}")
        titles = {str(s.get("showId")): s.get("showName") or ""
                  for s in rv.get("showVos") or []}
        # 接口一次返回全部日期，只保留 watch 时间范围前后各一天内的，
        # 避免状态文件塞满无关场次（精确过滤由核心匹配层做）
        lo = watch.start - timedelta(days=1)
        hi = watch.end + timedelta(days=1)
        result: list[Showtime] = []
        for show_id, days in (rv.get("showScheduleMap") or {}).items():
            title = titles.get(str(show_id), "")
            for day in days or []:
                for item in day.get("scheduleVos") or []:
                    try:
                        start = datetime.strptime(
                            item.get("showTime") or "",
                            "%Y-%m-%d %H:%M:%S").replace(tzinfo=self.tz)
                    except ValueError:
                        log.warning("taopiaopiao 场次时间解析失败: %r",
                                    item.get("showTime"))
                        continue
                    if not (lo <= start <= hi):
                        continue
                    language, ver = self._split_version(
                        item.get("showVersion") or "")
                    price = item.get("tradePrice")
                    result.append(Showtime(
                        provider=self.name,
                        cinema_id=cinema_id,
                        cinema_name=cinema_name,
                        movie_title=title,
                        movie_id=str(show_id),
                        showtime_id=str(item.get("scheduleId") or ""),
                        start_time=start,
                        hall_name=item.get("hallName") or "",
                        version=ver,
                        language=language,
                        price=(price / 100 if isinstance(price, (int, float))
                               and price > 0 else None),
                        status=self._status(item),
                        booking_url=booking_url,
                        raw={k: item.get(k) for k in (
                            "showTime", "hallName", "hallType",
                            "showVersion", "sellFlag", "oriPrice",
                            "cinemaPrice", "tradePrice")
                            if item.get(k) not in (None, "")},
                    ))
        return result
