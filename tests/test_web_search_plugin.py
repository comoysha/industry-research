"""公开检索插件单测：360 HTML 解析、跳转解包、验证码降级、SSRF 防护与行业补查。"""

from __future__ import annotations

import json
import unittest
import urllib.parse
from unittest.mock import patch

from industry_research.core.contracts import ResearchSubject
from industry_research.plugins.web_search import (
    MAX_EXCERPT_CHARS,
    WebSearchPlugin,
    extract_industry_keywords,
    fetch_page_excerpt,
    is_company_info_scarce,
    is_safe_public_url,
    parse_so_search_html,
    unwrap_so_link,
)

SO_HTML_FIXTURE = """
<!doctype html>
<html>
<head><title>示例星栅_360搜索</title></head>
<body>
<ul class="result">
  <li class="res-list">
    <h3 class="res-title">
      <a href="https://www.so.com/link?url=https%3A%2F%2Fnews.example.org%2Fp%2F123456789" target="_blank">示例星栅 DemoStarGrid 展示虚构原型的标签识读流程</a>
    </h3>
    <p class="res-desc">杭州示例星栅科技推出三维重建产品，团队来自虚构实验室。</p>
  </li>
  <li class="res-list">
    <h3 class="res-title">
      <a href="https://www.so.com/link?m=abc" data-mdurl="https://journal.example.org/article/987654.html">示例资讯：DemoStarGrid 示例星栅的 3D AI 落地路径</a>
    </h3>
    <div class="res-rich"><p class="res-desc">专注空间计算引擎与 AIGC 内容生产。</div>
  </li>
  <li class="res-list">
    <h3 class="res-title">
      <a href="https://www.so.com/link?url=https%3A%2F%2Fpapersail.example.org%2F">DemoPaperSail 示例纸帆科技官网</a>
    </h3>
    <p class="res-desc">AI Agent 工作流与企业级智能体平台。</p>
  </li>
  <li class="res-list">
    <h3 class="res-title">
      <a href="https://www.so.com/link?url=http%3A%2F%2F127.0.0.1%2Fsecret">应被丢弃的内网链接</a>
    </h3>
    <p class="res-desc">SSRF 测试</p>
  </li>
</ul>
</body>
</html>
"""

CAPTCHA_HTML_FIXTURE = """
<html><head><title>安全验证</title></head><body><div>请输入验证码以继续访问（captcha）</div></body></html>
"""


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


