"""多用户网页订阅版（第二种部署方式）。

与个人版（config.json + CLI run/check）并存：复用同一套 provider
插件、匹配、跨源合并与座位区域 enrichment，只多一层网页表单 +
sqlite 订阅存储 + 邮件通知。零第三方依赖（http.server + sqlite3）。
"""
from .config import WebConfig, WebConfigError, load_web_config
from .service import SubscriptionService, WebError
from .store import Subscription, SubscriptionStore

__all__ = [
    "WebConfig", "WebConfigError", "load_web_config",
    "SubscriptionService", "WebError",
    "Subscription", "SubscriptionStore",
]
