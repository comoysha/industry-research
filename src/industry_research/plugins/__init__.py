"""采集插件注册表与基类导出。"""

from .base import CollectorPlugin, safe_collect
from .boss import BossCompanyPlugin, FavoritesManager
from .qcc import QccPlugin
from .social import (
    FORBIDDEN_DOMAINS,
    FORBIDDEN_PLATFORMS,
    SUPPORTED_PLATFORMS,
    SocialMediaPlugin,
    build_social_search_links,
)
from .web_search import WebSearchPlugin

PLUGIN_REGISTRY: dict[str, type[CollectorPlugin]] = {
    "qcc": QccPlugin,
    "web_search": WebSearchPlugin,
    "boss": BossCompanyPlugin,
    "social": SocialMediaPlugin,
}

__all__ = [
    "BossCompanyPlugin",
    "CollectorPlugin",
    "FORBIDDEN_DOMAINS",
    "FORBIDDEN_PLATFORMS",
    "FavoritesManager",
    "PLUGIN_REGISTRY",
    "QccPlugin",
    "SUPPORTED_PLATFORMS",
    "SocialMediaPlugin",
    "WebSearchPlugin",
    "build_social_search_links",
    "safe_collect",
]
