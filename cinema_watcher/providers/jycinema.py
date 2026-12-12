"""金逸影城（jycinema.com）插件。

接口为官网前端实际调用的非公开接口（2026-12-12 实测），官网未承诺
稳定性，后续可能变更。免登录：

    POST {base_url}/frontUIWebapp/appserver/commonItemSkuService/findItemSku
    Content-Type: application/x-www-form-urlencoded;charset=UTF-8
    表单字段 params = JSON 字符串：
      {"cinemaId":"1001","filmIdAlt":"","type":"queryItemSku",
       "showtime":"2026-12-20","memberLevelName":"",
       "channelId":7,"channelCode":"J0005","memberId":""}

filmIdAlt 传空字符串返回该影院当天全部影片场次——这是盯未上映片的
关键：片子还没进系统时查不到 id，放票当天会自然出现在全量列表里，
再由核心按片名过滤。可在 provider_options 里填 film_id_alt 窄化查询。

响应信封 {"status":"S","msg":"","count":N,"data":[...]}；
未放票日 data=[]、count=0（实测 2026-12-21 示例店店即如此）。

影院代号：配置用 cinemaId（如示例激光IMAX店为 1001，排片页 URL
schedule.html?cinemaId=1001）。接口里另有 cinemaOuterId（如 "9001"）、
cinemaFinCode（如 "156"），保存在 raw 里供参考。

provider_options（均可选）：
  film_id_alt   官网影片 id（如《复仇者联盟5》为 6001），默认空=全量
  channel_code  默认 "J0005"（WAP 渠道，实测可用）
  channel_id    默认 7
  base_url      默认 "https://www.jycinema.com"
  max_days      逐日查询天数上限，默认 62，防时间范围误配打爆接口

座位图（可选能力 fetch_seat_map，2026-12-12 实测免登录）：
    POST {base_url}/frontUIWebapp/appserver/
         seatInformationMapService/findSeatMap
    表单 params = {"cinemaOutId":"9001","sessionId":"<sessionOutId>"}
  响应 data.seatMapInfo 按排分组，每座含 physicalRowName（排字母）、
  columnIndex、seatCode（如 "44001311#06#14"，最后一段为座号，
  即官网座位图显示的座号）、status（"0"=可用、"1"=已售、
  "5"=不可用/无障碍等）。可用数与排片接口 availableseats 一致。
  只在 watch 配了 seat_zone 且场次已决定通知时才查，区域信息
  只是通知 enrichment，不参与匹配/触发。
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from ..config import Watch
from ..http_client import ProviderError
from ..models import Seat, Showtime, ShowtimeStatus
from .base import CinemaProvider

log = logging.getLogger(__name__)

# raw 里保留的小字段（去掉 promotionInformation / ticketInformation /
# activityInfoList / url 等大字段，避免状态文件膨胀）
_RAW_KEYS = (
    "skuId", "sessionOutId", "filmId", "filmIdAlt", "filmName",
    "screenId", "screenName", "screenType", "screenTypeAlt",
    "sessionAttribute", "language",
    "availableseats", "seatsNumber", "fullSeatFlag",
    "priceincents", "nonMemberPrice", "runTime",
    "cinemaId", "cinemaOuterId", "cinemaFinCode",
    "areaId", "areaName",
)
# 注意：raw 里不能放 cinemaName/cinemaNameAlt——影院名本身含 "IMAX"
# （如"示例激光IMAX店"），版本关键词回退匹配原始文本时会误命中
# 该影院的全部场次。影院名已单独存在 Showtime.cinema_name。
# revision 字段也不可靠（2D 场次可能标 "4D"），同样不进 raw 参与匹配。


class JycinemaProvider(CinemaProvider):
    name = "jycinema"
    display_name = "金逸影城"
    source_label = "金逸官网"

    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        opts = watch.provider_options or {}
        base_url = str(opts.get("base_url", "https://www.jycinema.com")).rstrip("/")
        max_days = int(opts.get("max_days", 62))

        start_date = watch.start.date()
        end_date = watch.end.date()
        total_days = (end_date - start_date).days + 1
        if total_days > max_days:
            raise ProviderError(
                f"时间范围共 {total_days} 天，超过金逸插件上限 {max_days} 天"
                f"（provider_options.max_days 可调），请缩小范围避免误配")
        if total_days < 1:
            return []

        showtimes: list[Showtime] = []
        errors: list[str] = []
        day = start_date
        while day <= end_date:
            items = None
            last_error: ProviderError | None = None
            # 排片响应较大，经部分代理偶发 IncompleteRead 截断，重试
            for _ in range(3):
                try:
                    items = self._fetch_day(watch, base_url, day.isoformat())
                    break
                except ProviderError as e:
                    last_error = e
            if items is None:
                # 单日失败不拖垮整轮：记录后继续查其他日期
                log.warning("金逸 %s %s 查询失败: %s",
                            watch.cinema_id, day, last_error)
                errors.append(f"{day}: {last_error}")
            else:
                showtimes.extend(
                    self._to_showtime(watch, base_url, item) for item in items)
            day += timedelta(days=1)

        if errors and len(errors) == total_days:
            raise ProviderError("金逸接口全部日期查询失败: " + "; ".join(errors))
        return showtimes

    def _fetch_day(self, watch: Watch, base_url: str, date_str: str) -> list[dict]:
        opts = watch.provider_options or {}
        params = {
            "cinemaId": str(watch.cinema_id),
            "filmIdAlt": str(opts.get("film_id_alt", "") or ""),
            "type": "queryItemSku",
            "showtime": date_str,
            "memberLevelName": "",
            "channelId": opts.get("channel_id", 7),
            "channelCode": str(opts.get("channel_code", "J0005")),
            "memberId": "",
        }
        url = (f"{base_url}/frontUIWebapp/appserver/"
               f"commonItemSkuService/findItemSku")
        payload = self.http.post_json(
            url,
            data={"params": json.dumps(params, ensure_ascii=False)},
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": f"{base_url}/wap/",
            },
        )
        if not isinstance(payload, dict):
            raise ProviderError(f"金逸接口返回格式异常（非对象）: {str(payload)[:200]}")
        if payload.get("status") != "S":
            raise ProviderError(
                f"金逸接口 status={payload.get('status')!r} "
                f"msg={payload.get('msg')!r}（{date_str}）")
        data = payload.get("data") or []
        if not isinstance(data, list):
            raise ProviderError(f"金逸接口 data 非数组（{date_str}）")
        return [item for item in data if isinstance(item, dict)]

    def _to_showtime(self, watch: Watch, base_url: str,
                     item: dict[str, Any]) -> Showtime:
        # 版本/语言：sessionAttribute 形如 "IMAX2D/原版"、"2D/中文"
        version, language = "", ""
        attr = str(item.get("sessionAttribute") or "").strip()
        if "/" in attr:
            version, language = (part.strip() for part in attr.split("/", 1))
        elif attr:
            version = attr
        # 附上影厅类型（如 IMAX厅）帮助版本关键词匹配，如 "激光IMAX"
        screen_type = str(item.get("screenTypeAlt") or "").strip()
        if screen_type and screen_type not in version:
            version = f"{version} {screen_type}".strip()
        if not language:
            # language 字段形如 "原版" 或 "数字2D,国语"，取逗号后部分
            raw_lang = str(item.get("language") or "").strip()
            language = raw_lang.split(",")[-1].strip() if raw_lang else ""

        def _int_or_none(value) -> int | None:
            try:
                return int(str(value).strip())
            except (ValueError, TypeError):
                return None

        available = _int_or_none(item.get("availableseats")) or 0
        seats_total = _int_or_none(item.get("seatsNumber"))
        if item.get("fullSeatFlag") or available <= 0:
            status = ShowtimeStatus.SOLD_OUT
        else:
            status = ShowtimeStatus.ON_SALE

        price = None
        cents = item.get("priceincents")
        if isinstance(cents, (int, float)) and cents > 0:
            price = cents / 100.0

        return Showtime(
            provider=self.name,
            cinema_id=str(item.get("cinemaId") or watch.cinema_id),
            cinema_name=(str(item.get("cinemaNameAlt") or "").strip()
                         or watch.cinema_name),
            movie_title=(str(item.get("titlealt") or "").strip()
                         or str(item.get("filmName") or "").strip()),
            movie_id=str(item.get("filmIdAlt") or ""),
            showtime_id=str(item.get("skuId") or item.get("sessionOutId") or ""),
            start_time=self.parse_local_time(str(item.get("showtimeFormat") or "")),
            hall_name=str(item.get("screenName") or "").strip(),
            version=version,
            language=language,
            price=price,
            seats_available=available,
            seats_total=seats_total,
            status=status,
            booking_url=(f"{base_url}/html/default/schedule.html"
                          f"?cinemaId={watch.cinema_id}"),
            raw={k: item[k] for k in _RAW_KEYS if k in item},
            seat_map_ref={
                "provider": self.name,
                "cinema_outer_id": str(item.get("cinemaOuterId") or ""),
                "session_id": str(item.get("sessionOutId") or ""),
                "base_url": base_url,
            },
        )

    def fetch_seat_map(self, showtime: Showtime) -> list[Seat] | None:
        """查座位图。缺 cinemaOuterId/sessionOutId（如合并后只剩
        无座位图源的场次）返回 None 表示无数据；请求/解析失败抛
        ProviderError，由核心降级为「区域信息查询失败」照常通知。"""
        ref = showtime.seat_map_ref or {}
        cinema_outer_id = str(ref.get("cinema_outer_id")
                              or showtime.raw.get("cinemaOuterId") or "")
        session_id = str(ref.get("session_id")
                         or showtime.raw.get("sessionOutId") or "")
        if not cinema_outer_id or not session_id:
            return None
        base_url = str(ref.get("base_url")
                       or "https://www.jycinema.com").rstrip("/")
        url = (f"{base_url}/frontUIWebapp/appserver/"
               f"seatInformationMapService/findSeatMap")
        params = {"cinemaOutId": cinema_outer_id, "sessionId": session_id}
        payload = None
        last_error: Exception | None = None
        # 座位图响应较大（约 50KB），实测经部分代理用 urllib 读取
        # 偶发 IncompleteRead 截断，成功率约 1/4~1/2；重试 5 次
        # 把成功率拉到九成以上（实测单场 3/3 成功，最慢约 11s）。
        # 多场次由核心并行查，延迟可控。
        for _ in range(8):
            try:
                payload = self.http.post_json(
                    url,
                    data={"params": json.dumps(params, ensure_ascii=False)},
                    headers={
                        "Content-Type":
                            "application/x-www-form-urlencoded;charset=UTF-8",
                        "Referer": f"{base_url}/html/default/schedule.html",
                        "Accept-Encoding": "identity",
                    },
                )
                break
            except Exception as e:  # noqa: BLE001 - 统一转 ProviderError 降级
                last_error = e
        if payload is None:
            raise ProviderError(f"金逸座位图查询失败: {last_error}")
        if not isinstance(payload, dict) or payload.get("status") != "S":
            raise ProviderError(
                f"金逸座位图接口异常 status="
                f"{payload.get('status') if isinstance(payload, dict) else type(payload).__name__!r} "
                f"msg={payload.get('msg') if isinstance(payload, dict) else ''!r}")
        data = payload.get("data") or {}
        rows = data.get("seatMapInfo") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("金逸座位图接口 data.seatMapInfo 非数组")
        seats: list[Seat] = []
        for row in rows:
            for item in (row.get("data") or []) if isinstance(row, dict) else []:
                if not isinstance(item, dict):
                    continue
                seat = self._to_seat(item)
                if seat is not None:
                    seats.append(seat)
        return seats

    @staticmethod
    def _to_seat(item: dict[str, Any]) -> Seat | None:
        row = str(item.get("physicalRowName") or "").strip().upper()
        if not row:
            return None
        # 座号取 seatCode 最后一段（官网座位图显示的座号）；
        # 解析不出时退回 columnIndex+1
        number = None
        code = str(item.get("seatCode") or "")
        if "#" in code:
            try:
                number = int(code.rsplit("#", 1)[-1])
            except ValueError:
                number = None
        column = item.get("columnIndex")
        try:
            column = float(column) if column is not None else None
        except (TypeError, ValueError):
            column = None
        if number is None:
            if column is None:
                return None
            number = int(column) + 1
        status = str(item.get("status") or "")
        return Seat(row=row, number=number, available=(status == "0"),
                    column=column, status=status)
