"""猫眼电影插件：一个插件覆盖猫眼上几乎所有影院。

数据来源：猫眼移动站公开接口（免登录，2026-12-12 实测）
- 排片：GET https://m.maoyan.com/ajax/cinemaDetail?cinemaId=<影院id>
  一次返回该影院全部影片、全部日期的场次，按日期在本地过滤。
  未放票的日期不会出现在响应里，即「目标日期+片名出现」= 已放票。
- 找影院：GET https://m.maoyan.com/ajax/search?kw=<关键词>&cityId=<城市id>&stype=2
  例：广州 cityId=20。
  也可用 CLI：python -m cinema_watcher search maoyan 示例影城 --city-id 20
- 找电影：GET https://m.maoyan.com/ajax/search?kw=<关键词>&cityId=<城市id>&stype=-1
  返回 movies.list：nm 片名、rt 上映日期、ver 实际版本（斜杠分隔，
  如 "IMAX 2D/CINITY 3D"）、showst 状态（4=预售、3=热映、2=已下映，
  2026-12-12 实测）。网页订阅版用它做电影名下拉候选与真实性校验。
- 真实排片选项：fetch_movie_options 复用 cinemaDetail，收集某影院
  某片场次的 tp/lang/th（目标日有排片用目标日，否则聚合其他
  已放票日期），网页订阅版据此把版本/语言下拉限定为真实值。

配置方式（二选一）：
1. cinema.id 直接填猫眼影院 id（纯数字），如 "20002"。
2. cinema.id 填影院名关键词，并在 provider_options 里填 city_id，
   插件会先搜索解析成 id（取第一个结果，并校验名称包含关键词）。

注意：
- 猫眼票价字段是 stonefont 字体混淆的，不是明文数字，本插件不解码，
  price 留空（通知里不显示价格）；盯放票本身不受影响。
- 状态映射基于实测：ticketStatus=0 且 enterShowSeat=1 为可购；
  enterShowSeat!=1 视为不可选座（售罄/停售）。售罄样本未实测到，
  如发现映射不准，改 _status() 一处即可。
- 这是非公开接口，可能改版或触发风控；轮询间隔别太短（建议 >=300 秒）。
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from ..config import Watch
from ..http_client import ProviderError
from ..models import Showtime, ShowtimeStatus
from .base import CinemaProvider

log = logging.getLogger(__name__)

BASE = "https://m.maoyan.com"
_HEADERS = {
    "Referer": "https://m.maoyan.com/",
    "Accept": "application/json",
}

# 影厅名里常见的版本关键词。猫眼 tp 常只是「2D」这类粗粒度，
# IMAX/激光/杜比等信息在 th（影厅名）里；版本匹配是子串匹配
# version+raw_text（含影厅名），所以把这些词并入可选版本，
# 下拉选出的值才能真的匹配上场次。
_HALL_VERSION_KEYWORDS = [
    "IMAX", "CINITY", "杜比", "激光", "中国巨幕", "ScreenX", "4DX",
    "3D", "2D",
]
# 影厅名括号里常是提示语，如「1号激光厅（观影3D影片需自备3D眼镜）」，
# 里面的 3D 不是该厅的版本，提取关键词前先去掉括号内容。
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")


class MaoyanProvider(CinemaProvider):
    name = "maoyan"
    display_name = "猫眼电影（覆盖全国影院）"
    source_label = "猫眼"

    # ---- 影院搜索（供 CLI 与按名配置使用）----
    def search_cinemas(self, keyword: str, city_id: int | str) -> list[dict]:
        data = self.http.get_json(
            f"{BASE}/ajax/search",
            params={"kw": keyword, "cityId": city_id, "stype": 2},
            headers=_HEADERS)
        cinemas = (data or {}).get("cinemas") or {}
        return cinemas.get("list") or []

    # ---- 电影搜索（供网页订阅版下拉候选与片名校验）----
    def search_movies(self, keyword: str, city_id: int | str,
                      include_undated: bool = False) -> list[dict]:
        """搜电影，只保留热映/预售/即将上映的，过滤已下映旧片。

        过滤规则：showst>=3（热映/预售）保留；或上映日期在最近 45 天
        内保留（正在热映的片子 showst 偶有不同，未来上映日也满足）；
        其余（旧片）丢弃。include_undated 时额外保留 rt 为空的
        待定档条目（上映首日订阅用，靠 id 跟踪定档）。
        返回 [{id, name, release_date, versions, status_label}]，
        versions 为 ver 按 "/" 拆分的实际版本列表。
        """
        data = self.http.get_json(
            f"{BASE}/ajax/search",
            params={"kw": keyword, "cityId": city_id, "stype": -1},
            headers=_HEADERS)
        movies = (data or {}).get("movies") or {}
        today = datetime.now(self.tz).date()
        result = []
        for item in movies.get("list") or []:
            name = (item.get("nm") or "").strip()
            if not name:
                continue
            release = self._parse_release_date(item.get("rt"))
            try:
                showst = int(item.get("showst"))
            except (TypeError, ValueError):
                showst = 0
            recent = release is not None \
                and release >= today - timedelta(days=45)
            undated = release is None and include_undated
            if showst < 3 and not recent and not undated:
                continue
            versions = []
            for v in str(item.get("ver") or "").split("/"):
                v = v.strip()
                if v and v not in versions:
                    versions.append(v)
            result.append({
                "id": str(item.get("id") or ""),
                "name": name,
                "release_date": release.isoformat() if release else "",
                "versions": versions,
                "status_label": self._movie_status_label(
                    showst, release, today),
            })
        return result

    @staticmethod
    def _parse_release_date(value) -> date | None:
        # rt 形如 "2026-12-16 09:00"，也可能只有日期或为空
        text = str(value or "").strip()[:10]
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None

    @staticmethod
    def _movie_status_label(showst: int, release: date | None,
                            today: date) -> str:
        if showst >= 4:
            return "预售"
        if release is None:
            return "待定档"
        if release > today:
            return "待映"
        return "热映"

    # ---- 真实排片选项（供网页订阅版限定版本/语言下拉）----
    def fetch_movie_options(self, cinema_id: int | str, movie_title: str,
                            date_str: str = "") -> dict:
        """某影院某片真实排片里的版本/语言/影厅可选值。

        只看片名精确匹配的电影。目标日期（date_str，可为空）有场次
        时只收集该日，scope="date"；目标日无场次（未放票）或日期
        为空时，聚合该影院该片所有已有日期的场次，scope="cinema"
        （同影院同片其他日期的版本/语言基本一致，是最接近真实的
        口径）；该影院暂无该片任何排片时 scope="none" 且集合为空。
        versions 为 tp 集合并入影厅名命中的版本关键词（IMAX/激光/
        杜比等，见 _HALL_VERSION_KEYWORDS），languages 为 lang 集合，
        halls 为 th 集合，均去重保序。showtime_count 为实际采用
        口径下的场次数。earliest_date 为该影院该片所有场次中最早
        的日期（YYYY-MM-DD，无排片为空字符串），供日期下限判断
        提前点映（可早于电影上映日）。
        """
        data = self.http.get_json(
            f"{BASE}/ajax/cinemaDetail",
            params={"cinemaId": cinema_id}, headers=_HEADERS)
        show_data = (data or {}).get("showData") or {}
        title = (movie_title or "").strip()
        date_str = (date_str or "").strip()

        def new_bucket() -> dict:
            return {"versions": [], "languages": [], "halls": [],
                    "showtime_count": 0}

        def add(bucket: list[str], value: str) -> None:
            if value and value not in bucket:
                bucket.append(value)

        def collect(bucket: dict, item: dict) -> None:
            bucket["showtime_count"] += 1
            add(bucket["versions"], (item.get("tp") or "").strip())
            hall = (item.get("th") or "").strip()
            add(bucket["halls"], hall)
            bare_hall = _PAREN_RE.sub("", hall)
            hits = [(bare_hall.casefold().find(kw.casefold()), kw)
                    for kw in _HALL_VERSION_KEYWORDS]
            for pos, kw in sorted(h for h in hits if h[0] >= 0):
                add(bucket["versions"], kw)
            add(bucket["languages"], (item.get("lang") or "").strip())

        on_date, any_date = new_bucket(), new_bucket()
        earliest: date | None = None
        for movie in show_data.get("movies") or []:
            if (movie.get("nm") or "").strip() != title:
                continue
            for show in movie.get("shows") or []:
                for item in show.get("plist") or []:
                    collect(any_date, item)
                    item_date = item.get("dt") or show.get("showDate") or ""
                    parsed = self._parse_release_date(item_date)
                    if parsed is not None and (
                            earliest is None or parsed < earliest):
                        earliest = parsed
                    if date_str and item_date == date_str:
                        collect(on_date, item)
        earliest_date = earliest.isoformat() if earliest else ""
        if on_date["showtime_count"]:
            return {**on_date, "scope": "date",
                    "earliest_date": earliest_date}
        if any_date["showtime_count"]:
            return {**any_date, "scope": "cinema",
                    "earliest_date": earliest_date}
        return {**new_bucket(), "scope": "none", "earliest_date": ""}

    def _resolve_cinema_id(self, watch: Watch) -> str:
        cid = str(watch.cinema_id).strip()
        if cid.isdigit():
            return cid
        city_id = watch.provider_options.get("city_id")
        if city_id is None:
            raise ProviderError(
                "maoyan 按影院名配置时需要在 provider_options 里填 city_id"
                "（如广州=20），或把 cinema.id 直接填猫眼影院数字 id")
        results = self.search_cinemas(cid, city_id)
        if not results:
            raise ProviderError(f"猫眼在 city_id={city_id} 没搜到影院 {cid!r}")
        first = results[0]
        log.info("maoyan 影院名 %r 解析为 id=%s %s", cid, first.get("id"), first.get("nm"))
        return str(first["id"])

    @staticmethod
    def _status(item: dict) -> ShowtimeStatus:
        if item.get("enterShowSeat") == 1 and item.get("ticketStatus") == 0:
            return ShowtimeStatus.ON_SALE
        if item.get("enterShowSeat") != 1:
            return ShowtimeStatus.SOLD_OUT
        return ShowtimeStatus.UNKNOWN

    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        cinema_id = self._resolve_cinema_id(watch)
        data = self.http.get_json(
            f"{BASE}/ajax/cinemaDetail",
            params={"cinemaId": cinema_id}, headers=_HEADERS)
        show_data = (data or {}).get("showData") or {}
        cinema_name = show_data.get("cinemaName") or watch.cinema_name
        # 接口一次返回全部日期，只保留 watch 时间范围前后各一天内的，
        # 避免状态文件塞满无关场次（精确过滤由核心匹配层做）
        lo = watch.start - timedelta(days=1)
        hi = watch.end + timedelta(days=1)
        result: list[Showtime] = []
        for movie in show_data.get("movies") or []:
            for show in movie.get("shows") or []:
                for item in show.get("plist") or []:
                    date_str = item.get("dt") or show.get("showDate") or ""
                    time_str = item.get("tm") or ""
                    try:
                        start = datetime.strptime(
                            f"{date_str} {time_str}", "%Y-%m-%d %H:%M"
                        ).replace(tzinfo=self.tz)
                    except ValueError:
                        log.warning("maoyan 场次时间解析失败: %r %r", date_str, time_str)
                        continue
                    if not (lo <= start <= hi):
                        continue
                    result.append(Showtime(
                        provider=self.name,
                        cinema_id=cinema_id,
                        cinema_name=cinema_name,
                        movie_title=movie.get("nm") or "",
                        movie_id=str(movie.get("id") or ""),
                        showtime_id=str(item.get("seqNo") or ""),
                        start_time=start,
                        hall_name=item.get("th") or "",
                        version=item.get("tp") or "",
                        language=item.get("lang") or "",
                        price=None,  # 猫眼票价为字体混淆，不解码
                        status=self._status(item),
                        booking_url=f"https://www.maoyan.com/cinema/{cinema_id}",
                        raw={k: item.get(k) for k in (
                            "dt", "tm", "th", "lang", "tp", "seqNo",
                            "ticketStatus", "enterShowSeat", "zeroFlag",
                            "preShowTag") if item.get(k) not in (None, "")},
                    ))
        return result
