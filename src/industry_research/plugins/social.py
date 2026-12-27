"""四大社媒软依赖插件：仅覆盖 B站/知乎/小红书/抖音，严禁微信/搜狗/视频号/脉脉与绕过验证。"""

from __future__ import annotations

import logging
from pathlib import Path
import random
import threading
import time
from typing import Any, Callable
import urllib.parse

from ..browser.orca import (
    DEFAULT_ORCA_CONFIG,
    DEFAULT_PROFILE,
    Browser,
    OrcaBrowserError,
    OrcaUnavailableError,
    detect_block,
    load_orca_settings,
)
from ..core.contracts import ResearchSubject, SourceResult
from .base import CollectorPlugin

LOG = logging.getLogger(__name__)

SUPPORTED_PLATFORMS: tuple[str, ...] = ("bilibili", "zhihu", "xiaohongshu", "douyin")
FORBIDDEN_PLATFORMS: tuple[str, ...] = (
    "wechat_official_account",
    "sogou_wechat",
    "wechat_channels",
    "maimai",
)
FORBIDDEN_DOMAINS: tuple[str, ...] = (
    "weixin.sogou.com",
    "mp.weixin.qq.com",
    "channels.weixin.qq.com",
    "maimai.cn",
)

PLATFORM_META: dict[str, dict[str, str]] = {
    "bilibili": {
        "label": "B站",
        "search_url_template": "https://search.bilibili.com/all?keyword={query}",
    },
    "zhihu": {
        "label": "知乎",
        "search_url_template": "https://www.zhihu.com/search?type=content&q={query}",
    },
    "xiaohongshu": {
        "label": "小红书",
        "search_url_template": "https://www.xiaohongshu.com/search_result?keyword={query}",
    },
    "douyin": {
        "label": "抖音",
        "search_url_template": "https://www.douyin.com/search/{query}",
    },
}

MAX_ITEMS_PER_PLATFORM = 5
DEFAULT_DELAY_RANGE = (1.5, 2.5)
DEFAULT_PLATFORM_TIMEOUT = 15.0


def build_social_search_links(keyword: str) -> dict[str, str]:
    """确定性返回 4 平台 URL 编码后的预填关键词直达搜索链接。"""
    cleaned = str(keyword or "").strip()
    encoded = urllib.parse.quote(cleaned, safe="")
    return {
        platform: PLATFORM_META[platform]["search_url_template"].format(query=encoded)
        for platform in SUPPORTED_PLATFORMS
    }


def _platform_extract_js(platform: str, limit: int = MAX_ITEMS_PER_PLATFORM) -> str:
    """生成轻量搜索页摘要与疑似官方号轮廓提取 JS。"""
    selectors = {
        "bilibili": ".bili-video-card, .search-list .video-item",
        "zhihu": ".SearchResult-Card, .List-item",
        "xiaohongshu": "section.note-item, .feeds-container .note-item",
        "douyin": "li[data-e2e='scroll-list-item'], .search-result-card",
    }[platform]
    official_selectors = {
        "bilibili": ".user-info-card, .up-info-card, .bili-user-card",
        "zhihu": ".UserItem, .AuthorInfo",
        "xiaohongshu": ".user-item, .account-card",
        "douyin": ".user-card, [data-e2e='search-user-item']",
    }[platform]
    return (
        "(function() {"
        " var url = location.href || '';"
        " var title = document.title || '';"
        " var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';"
        f" var cards = Array.from(document.querySelectorAll({selectors!r})).slice(0, {int(limit)}).map(function(el) {{"
        "   var link = el.querySelector('a[href]');"
        "   var heading = el.querySelector('h2, h3, .title, .bili-video-card__info--tit');"
        "   var text = (el.innerText || '').replace(/\\s+/g, ' ').trim();"
        "   return {"
        "     title: heading ? (heading.innerText || '').trim().slice(0, 120) : text.slice(0, 80),"
        "     snippet: text.slice(0, 300),"
        "     url: link ? (link.href || link.getAttribute('href') || '') : ''"
        "   };"
        " }).filter(function(item) { return !!item.snippet; });"
        f" var officialEl = document.querySelector({official_selectors!r});"
        " var official = officialEl ? (function() {"
        "   var t = (officialEl.innerText || '').replace(/\\s+/g, ' ').trim();"
        "   return { name: t.slice(0, 60), bio: t.slice(0, 200), followers: '', verified: /官方|认证/.test(t) };"
        " })() : null;"
        " return JSON.stringify({"
        "   url: url, title: title, body_text: bodyText.slice(0, 1500),"
        "   items: cards, official_account: official"
        " });"
        "})()"
    )