class WebSearchPluginTest(unittest.TestCase):
    def test_parse_so_html_extracts_fictional_links_and_drops_internal(self) -> None:
        items, is_captcha = parse_so_search_html(SO_HTML_FIXTURE)
        self.assertFalse(is_captcha)
        urls = [item["url"] for item in items]
        self.assertIn("https://news.example.org/p/123456789", urls)
        self.assertIn("https://journal.example.org/article/987654.html", urls)
        self.assertIn("https://papersail.example.org/", urls)
        self.assertFalse(any("127.0.0.1" in u for u in urls))

    def test_unwrap_so_link_and_empty_or_malformed_html(self) -> None:
        self.assertEqual(
            unwrap_so_link("https://www.so.com/link?url=https%3A%2F%2Fnews.example.org%2Fp%2F1"),
            "https://news.example.org/p/1",
        )
        self.assertEqual(unwrap_so_link("https://www.so.com/link?url=http%3A%2F%2F127.0.0.1%2Fa"), "")
        self.assertEqual(unwrap_so_link("file:///etc/passwd"), "")
        self.assertEqual(parse_so_search_html(""), ([], False))
        items, is_captcha = parse_so_search_html("<li class='res-list'><h3 class='res-title'><a href='https://valid.example.org'>broken")
        self.assertFalse(is_captcha)
        self.assertEqual(len(items), 1)

    def test_captcha_page_soft_degrades(self) -> None:
        def fake_get(url: str, timeout: float, max_bytes: int) -> bytes:
            return CAPTCHA_HTML_FIXTURE.encode("utf-8")

        plugin = WebSearchPlugin(http_get=fake_get, resolver=_public_resolver)
        res = plugin.collect(ResearchSubject(company_short_name="示例星栅"))
        self.assertEqual(res.status, "degraded")
        self.assertEqual(res.reason, "captcha")

    def test_ssrf_blocks_private_loopback_and_file_urls(self) -> None:
        for bad_url in (
            "http://127.0.0.1/admin",
            "http://localhost:8080/health",
            "http://10.0.0.5/internal",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "file:///etc/passwd",
            "ftp://example.com/a",
        ):
            with self.subTest(url=bad_url):
                ok, _ = is_safe_public_url(bad_url)
                self.assertFalse(ok)
                excerpt = fetch_page_excerpt(bad_url, http_get=lambda *_: b"should not fetch")
                self.assertEqual(excerpt["status"], "skipped")
                self.assertTrue(excerpt["reason"].startswith("unsafe_url:"))

        # 域名解析到私网 IP 也必须拦截
        ok, reason = is_safe_public_url("https://internal.example.com", resolver=lambda _h: ["192.168.1.10"])
        self.assertFalse(ok)
        self.assertEqual(reason, "blocked_resolved_ip")

    def test_fetch_page_excerpt_strips_scripts_and_truncates(self) -> None:
        long_text = "空间计算与三维重建产品实况。" * 300
        html = f"<html><head><style>.a{{color:red}}</style><script>alert(1)</script></head><body>{long_text}</body></html>"
        result = fetch_page_excerpt(
            "https://news.example.org/p/123456789",
            http_get=lambda *_: html.encode("utf-8"),
            resolver=_public_resolver,
        )
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("alert(1)", result["excerpt"])
        self.assertNotIn("color:red", result["excerpt"])
        self.assertLessEqual(len(result["excerpt"]), MAX_EXCERPT_CHARS)

    def test_collect_combines_so_github_itunes_and_scarce_detection(self) -> None:
        def fake_get(url: str, timeout: float, max_bytes: int) -> bytes:
            parsed = urllib.parse.urlsplit(url)
            if "so.com" in parsed.netloc:
                return SO_HTML_FIXTURE.encode("utf-8")
            if "api.github.com" in parsed.netloc:
                return json.dumps(
                    {
                        "items": [
                            {
                                "full_name": "demo-star-grid/demo-sdk",
                                "description": "DemoStarGrid 3D SDK",
                                "html_url": "https://code.example.org/demo-star-grid/demo-sdk",
                                "stargazers_count": 42,
                            }
                        ]
                    }
                ).encode("utf-8")
            if "itunes.apple.com" in parsed.netloc:
                raise OSError("itunes temporary failure")
            return b"<html><body><p>Fictional article body for DemoStarGrid.</p></body></html>"

        plugin = WebSearchPlugin(http_get=fake_get, resolver=_public_resolver)
        subject = ResearchSubject(
            company_short_name="示例星栅",
            company_full_name="杭州示例星栅虚构科技有限公司",
            sider_company="示例星栅 DemoStarGrid",
            company_tags=["空间计算", "AIGC"],
        )
        res = plugin.collect(subject)
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.data["sub_sources"]["github"], "ok")
        self.assertEqual(res.data["sub_sources"]["itunes"], "degraded")
        urls = [item["url"] for item in res.items]
        self.assertIn("https://news.example.org/p/123456789", urls)
        self.assertIn("https://journal.example.org/article/987654.html", urls)
        self.assertIn("https://code.example.org/demo-star-grid/demo-sdk", urls)
        with patch("industry_research.plugins.web_search.MAINSTREAM_MEDIA_DOMAINS", {"news.example.org"}):
            self.assertFalse(is_company_info_scarce(res.items, subject))

        # 有效条目 < 2 时判为稀缺并提炼行业关键词
        self.assertTrue(is_company_info_scarce(res.items[:1], subject))
        kws = extract_industry_keywords(subject)
        self.assertTrue(1 <= len(kws) <= 2)
        self.assertIn("空间计算 3D AI", kws)

        ind_res = plugin.search_industry(kws)
        self.assertEqual(ind_res.status, "ok")
        self.assertEqual(ind_res.source, "industry_search")
        self.assertTrue(ind_res.items)


if __name__ == "__main__":
    unittest.main()
