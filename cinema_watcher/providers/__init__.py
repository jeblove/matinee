"""影院 provider 插件注册表。

接入新影院有两种方式，都不用改核心代码：
1. 内置插件：把 provider 文件放进本目录（cinema_watcher/providers/），
   启动时自动发现并注册（base.py / example.py 除外）。
2. 外部插件：把 .py 文件放进任意目录，在 config.json 里写
   "plugin_dirs": ["plugins"]，启动时自动加载。适合部署后自己加影院，
   不用动项目源码、升级项目也不会被覆盖。

插件文件里只需定义一个 CinemaProvider 子类，设置 name/display_name
并实现 fetch_showtimes(watch) -> list[Showtime]。见 example.py 模板。
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import pkgutil
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from ..http_client import HttpClient, ProviderError
from .base import CinemaProvider

log = logging.getLogger(__name__)

# name -> (provider 类, 来源说明)
_REGISTRY: dict[str, tuple[type[CinemaProvider], str]] = {}
_loaded_plugin_dirs: set[str] = set()


def _register(cls: type[CinemaProvider], source: str) -> None:
    if not cls.name:
        log.warning("跳过未设置 name 的 provider 类 %s (%s)", cls.__name__, source)
        return
    existing = _REGISTRY.get(cls.name)
    if existing and existing[0] is not cls:
        log.warning("provider %r 重复注册：%s 覆盖 %s", cls.name, source, existing[1])
    _REGISTRY[cls.name] = (cls, source)


def _register_module(module, source: str) -> None:
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if (issubclass(obj, CinemaProvider) and obj is not CinemaProvider
                and obj.__module__ == module.__name__):
            _register(obj, source)


def _load_builtin() -> None:
    for info in pkgutil.iter_modules(__path__):
        if info.name in ("base", "example"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        _register_module(module, f"内置插件 {info.name}.py")


def load_plugin_dirs(dirs: list[str]) -> None:
    """加载外部插件目录里的 .py 文件（每个文件一个或多个 provider）。"""
    for d in dirs:
        path = Path(d).expanduser()
        key = str(path.resolve()) if path.exists() else str(path)
        if key in _loaded_plugin_dirs:
            continue
        _loaded_plugin_dirs.add(key)
        if not path.is_dir():
            log.warning("plugin_dirs 目录不存在，跳过: %s", path)
            continue
        for file in sorted(path.glob("*.py")):
            if file.name.startswith("_"):
                continue
            mod_name = f"cinema_watcher_external_plugin_{file.stem}"
            spec = importlib.util.spec_from_file_location(mod_name, file)
            if spec is None or spec.loader is None:
                log.warning("无法加载插件文件: %s", file)
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                log.exception("插件加载失败，已跳过: %s", file)
                continue
            _register_module(module, f"外部插件 {file}")


_load_builtin()


def available_providers(plugin_dirs: list[str] | None = None) -> dict[str, tuple[type[CinemaProvider], str]]:
    if plugin_dirs:
        load_plugin_dirs(plugin_dirs)
    return dict(sorted(_REGISTRY.items()))


# 兼容旧引用：name -> 类
PROVIDERS = {name: cls for name, (cls, _) in _REGISTRY.items()}


def get_provider(name: str, http: HttpClient, tz: ZoneInfo,
                 plugin_dirs: list[str] | None = None) -> CinemaProvider:
    registry = available_providers(plugin_dirs)
    if name not in registry:
        raise ProviderError(
            f"未知 provider {name!r}，已接入: {', '.join(registry) or '（无）'}。"
            f"新影院请按 providers/example.py 模板写插件后放入 providers/ "
            f"或配置 plugin_dirs 目录。")
    return registry[name][0](http, tz)