def _validate_platforms(platforms: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in platforms:
        name = str(raw or "").strip().lower()
        if not name:
            continue
        if name in FORBIDDEN_PLATFORMS or name not in PLATFORM_META:
            raise ValueError(f"不支持或已禁用的社媒平台: {raw!r}（仅允许 {SUPPORTED_PLATFORMS}）")
        if name not in cleaned:
            cleaned.append(name)
    return tuple(cleaned)


class SocialMediaPlugin(CollectorPlugin):
    """四大社媒低频软依赖采集插件（遇风控/超时/浏览器离线立即关 tab 并如实降级）。"""

    name = "social"

    def __init__(
        self,
        *,
        browser: Browser | None = None,
        orca_config: Path | str | None = None,
        browser_factory: Callable[[], Browser | None] | None = None,
        platforms: tuple[str, ...] | list[str] = SUPPORTED_PLATFORMS,
        profile: str | None = None,
        workspace: str | None = None,
        delay_range: tuple[float, float] = DEFAULT_DELAY_RANGE,
        per_platform_timeout: float = DEFAULT_PLATFORM_TIMEOUT,
        max_items: int = MAX_ITEMS_PER_PLATFORM,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.platforms = _validate_platforms(platforms)
        self._browser = browser
        self.orca_config = Path(orca_config).expanduser() if orca_config is not None else DEFAULT_ORCA_CONFIG
        self._browser_factory = browser_factory
        settings = load_orca_settings(self.orca_config)
        self.profile = profile or str(settings.get("profile") or DEFAULT_PROFILE)
        self.workspace = workspace if workspace is not None else str(settings.get("workspace") or "")
        low, high = float(delay_range[0]), float(delay_range[1])
        self.delay_range = (max(0.0, min(low, high)), max(0.0, max(low, high)))
        self.per_platform_timeout = max(1.0, float(per_platform_timeout))
        self.max_items = max(1, min(int(max_items), MAX_ITEMS_PER_PLATFORM))
        self._sleep = sleep_fn
        self._time = time_fn

    def _resolve_browser(self) -> Browser | None:
        if self._browser is not None:
            return self._browser
        if self._browser_factory is not None:
            return self._browser_factory()
        if not self.orca_config.is_file():
            return None
        return Browser(self.orca_config, profile=self.profile, workspace=self.workspace, sleep_fn=self._sleep)

    def _collect_single_platform(
        self,
        browser: Browser,
        platform: str,
        search_url: str,
    ) -> dict[str, Any]:
        """在独立后台临时 tab 中抓取单个社媒平台，任何异常/风控/超时均关闭 tab。"""
        label = PLATFORM_META[platform]["label"]
        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                with browser.temp_tab(
                    search_url,
                    profile=self.profile,
                    workspace=self.workspace or None,
                ) as page:
                    tab = browser.tab_optional(page, workspace=self.workspace or None) or {}
                    status_code = tab.get("httpStatus")
                    initial_block = detect_block(
                        url=str(tab.get("url") or search_url),
                        title=str(tab.get("title") or ""),
                        http_status=status_code,
                    )
                    if initial_block != "none":
                        holder["result"] = {
                            "platform": platform,
                            "label": label,
                            "status": f"degraded:{initial_block}",
                            "search_url": search_url,
                            "items": [],
                            "official_account": None,
                        }
                        return

                    payload = browser.evaluate(page, _platform_extract_js(platform, self.max_items))
                    if not isinstance(payload, dict):
                        payload = {}
                    block_kind = detect_block(
                        url=str(payload.get("url") or tab.get("url") or search_url),
                        title=str(payload.get("title") or tab.get("title") or ""),
                        body_text=str(payload.get("body_text") or ""),
                        http_status=status_code,
                    )
                    if block_kind != "none":
                        holder["result"] = {
                            "platform": platform,
                            "label": label,
                            "status": f"degraded:{block_kind}",
                            "search_url": search_url,
                            "items": [],
                            "official_account": None,
                        }
                        return

                    raw_items = payload.get("items") or []
                    items = [
                        {
                            "platform": platform,
                            "title": str(item.get("title") or "").strip()[:120],
                            "snippet": str(item.get("snippet") or "").strip()[:300],
                            "url": str(item.get("url") or "").strip(),
                        }
                        for item in raw_items
                        if isinstance(item, dict) and str(item.get("snippet") or "").strip()
                    ][: self.max_items]
                    official = payload.get("official_account")
                    if not isinstance(official, dict):
                        official = None
                    holder["result"] = {
                        "platform": platform,
                        "label": label,
                        "status": "ok",
                        "search_url": search_url,
                        "items": items,
                        "official_account": official,
                    }
            except OrcaUnavailableError:
                holder["result"] = {
                    "platform": platform,
                    "label": label,
                    "status": "degraded:browser_unavailable",
                    "search_url": search_url,
                    "items": [],
                    "official_account": None,
                }
            except TimeoutError:
                holder["result"] = {
                    "platform": platform,
                    "label": label,
                    "status": "degraded:timeout",
                    "search_url": search_url,
                    "items": [],
                    "official_account": None,
                }
            except (OrcaBrowserError, OSError, ValueError) as exc:
                msg = str(exc).lower()
                status = "degraded:timeout" if "timeout" in msg or "timed out" in msg else "degraded:browser_unavailable"
                holder["result"] = {
                    "platform": platform,
                    "label": label,
                    "status": status,
                    "search_url": search_url,
                    "items": [],
                    "official_account": None,
                }

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        worker.join(timeout=self.per_platform_timeout)
        if worker.is_alive():
            return {
                "platform": platform,
                "label": label,
                "status": "degraded:timeout",
                "search_url": search_url,
                "items": [],
                "official_account": None,
            }
        return holder.get(
            "result",
            {
                "platform": platform,
                "label": label,
                "status": "degraded:browser_unavailable",
                "search_url": search_url,
                "items": [],
                "official_account": None,
            },
        )

    def collect(self, subject: ResearchSubject) -> SourceResult:
        keyword = (subject.company_short_name or subject.company_full_name or subject.topic).strip()
        search_links = build_social_search_links(keyword) if keyword else {}
        if not keyword:
            return SourceResult(
                source=self.name,
                status="skipped",
                reason="skipped:empty_keyword",
                data={"search_links": search_links, "platforms": {}},
            )
        if not self.platforms:
            return SourceResult(
                source=self.name,
                status="skipped",
                reason="skipped:no_platforms_enabled",
                data={"search_links": search_links, "platforms": {}},
            )

        try:
            browser = self._resolve_browser()
        except (OSError, ValueError, OrcaBrowserError):
            browser = None

        if browser is None:
            platform_results = {
                platform: {
                    "platform": platform,
                    "label": PLATFORM_META[platform]["label"],
                    "status": "degraded:browser_unavailable",
                    "search_url": search_links[platform],
                    "items": [],
                    "official_account": None,
                }
                for platform in self.platforms
            }
            return SourceResult(
                source=self.name,
                status="degraded",
                reason="degraded:browser_unavailable",
                data={"keyword": keyword, "search_links": search_links, "platforms": platform_results},
            )

        platform_results: dict[str, dict[str, Any]] = {}
        all_items: list[dict[str, Any]] = []
        warnings: list[str] = []
        ok_count = 0

        for idx, platform in enumerate(self.platforms):
            if idx > 0 and self.delay_range[1] > 0:
                delay = random.uniform(self.delay_range[0], self.delay_range[1])
                self._sleep(delay)
            res = self._collect_single_platform(browser, platform, search_links[platform])
            platform_results[platform] = res
            if res["status"] == "ok":
                ok_count += 1
                all_items.extend(res["items"])
            else:
                warnings.append(f"{platform}:{res['status']}")

        overall_status = "ok" if ok_count > 0 else "degraded"
        reason = "" if ok_count == len(self.platforms) else (
            f"partial_ok:{ok_count}/{len(self.platforms)}" if ok_count > 0 else ";".join(warnings)
        )
        return SourceResult(
            source=self.name,
            status=overall_status,
            reason=reason,
            calls_made=len(self.platforms),
            warnings=warnings,
            data={"keyword": keyword, "search_links": search_links, "platforms": platform_results},
            items=all_items,
        )
