"""公开检索插件：360 搜索（www.so.com）+ GitHub/iTunes 辅助 + 安全正文直读 + 行业补查。"""

from __future__ import annotations

from html.parser import HTMLParser
import ipaddress
import json
import logging
import re
import socket
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from ..core.contracts import ResearchSubject, SourceResult
from .base import CollectorPlugin
from .qcc import NoRedirect

LOG = logging.getLogger(__name__)

SO_SEARCH_URL = "https://www.so.com/s"
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

DEFAULT_TIMEOUT = 10.0
MAX_FETCH_BYTES = 500_000
MAX_EXCERPT_CHARS = 2500
MAX_EXCERPT_PAGES = 4
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

CAPTCHA_RE = re.compile(r"captcha|安全验证|请输入验证码|人机验证|异常流量", re.I)
LOGIN_WALL_RE = re.compile(r"请先登录|登录后查看|扫码登录|立即登录查看全部", re.I)
ENGLISH_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
ENGLISH_STOPWORDS = frozenset(
    {"ltd", "inc", "corp", "llc", "com", "www", "http", "https", "tech", "group", "company", "software", "network"}
)
COMPANY_SUFFIX_RE = re.compile(
    r"(?:网络科技|信息技术|人工智能科技|智能科技|数据科技|软件技术|科技发展|科技|信息|网络|电子|软件|技术)?"
    r"(?:有限责任公司|股份有限公司|有限公司)$"
)
CITY_PREFIX_RE = re.compile(
    r"^(?:北京|上海|杭州|深圳|广州|成都|苏州|南京|武汉|西安|重庆|天津|厦门|青岛|宁波|浙江|江苏|广东|中国)"
)
MAINSTREAM_MEDIA_DOMAINS = (
    "36kr.com",
    "huxiu.com",
    "iyiou.com",
    "leiphone.com",
    "jiqizhixin.com",
    "qbitai.com",
    "infoq.cn",
    "tmtpost.com",
    "pedaily.cn",
    "cyzone.cn",
    "donews.com",
    "tech.qq.com",
    "finance.sina.com.cn",
)
HIGH_VALUE_DOMAINS = MAINSTREAM_MEDIA_DOMAINS + (
    "github.com",
    "apps.apple.com",
    "itunes.apple.com",
    "oschina.net",
    "sspai.com",
)
GENERIC_COMPANY_TAGS = frozenset(
    {"不需要融资", "未融资", "天使轮", "A轮", "B轮", "C轮", "D轮", "已上市", "0-20人", "20-99人", "100-499人", "500-999人", "1000-9999人", "10000人以上"}
)
INDUSTRY_HINT_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"空间计算|3D\s*重建|3D\s*生成|高斯泼溅|Gaussian", "空间计算 3D AI"),
    (r"工作流|Workflow|Agent|智能体", "AI Agent 工作流"),
    (r"ERP|供应链|批发|进销存", "B2B ERP 供应链 SaaS"),
    (r"研发效能|DevOps|Copilot|代码生成", "AI 研发效能"),
    (r"具身智能|机器人", "具身智能 机器人"),
    (r"大模型|LLM|RAG|多模态", "大模型应用"),
    (r"电商|跨境", "电商 SaaS"),
    (r"医疗|医药|健康", "AI 医疗"),
    (r"金融|风控|投研", "金融科技 AI"),
    (r"教育|培训", "AI 教育"),
    (r"营销|广告|AIGC", "AIGC 营销应用"),
)


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list({str(item[4][0]) for item in infos if item and item[4]})


def _is_global_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def is_safe_public_url(
    url: str,
    resolver: Callable[[str], list[str]] | None = None,
) -> tuple[bool, str]:
    """校验 URL 仅为公网 http/https，拦截 loopback / 私网 / link-local / 保留地址（防 SSRF）。"""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False, "invalid_url"
    if parsed.scheme not in ("http", "https"):
        return False, "disallowed_scheme"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "missing_host"
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
        return False, "blocked_host"

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_global_ip(str(literal_ip)):
            return False, "blocked_ip"
        return True, ""

    dns_resolver = resolver or _default_resolver
    try:
        ips = dns_resolver(host)
    except OSError:
        return False, "dns_failed"
    if not ips:
        return False, "dns_empty"
    if any(not _is_global_ip(ip) for ip in ips):
        return False, "blocked_resolved_ip"
    return True, ""


