"""接入新影院的模板（不会被注册，仅供复制改名后使用）。

步骤：
1. 复制本文件为 providers/<影院标识>.py，改类名与 name/display_name。
2. 按该影院官网接口实现 fetch_showtimes：请求排片接口，把返回映射成
   Showtime 列表（version=IMAX/2D/3D 等版本，language=英语/国语等语言，
   status 按可购/售罄/未开售映射，未放票返回空列表）。
3. 无需改任何注册代码：放进 providers/ 目录会自动发现；
   或放进任意目录并在 config.json 写 "plugin_dirs": ["该目录"]。
4. 用 `python -m cinema_watcher -c config.json probe <name> <cinema_id>`
   验证能拉到真实场次，再写进 config.json 的 watches。
5. 可选：覆写 fetch_seat_map(showtime) 返回 Seat 列表（排/座号/
   是否可用），即可支持 seat_zone 目标区域信息；不覆写则自动跳过，
   通知注明无座位图信息，不影响触发。查座位图所需的标识可在
   fetch_showtimes 里塞进 Showtime.seat_map_ref。
"""
from __future__ import annotations

from ..config import Watch
from ..models import Showtime, ShowtimeStatus
from .base import CinemaProvider


class ExampleProvider(CinemaProvider):
    name = "example"
    display_name = "示例影院（模板）"

    def fetch_showtimes(self, watch: Watch) -> list[Showtime]:
        # data = self.http.get_json("https://example.com/api/schedule",
        #                           params={"cinemaId": watch.cinema_id,
        #                                   "date": watch.start.strftime("%Y-%m-%d")})
        # return [Showtime(provider=self.name, cinema_id=watch.cinema_id,
        #                  cinema_name=watch.cinema_name, movie_title=...,
        #                  start_time=self.parse_local_time(...),
        #                  version=..., language=..., hall_name=...,
        #                  price=..., status=ShowtimeStatus.ON_SALE,
        #                  showtime_id=..., booking_url=..., raw=item)
        #         for item in data]
        return []
