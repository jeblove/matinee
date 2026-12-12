"""万达影城官网插件：万达电影 H5/小程序同源接口（免登录，带签名）。

数据来源（2026-12-12 实测，签名复现成功）：
- 排片：GET https://cinema-api-prd-mx.wandafilm.com/showtime/by_cinema.api
  ?cinemaId=<storeId>&json=true，一次返回该影院全部影片、全部日期。
  未放票的日期不会出现在响应里，即「目标日期+片名出现」= 已放票。
  注意：前端 JS 里写的 ticket-api-prd-mx 域名同路径签名恒 403，
  必须走 cinema-api-prd-mx 域；base_url 可在 provider_options 里改，
  方便官方封堵/换域时切换。
- 找影院：GET .../cinema/by_locationid.api?locationId=<城市id>
  &lon=0&lat=0&json=true，返回该城市万达影院列表（含 storeId）。
  例：东莞 locationId=358。
  注意 locationId 是万达自己的城市 id，与猫眼 cityId 不是一回事
  （东莞猫眼 cityId=91）。
  也可用 CLI：python3 -m cinema_watcher search wanda 示例IMAXGT --city-id 358
  （--city-id 在这里填的是万达 locationId）。
- 签名：clientKey 为前端公开常量；GET 的 check =
  MD5("Wanda"+"1_3"+clientKey+ts毫秒+path+"?"+querystring)，
  querystring 必须是实际发送的查询串（参数顺序/编码一致，json=true
  放最后），签名与请求头 MX-API 一起发（heigth 是官方拼写错误，照抄）。

配置方式（二选一）：
1. cinema.id 直接填万达 storeId（纯数字），如示例商场店 "3001"。
2. cinema.id 填影院名关键词，并在 provider_options 里填 location_id，
   插件会先搜索解析成 storeId（取第一个名称包含关键词的结果）。

注意：
- seatCount 字段实测恒为 0 不可用，本插件不填余票/总座，
  也不提供座位图（fetch_seat_map 不实现），座位区域自动降级；
  与猫眼双线合并时通知不带余票/区域信息，不影响放票触发。
- status 实测全为 1，按可购处理；其余值保守记 UNKNOWN
  （无售罄样本，如发现映射不准改 _status() 一处即可）。
- 语言标注与猫眼不同：万达写「英文」，猫眼写「英语」；
  匹配层做了同义词归一化（英文↔英语、国语↔普通话等），
  用户填任一写法双线都能命中。
- 这是非公开接口，签名/域名可能被官方调整；轮询间隔别太短
  （建议 >=300 秒）。单源失败抛 ProviderError，双线下不影响猫眼线。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from ..config import Watch
from ..http_client import ProviderError
from ..models import Showtime, ShowtimeStatus
from .base import CinemaProvider

log = logging.getLogger(__name__)

BASE = "https://cinema-api-prd-mx.wandafilm.com"
# 前端公开常量（H5 JS 里明文下发），签名用
CLIENT_KEY = ("B3AA12B0145E1982F282BEDD8A3305B89A9811280C0B8CC3A6A60D81022"
              "E4903")
SALE_SUBJECT_CODE = "Wanda"
C_CODE = "1_3"
APP_ID = "3"
BOOKING_URL = "https://m.wandacinemas.com/"


def sign(path: str, querystring: str, ts_ms: int) -> str:
    """万达接口 GET 签名 check。

    MD5(saleSubjectCode + cCode + clientKey + ts + path + "?" + querystring)，
    querystring 必须与实际发送的查询串逐字一致。
    """
    raw = (f"{SALE_SUBJECT_CODE}{C_CODE}{CLIENT_KEY}{ts_ms}"
           f"{path}?{querystring}")
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def mx_api_header(path: str, querystring: str, ts_ms: int) -> str:
    """MX-API 请求头（JSON 字符串）。heigth 为官方拼写错误，照抄。"""
    return json.dumps({
        "ver": "7.0.0",
        "sCode": SALE_SUBJECT_CODE,
        "width": 1280,
        "json": True,
        "cCode": C_CODE,
        "check": sign(path, querystring, ts_ms),
        "ts": ts_ms,
        "heigth": 720,
        "appId": APP_ID,
    }, separators=(",", ":"))


class WandaProvider(CinemaProvider):
    name = "wanda"
    display_name = "万达影城官网"
    source_label = "万达官网"

    # ---- 带签名请求 ----
    def _get(self, base_url: str, path: str,
             params: list[tuple[str, object]]) -> dict:
        # json=true 固定放最后；查询串先拼好再签名，保证与实际发送一致
        pairs = [(k, str(v)) for k, v in params] + [("json", "true")]
        querystring = urllib.parse.urlencode(pairs)
        ts_ms = int(time.time() * 1000)
        url = f"{base_url.rstrip('/')}{path}?{querystring}"
        data = self.http.get_json(url, headers={
            "MX-API": mx_api_header(path, querystring, ts_ms),
            "Accept": "application/json",
            "Referer": "https://m.wandacinemas.com/",
        })
        if not isinstance(data, dict):
            raise ProviderError(f"万达接口返回结构异常: {str(data)[:200]!r}")
        return data

    @staticmethod
    def _base_url(options: dict | None) -> str:
        return str((options or {}).get("base_url") or BASE)

    # ---- 影院搜索（供 CLI 与按名配置使用）----
    def search_cinemas(self, keyword: str, location_id: int | str,
                       base_url: str = "") -> list[dict]:
        """按城市 locationId 列万达影院，再按关键词过滤名称。

        返回 [{id, name, nm, addr}]（nm 与猫眼 search 返回格式对齐，
        CLI search 命令统一打印 id/nm/addr）。
        """
        data = self._get(base_url or BASE, "/cinema/by_locationid.api", [
            ("locationId", location_id), ("lon", 0), ("lat", 0)])
        keyword = (keyword or "").strip()
        result = []
        for item in self._cinema_items(data):
            name = str(item.get("cinemaName") or item.get("storeName")
                       or item.get("name") or item.get("nm") or "").strip()
            store_id = item.get("storeId", item.get("cinemaId",
                                                     item.get("id")))
            if store_id is None or not name:
                continue
            if keyword and keyword not in name:
                continue
            result.append({
                "id": str(store_id),
                "name": name,
                "nm": name,
                "addr": str(item.get("address") or item.get("addr")
                            or item.get("cinemaAddress") or ""),
            })
        return result

    @staticmethod
    def _cinema_items(data: dict) -> list[dict]:
        """从响应里找出影院列表（data 可能是 list 或含列表字段的 dict）。"""
        payload = data.get("data", data)
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)]
        if isinstance(payload, dict):
            for key in ("cinemaList", "storeList", "list", "cinemas",
                        "stores"):
                value = payload.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
            # 兜底：dict 里第一个「元素含 storeId 的 list」
            for value in payload.values():
                if isinstance(value, list) and any(
                        isinstance(x, dict) and "storeId" in x
                        for x in value):
                    return [x for x in value if isinstance(x, dict)]
        return []

    def _resolve_store_id(self, watch: Watch) -> str:
        cid = str(watch.cinema_id).strip()
        if cid.isdigit():
            return cid
        options = watch.provider_options
        location_id = options.get("location_id", options.get("city_id"))
        if location_id is None:
            raise ProviderError(
                "wanda 按影院名配置时需要在 provider_options 里填 "
                "location_id（万达城市 id，如东莞=358，与猫眼 cityId "
                "不同），或把 cinema.id 直接填万达 storeId 数字")
        results = self.search_cinemas(
            cid, location_id, base_url=self._base_url(options))
        if not results:
            raise ProviderError(
                f"万达在 location_id={location_id} 没搜到影院 {cid!r}")
        first = results[0]
        log.info("wanda 影院名 %r 解析为 storeId=%s %s",
                 cid, first["id"], first["name"])
        return first["id"]

    @staticmethod
    def _status(item: dict) -> ShowtimeStatus:
        # 实测 status 全为 1（可购）；无售罄样本，其余保守 UNKNOWN
        return (ShowtimeStatus.ON_SALE if item.get("status") == 1
                else ShowtimeStatus.UNKNOWN)

    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        store_id = self._resolve_store_id(watch)
        data = self._get(self._base_url(watch.provider_options),
                         "/showtime/by_cinema.api",
                         [("cinemaId", store_id)])
        films = (data.get("data") or {}).get("showtimeFilmInf") or []
        # 接口一次返回全部日期，只保留 watch 时间范围前后各一天内的
        lo = watch.start - timedelta(days=1)
        hi = watch.end + timedelta(days=1)
        result: list[Showtime] = []
        for film in films:
            for day in film.get("showtimeFilmDateInf") or []:
                showtimes = (day.get("showtimesInf") or {}).get(
                    "showtimeList") or []
                for item in showtimes:
                    try:
                        start = datetime.fromtimestamp(
                            int(item["realtime"]) / 1000,
                            tz=timezone.utc).astimezone(self.tz)
                    except (KeyError, TypeError, ValueError, OSError):
                        log.warning("wanda 场次时间解析失败: %r",
                                    item.get("realtime"))
                        continue
                    if not (lo <= start <= hi):
                        continue
                    film_list = item.get("filmList") or [{}]
                    info = film_list[0] if isinstance(
                        film_list[0], dict) else {}
                    price = item.get("salesPrice")
                    result.append(Showtime(
                        provider=self.name,
                        cinema_id=store_id,
                        cinema_name=watch.cinema_name,
                        movie_title=str(info.get("filmName") or ""),
                        movie_id=str(film.get("filmId") or ""),
                        showtime_id=str(item.get("showtimeId") or ""),
                        start_time=start,
                        hall_name=str(item.get("hallName") or ""),
                        version=str(info.get("version") or ""),
                        language=str(info.get("language") or ""),
                        # salesPrice 单位为分
                        price=(price / 100 if isinstance(
                            price, (int, float)) else None),
                        status=self._status(item),
                        booking_url=BOOKING_URL,
                        # raw 不放影院名：示例商场店名含 IMAXGT，
                        # 会让版本过滤误命中全部场次（金逸的教训）
                        raw={k: v for k, v in {
                            "date": day.get("date"),
                            "hallId": item.get("hallId"),
                            "hallType": item.get("hallType"),
                            "versionLanguage": info.get("versionLanguage"),
                            "duration": info.get("duration"),
                            "extFilmId": film.get("extFilmId"),
                            "status": item.get("status"),
                        }.items() if v not in (None, "")},
                    ))
        return result
