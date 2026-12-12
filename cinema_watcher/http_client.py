from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class ProviderError(RuntimeError):
    """provider 请求/解析失败。盯盘主循环会捕获并退避重试，不会崩。"""


class HttpClient:
    """零依赖 HTTP 客户端（urllib），供各影院 provider 共用。"""

    def __init__(self, timeout: int = 20, user_agent: str = ""):
        self.timeout = timeout
        self.user_agent = user_agent

    def request(self, method: str, url: str, *, params: dict | None = None,
                data: dict | None = None, json_body: Any = None,
                headers: dict | None = None) -> tuple[int, str, dict]:
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        body: bytes | None = None
        hdrs = {"User-Agent": self.user_agent, "Accept": "application/json, text/html, */*"}
        if json_body is not None:
            body = json.dumps(json_body).encode()
            hdrs["Content-Type"] = "application/json"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                return resp.status, text, dict(resp.headers)
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace") if e.fp else ""
            raise ProviderError(f"HTTP {e.code} {method} {url}: {text[:300]}") from e
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as e:
            # HTTPException 含 IncompleteRead（大响应被截断，实测
            # 金逸座位图接口经部分代理时偶发）
            raise ProviderError(f"请求失败 {method} {url}: {e}") from e

    def get_json(self, url: str, **kw) -> Any:
        _, text, _ = self.request("GET", url, **kw)
        return self._parse_json(url, text)

    def post_json(self, url: str, **kw) -> Any:
        _, text, _ = self.request("POST", url, **kw)
        return self._parse_json(url, text)

    @staticmethod
    def _parse_json(url: str, text: str) -> Any:
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise ProviderError(f"{url} 返回的不是 JSON: {text[:300]!r}") from e