def unwrap_so_link(href: str, resolver: Callable[[str], list[str]] | None = None) -> str:
    """解包 www.so.com/link?url=... 跳转链接，仅保留合法公网 http(s) 目标。"""
    raw = (href or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""

    host = (parsed.hostname or "").lower()
    if host.endswith("so.com") and parsed.path.startswith("/link"):
        params = urllib.parse.parse_qs(parsed.query)
        target = (params.get("url") or [""])[0].strip()
        if not target:
            return ""
        # 仅做一次显式解包，避免多重嵌套跳转
        if "%" in target:
            target = urllib.parse.unquote(target)
        ok, _ = is_safe_public_url(target, resolver=resolver or _literal_only_resolver)
        return target if ok else ""

    ok, _ = is_safe_public_url(raw, resolver=resolver or _literal_only_resolver)
    return raw if ok else ""


def _literal_only_resolver(host: str) -> list[str]:
    """解析搜索结果链接时不触发真实 DNS，仅拦截显式内网字面量与 localhost。"""
    return ["93.184.216.34"]


class _SoSearchParser(HTMLParser):
    """宽容解析 www.so.com 搜索结果 HTML（耐受畸形标签与空节点）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self._in_result = False
        self._result_depth = 0
        self._in_title_h3 = False
        self._in_title_link = False
        self._in_snippet = False
        self._snippet_depth = 0
        self._current_title: list[str] = []
        self._current_snippet: list[str] = []
        self._current_url = ""
        self._current_mdurl = ""
        self._title_parts: list[str] = []

    def _flush(self) -> None:
        title = re.sub(r"\s+", " ", "".join(self._current_title)).strip()
        snippet = re.sub(r"\s+", " ", "".join(self._current_snippet)).strip()
        raw_url = (self._current_mdurl or self._current_url).strip()
        if title and raw_url:
            self.items.append({"title": title[:300], "snippet": snippet[:600], "url": raw_url})
        self._current_title = []
        self._current_snippet = []
        self._current_url = ""
        self._current_mdurl = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        classes = set(cls.split())

        if tag == "li" and "res-list" in classes:
            if self._in_result:
                self._flush()
            self._in_result = True
            self._result_depth = 1
            return

        if not self._in_result:
            return

        if tag == "li":
            self._result_depth += 1

        if tag == "h3" and ("res-title" in classes or not self._current_title):
            self._in_title_h3 = True
        elif tag == "a" and self._in_title_h3 and not self._in_title_link:
            self._in_title_link = True
            if not self._current_url:
                self._current_url = attr_map.get("href", "")
            if not self._current_mdurl:
                self._current_mdurl = attr_map.get("data-mdurl", "")
        elif tag in ("p", "div", "span") and (
            "res-desc" in classes
            or "res-list-summary" in classes
            or "res-comm-con" in classes
        ):
            self._in_snippet = True
            self._snippet_depth = 1
        elif self._in_snippet and tag in ("p", "div", "span"):
            self._snippet_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._in_result:
            return
        if self._in_title_link and tag == "a":
            self._in_title_link = False
        if self._in_title_h3 and tag == "h3":
            self._in_title_h3 = False
        if self._in_snippet and tag in ("p", "div", "span"):
            self._snippet_depth -= 1
            if self._snippet_depth <= 0:
                self._in_snippet = False
        if tag == "li":
            self._result_depth -= 1
            if self._result_depth <= 0:
                self._flush()
                self._in_result = False

    def handle_data(self, data: str) -> None:
        if not self._in_result or not data:
            return
        if self._in_title_link:
            self._current_title.append(data)
        elif self._in_snippet:
            self._current_snippet.append(data)

    def close(self) -> None:
        super().close()
        if self._in_result:
            self._flush()
            self._in_result = False


class _TextExtractor(HTMLParser):
    """剥离 script/style/noscript/svg 后提取可读正文文本。"""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self.SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            text = data.strip()
            if text:
                self.chunks.append(text)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.chunks)).strip()


def parse_so_search_html(
    html: str,
    resolver: Callable[[str], list[str]] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """解析 360 搜索结果页；命中验证码返回 ([], True)。"""
    if not html or not html.strip():
        return [], False
    compact = re.sub(r"\s+", " ", html[:8000])
    if CAPTCHA_RE.search(compact):
        # 仅当没有正常搜索结果容器或明确为验证标题时判定为验证码页
        if "res-list" not in html or re.search(r"<title[^>]*>.*?(?:验证|captcha)", compact, re.I):
            return [], True

    parser = _SoSearchParser()
    parser.feed(html)
    parser.close()

    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for raw in parser.items:
        target = unwrap_so_link(raw["url"], resolver=resolver)
        if not target or target in seen_urls:
            continue
        seen_urls.add(target)
        results.append(
            {
                "title": raw["title"],
                "snippet": raw["snippet"],
                "url": target,
                "source": "so.com",
            }
        )
    return results, False


def _default_http_get(url: str, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = MAX_FETCH_BYTES) -> bytes:
    opener = urllib.request.build_opener(NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"})
    with opener.open(req, timeout=timeout) as response:
        return response.read(max_bytes)


def extract_subject_tokens(subject: ResearchSubject, legal_person: str = "") -> list[str]:
    """提取用于放宽相关度过滤的核心词（简称、英文别名、全称核心词、法人）。"""
    tokens: list[str] = []

    def _add(tok: str) -> None:
        cleaned = tok.strip()
        if len(cleaned) >= 2 and cleaned.lower() not in {t.lower() for t in tokens}:
            tokens.append(cleaned)

    if subject.company_short_name:
        _add(subject.company_short_name)
        for eng in ENGLISH_TOKEN_RE.findall(subject.company_short_name):
            _add(eng)
        chinese = re.sub(r"[A-Za-z0-9\s\-_]+", "", subject.company_short_name)
        if len(chinese) >= 2:
            _add(chinese)
            stripped = re.sub(r"(?:科技|网络|信息|智能|数字|软件)$", "", chinese)
            if len(stripped) >= 2:
                _add(stripped)

    if subject.company_full_name:
        core = COMPANY_SUFFIX_RE.sub("", subject.company_full_name.strip()).strip()
        _add(core)
        core_no_city = CITY_PREFIX_RE.sub("", core).strip()
        if len(core_no_city) >= 2:
            _add(core_no_city)
        for eng in ENGLISH_TOKEN_RE.findall(subject.company_full_name):
            if eng.lower() not in ENGLISH_STOPWORDS:
                _add(eng)

    if subject.sider_company:
        for eng in ENGLISH_TOKEN_RE.findall(subject.sider_company):
            if eng.lower() not in ENGLISH_STOPWORDS:
                _add(eng)

    if legal_person:
        _add(legal_person)

    return tokens


def matches_subject(item: dict[str, Any], tokens: list[str]) -> bool:
    """只要标题、摘要或 URL 命中任一核心词即保留。"""
    if not tokens:
        return True
    haystack = " ".join(
        str(item.get(key, "")) for key in ("title", "snippet", "url", "description", "name")
    ).lower()
    return any(token.lower() in haystack for token in tokens)


def build_company_queries(subject: ResearchSubject, legal_person: str = "") -> list[str]:
    """构造多组中文公开检索关键词。"""
    queries: list[str] = []
    short = subject.company_short_name.strip()
    full = subject.company_full_name.strip()
    primary = short or CITY_PREFIX_RE.sub("", COMPANY_SUFFIX_RE.sub("", full)).strip() or full
    if primary:
        queries.append(f"{primary} 官网 产品")

    eng_aliases = ENGLISH_TOKEN_RE.findall(f"{short} {full}")
    if eng_aliases:
        queries.append(f"{eng_aliases[0]} 官网 报道")

    extra_terms: list[str] = []
    if legal_person:
        extra_terms.append(legal_person)
    elif subject.work_address:
        city_match = CITY_PREFIX_RE.match(subject.work_address.strip())
        if city_match:
            extra_terms.append(city_match.group(0))
    if subject.company_tags:
        for tag in subject.company_tags:
            if tag not in GENERIC_COMPANY_TAGS and len(tag) <= 12:
                extra_terms.append(tag)
                break
    if full and full != primary:
        suffix_query = " ".join([primary] + extra_terms[:2] + ["融资 团队"]).strip()
        queries.append(suffix_query)
    elif extra_terms:
        queries.append(" ".join([primary] + extra_terms[:2]).strip())

    # 去重并限制最多 3 组查询控制延迟
    deduped: list[str] = []
    for q in queries:
        if q and q not in deduped:
            deduped.append(q)
    return deduped[:3]


def extract_industry_keywords(subject: ResearchSubject) -> list[str]:
    """从 topic / 标签 / 业务简介 / 岗位职责中提炼 1–2 个赛道关键词。"""
    if subject.topic.strip():
        return [subject.topic.strip()]

    corpus_parts = [
        " ".join(subject.company_tags),
        subject.business_info,
        subject.sider_company,
        subject.company_profile_text,
    ]
    for role in subject.roles[:2]:
        corpus_parts.append(role.job_title)
        corpus_parts.append(role.jd_text[:1000])
    corpus = " ".join(corpus_parts)

    keywords: list[str] = []
    for pattern, label in INDUSTRY_HINT_PATTERNS:
        if re.search(pattern, corpus, re.I) and label not in keywords:
            keywords.append(label)
        if len(keywords) >= 2:
            return keywords

    for tag in subject.company_tags:
        cleaned = tag.strip()
        if cleaned and cleaned not in GENERIC_COMPANY_TAGS and cleaned not in keywords:
            keywords.append(cleaned)
        if len(keywords) >= 2:
            return keywords

    if subject.roles and subject.roles[0].job_title:
        keywords.append(f"{subject.roles[0].job_title} 行业")
    return keywords[:2] or ["人工智能 SaaS"]


def _is_high_value_url(url: str, subject: ResearchSubject) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if any(host == d or host.endswith("." + d) for d in HIGH_VALUE_DOMAINS):
        return True
    for alias in ENGLISH_TOKEN_RE.findall(f"{subject.company_short_name} {subject.company_full_name}"):
        if len(alias) >= 3 and alias.lower() in host:
            return True
    return False


def is_company_info_scarce(items: list[dict[str, Any]], subject: ResearchSubject) -> bool:
    """判定公司公开信息是否稀缺：有效条目 < 2，或缺失官网与主流媒体报道。"""
    if len(items) < 2:
        return True
    aliases = [a.lower() for a in ENGLISH_TOKEN_RE.findall(f"{subject.company_short_name} {subject.company_full_name}") if len(a) >= 3]
    for item in items:
        url = str(item.get("url", "")).lower()
        title = str(item.get("title", ""))
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if any(host == d or host.endswith("." + d) for d in MAINSTREAM_MEDIA_DOMAINS):
            return False
        if "官网" in title or "官方网站" in title:
            return False
        if aliases and any(alias in host for alias in aliases):
            return False
    return True


def fetch_page_excerpt(
    url: str,
    http_get: Callable[[str, float, int], bytes] | None = None,
    resolver: Callable[[str], list[str]] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_FETCH_BYTES,
    max_chars: int = MAX_EXCERPT_CHARS,
) -> dict[str, str]:
    """安全直读公网网页正文摘要，遇 SSRF 风险、验证码或登录墙立即跳过。"""
    ok, reason = is_safe_public_url(url, resolver=resolver)
    if not ok:
        return {"url": url, "status": "skipped", "reason": f"unsafe_url:{reason}", "excerpt": ""}

    getter = http_get or _default_http_get
    try:
        raw_bytes = getter(url, timeout, max_bytes)
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
        return {"url": url, "status": "degraded", "reason": "fetch_failed", "excerpt": ""}

    html = raw_bytes[:max_bytes].decode("utf-8", errors="replace")
    if CAPTCHA_RE.search(html[:6000]):
        return {"url": url, "status": "degraded", "reason": "captcha", "excerpt": ""}

    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    text = extractor.get_text()
    if len(text) < 40 and LOGIN_WALL_RE.search(text):
        return {"url": url, "status": "degraded", "reason": "login_wall", "excerpt": ""}
    if not text:
        return {"url": url, "status": "degraded", "reason": "empty_content", "excerpt": ""}

    return {"url": url, "status": "ok", "reason": "", "excerpt": text[:max_chars]}


class WebSearchPlugin(CollectorPlugin):
    """公开检索插件：360 搜索主力 + GitHub/iTunes 辅助 + 安全直读 + 行业补查。"""

    name = "web_search"

    def __init__(
        self,
        http_get: Callable[[str, float, int], bytes] | None = None,
        resolver: Callable[[str], list[str]] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        fetch_excerpts: bool = True,
    ) -> None:
        self._http_get = http_get or _default_http_get
        self._resolver = resolver
        self.timeout = timeout
        self.fetch_excerpts = fetch_excerpts

    def _search_so(self, query: str) -> tuple[list[dict[str, str]], bool, str]:
        url = SO_SEARCH_URL + "?" + urllib.parse.urlencode({"q": query})
        try:
            raw = self._http_get(url, self.timeout, MAX_FETCH_BYTES)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            LOG.warning("so.com search failed: %s", type(exc).__name__)
            return [], False, "so_network_error"
        html = raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
        items, is_captcha = parse_so_search_html(html, resolver=self._resolver)
        if is_captcha:
            return [], True, "captcha"
        return items, False, ""

    def _search_github(self, term: str) -> tuple[list[dict[str, Any]], str]:
        if not term:
            return [], "skipped"
        url = GITHUB_SEARCH_URL + "?" + urllib.parse.urlencode({"q": term, "per_page": 5})
        try:
            raw = self._http_get(url, self.timeout, MAX_FETCH_BYTES)
            payload = json.loads(raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
            return [], "degraded"
        items: list[dict[str, Any]] = []
        for repo in (payload.get("items") or [])[:5]:
            if not isinstance(repo, dict):
                continue
            html_url = str(repo.get("html_url", ""))
            if not html_url.startswith("https://"):
                continue
            items.append(
                {
                    "title": str(repo.get("full_name", "")),
                    "snippet": str(repo.get("description") or "")[:400],
                    "url": html_url,
                    "source": "github",
                    "stars": int(repo.get("stargazers_count") or 0),
                }
            )
        return items, "ok"

    def _search_itunes(self, term: str) -> tuple[list[dict[str, Any]], str]:
        if not term:
            return [], "skipped"
        url = ITUNES_SEARCH_URL + "?" + urllib.parse.urlencode(
            {"term": term, "country": "cn", "entity": "software", "limit": 5}
        )
        try:
            raw = self._http_get(url, self.timeout, MAX_FETCH_BYTES)
            payload = json.loads(raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
            return [], "degraded"
        items: list[dict[str, Any]] = []
        for app in (payload.get("results") or [])[:5]:
            if not isinstance(app, dict):
                continue
            track_url = str(app.get("trackViewUrl", ""))
            if not track_url.startswith("https://"):
                continue
            items.append(
                {
                    "title": str(app.get("trackName", "")),
                    "snippet": str(app.get("description") or "")[:400],
                    "url": track_url,
                    "source": "itunes",
                    "seller": str(app.get("sellerName") or ""),
                }
            )
        return items, "ok"

    def search_industry(self, topic_keywords: list[str] | str) -> SourceResult:
        """执行行业/赛道补充检索（市场规模、竞争格局、商业模式、代表玩家）。"""
        if isinstance(topic_keywords, str):
            keywords = [topic_keywords.strip()] if topic_keywords.strip() else []
        else:
            keywords = [str(k).strip() for k in topic_keywords if str(k).strip()]
        keywords = keywords[:2]
        if not keywords:
            return SourceResult(source="industry_search", status="skipped", reason="missing_topic_keywords")

        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        warnings: list[str] = []
        captcha_hit = False
        error_count = 0

        for kw in keywords:
            for suffix in ("市场规模 竞争格局", "商业模式 代表玩家"):
                found, is_captcha, err = self._search_so(f"{kw} {suffix}")
                if is_captcha:
                    captcha_hit = True
                    warnings.append("captcha")
                    break
                if err:
                    error_count += 1
                    warnings.append(err)
                    continue
                for row in found:
                    if row["url"] not in seen_urls:
                        seen_urls.add(row["url"])
                        row["query_keyword"] = kw
                        items.append(row)
            if captcha_hit:
                break

        if self.fetch_excerpts and items and not captcha_hit:
            for row in items[:2]:
                excerpt_info = fetch_page_excerpt(
                    row["url"],
                    http_get=self._http_get,
                    resolver=self._resolver,
                    timeout=self.timeout,
                )
                if excerpt_info["status"] == "ok":
                    row["excerpt"] = excerpt_info["excerpt"]

        if captcha_hit:
            return SourceResult(
                source="industry_search",
                status="degraded",
                items=items,
                data={"keywords": keywords},
                reason="captcha",
                warnings=warnings,
            )
        if not items and error_count > 0:
            return SourceResult(
                source="industry_search",
                status="degraded",
                items=[],
                data={"keywords": keywords},
                reason="so_network_error",
                warnings=warnings,
            )
        return SourceResult(
            source="industry_search",
            status="ok",
            items=items,
            data={"keywords": keywords},
            warnings=warnings,
        )

    def collect(self, subject: ResearchSubject, legal_person: str = "") -> SourceResult:
        if subject.mode == "industry":
            keywords = extract_industry_keywords(subject)
            return self.search_industry(keywords)

        tokens = extract_subject_tokens(subject, legal_person=legal_person)
        queries = build_company_queries(subject, legal_person=legal_person)
        if not queries:
            return SourceResult(source=self.name, status="skipped", reason="missing_query")

        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        warnings: list[str] = []
        sub_sources: dict[str, str] = {}
        captcha_hit = False
        so_errors = 0

        for query in queries:
            found, is_captcha, err = self._search_so(query)
            if is_captcha:
                captcha_hit = True
                warnings.append("captcha")
                break
            if err:
                so_errors += 1
                warnings.append(err)
                continue
            for row in found:
                if row["url"] in seen_urls:
                    continue
                if matches_subject(row, tokens):
                    seen_urls.add(row["url"])
                    items.append(row)

        if captcha_hit:
            sub_sources["so.com"] = "degraded:captcha"
            return SourceResult(
                source=self.name,
                status="degraded",
                items=items,
                data={"queries": queries, "sub_sources": sub_sources, "tokens": tokens},
                reason="captcha",
                warnings=warnings,
            )

        sub_sources["so.com"] = "degraded" if (not items and so_errors == len(queries)) else "ok"

        # 辅助渠道：GitHub 公开仓库 & Apple iTunes（全部软降级）
        eng_terms = [
            tok
            for tok in ENGLISH_TOKEN_RE.findall(
                f"{subject.company_short_name} {subject.company_full_name} {subject.sider_company}"
            )
            if tok.lower() not in ENGLISH_STOPWORDS
        ]
        gh_term = eng_terms[0] if eng_terms else subject.company_short_name
        gh_items, gh_status = self._search_github(gh_term)
        sub_sources["github"] = gh_status
        for row in gh_items:
            if row["url"] not in seen_urls and matches_subject(row, tokens):
                seen_urls.add(row["url"])
                items.append(row)

        itunes_term = subject.company_short_name or (eng_terms[0] if eng_terms else "")
        itunes_items, itunes_status = self._search_itunes(itunes_term)
        sub_sources["itunes"] = itunes_status
        for row in itunes_items:
            if row["url"] not in seen_urls and matches_subject(row, tokens):
                seen_urls.add(row["url"])
                items.append(row)

        # 高价值页面安全正文直读
        if self.fetch_excerpts and items:
            fetched = 0
            for row in items:
                if fetched >= MAX_EXCERPT_PAGES:
                    break
                if _is_high_value_url(row["url"], subject):
                    excerpt_info = fetch_page_excerpt(
                        row["url"],
                        http_get=self._http_get,
                        resolver=self._resolver,
                        timeout=self.timeout,
                    )
                    if excerpt_info["status"] == "ok":
                        row["excerpt"] = excerpt_info["excerpt"]
                    else:
                        warnings.append(f"excerpt:{excerpt_info['reason']}")
                    fetched += 1

        if sub_sources["so.com"] == "degraded" and not items:
            return SourceResult(
                source=self.name,
                status="degraded",
                items=[],
                data={"queries": queries, "sub_sources": sub_sources, "tokens": tokens},
                reason="so_network_error",
                warnings=warnings,
            )

        return SourceResult(
            source=self.name,
            status="ok",
            items=items,
            data={"queries": queries, "sub_sources": sub_sources, "tokens": tokens},
            warnings=warnings,
        )
