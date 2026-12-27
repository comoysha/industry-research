"""四大社媒插件单测：严格白名单、禁抓平台、风控/超时/离线软降级、tab 必关与 4 直达链接。"""

from __future__ import annotations

import json
import time
import unittest
import urllib.parse

from industry_research.browser.orca import Browser
from industry_research.core.contracts import ResearchSubject, SourceResult
from industry_research.core.pipeline import ResearchPipeline
from industry_research.plugins import PLUGIN_REGISTRY
from industry_research.plugins.base import CollectorPlugin
from industry_research.plugins.social import (
    FORBIDDEN_DOMAINS,
    FORBIDDEN_PLATFORMS,
    SUPPORTED_PLATFORMS,
    SocialMediaPlugin,
    build_social_search_links,
)
from industry_research.plugins.web_search import WebSearchPlugin


class _FakeSocialRunner:
    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.created_pages: list[str] = []
        self.closed_pages: list[str] = []
        self.tabs: dict[str, dict[str, object]] = {}
        self._seq = 0

    def __call__(self, *args: str) -> dict[str, object]:
        if args[:2] == ("tab", "create"):
            self._seq += 1
            page_id = f"soc-{self._seq}"
            url = args[args.index("--url") + 1]
            status = 200
            if self.mode == "login_wall":
                status = 401
            elif self.mode == "rate_limited":
                status = 429
            self.tabs[page_id] = {"browserPageId": page_id, "profileId": "default", "url": url, "httpStatus": status}
            self.created_pages.append(page_id)
            return {"browserPageId": page_id}
        if args[:2] == ("tab", "close"):
            page_id = args[args.index("--page") + 1]
            self.closed_pages.append(page_id)
            self.tabs.pop(page_id, None)
            return {}
        if args[:2] == ("tab", "list"):
            return {"tabs": list(self.tabs.values())}
        if args[0] == "eval":
            page_id = args[args.index("--page") + 1]
            url = str(self.tabs.get(page_id, {}).get("url") or "")
            if self.mode == "captcha":
                return {
                    "result": json.dumps(
                        {"url": url, "title": "安全验证", "body_text": "请拖动滑块完成验证码", "items": []}
                    )
                }
            if self.mode == "timeout":
                time.sleep(0.35)
            return {
                "result": json.dumps(
                    {
                        "url": url,
                        "title": "搜索结果",
                        "body_text": "正常搜索结果页面",
                        "items": [
                            {"title": f"条目{i}", "snippet": f"示例星栅摘要{i}", "url": f"https://example.com/{i}"}
                            for i in range(7)
                        ],
                        "official_account": {"name": "示例星栅官方", "bio": "3D AI", "followers": "", "verified": True},
                    },
                    ensure_ascii=False,
                )
            }
        raise AssertionError(f"Unexpected command: {args}")


class _StubCollector(CollectorPlugin):
    def __init__(self, name: str, result: SourceResult) -> None:
        self.name = name
        self._result = result

    def collect(self, subject: ResearchSubject) -> SourceResult:
        return self._result


class _StubWeb(WebSearchPlugin):
    def __init__(self) -> None:
        super().__init__(fetch_excerpts=False)

    def collect(self, subject: ResearchSubject, legal_person: str = "") -> SourceResult:
        return SourceResult(
            source="web_search",
            status="ok",
            items=[
                {"title": "示例星栅报道1", "url": "https://news.example.org/1"},
                {"title": "示例星栅报道2", "url": "https://journal.example.org/2"},
            ],
        )


class SocialPluginTest(unittest.TestCase):
    def test_whitelist_and_forbidden_platforms(self) -> None:
        self.assertEqual(SUPPORTED_PLATFORMS, ("bilibili", "zhihu", "xiaohongshu", "douyin"))
        self.assertIn("boss", PLUGIN_REGISTRY)
        self.assertIn("social", PLUGIN_REGISTRY)
        for bad in FORBIDDEN_PLATFORMS:
            self.assertNotIn(bad, SUPPORTED_PLATFORMS)
            with self.assertRaises(ValueError):
                SocialMediaPlugin(platforms=(bad,))
        links = build_social_search_links("示例星栅 DemoStarGrid")
        self.assertEqual(set(links.keys()), set(SUPPORTED_PLATFORMS))
        encoded = urllib.parse.quote("示例星栅 DemoStarGrid", safe="")
        for url in links.values():
            self.assertTrue(url.startswith("https://"))
            self.assertIn(encoded, url)
            for dom in FORBIDDEN_DOMAINS:
                self.assertNotIn(dom, url)

    def test_success_and_soft_degradation_matrix_closes_tabs(self) -> None:
        subject = ResearchSubject(company_short_name="示例星栅", company_full_name="杭州示例星栅虚构科技有限公司")

        ok_runner = _FakeSocialRunner(mode="ok")
        ok_browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=ok_runner)
        ok_plugin = SocialMediaPlugin(browser=ok_browser, delay_range=(0.0, 0.0), sleep_fn=lambda _: None)
        ok_res = ok_plugin.collect(subject)
        self.assertEqual(ok_res.status, "ok")
        self.assertEqual(set(ok_res.data["search_links"].keys()), set(SUPPORTED_PLATFORMS))
        for plat in SUPPORTED_PLATFORMS:
            info = ok_res.data["platforms"][plat]
            self.assertEqual(info["status"], "ok")
            self.assertEqual(len(info["items"]), 5)
            self.assertTrue(info["official_account"]["verified"])
        self.assertEqual(set(ok_runner.created_pages), set(ok_runner.closed_pages))

        for mode, expected_status in (
            ("captcha", "degraded:captcha"),
            ("login_wall", "degraded:login_wall"),
            ("rate_limited", "degraded:rate_limited"),
        ):
            runner = _FakeSocialRunner(mode=mode)
            browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=runner)
            plugin = SocialMediaPlugin(browser=browser, delay_range=(0.0, 0.0), sleep_fn=lambda _: None)
            res = plugin.collect(subject)
            self.assertEqual(res.status, "degraded")
            self.assertEqual(set(res.data["search_links"].keys()), set(SUPPORTED_PLATFORMS))
            for plat in SUPPORTED_PLATFORMS:
                self.assertEqual(res.data["platforms"][plat]["status"], expected_status)
            self.assertEqual(set(runner.created_pages), set(runner.closed_pages))

        # 超时软降级（等线程结束核验 tab 已关闭）
        timeout_runner = _FakeSocialRunner(mode="timeout")
        timeout_browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=timeout_runner)
        timeout_plugin = SocialMediaPlugin(
            browser=timeout_browser,
            platforms=("bilibili",),
            delay_range=(0.0, 0.0),
            per_platform_timeout=1.0,
            sleep_fn=lambda _: None,
        )
        # 用较短 patch 触发 timeout
        timeout_plugin.per_platform_timeout = 0.05
        timeout_res = timeout_plugin.collect(subject)
        self.assertEqual(timeout_res.data["platforms"]["bilibili"]["status"], "degraded:timeout")
        self.assertEqual(set(timeout_res.data["search_links"].keys()), set(SUPPORTED_PLATFORMS))
        time.sleep(0.45)
        self.assertEqual(set(timeout_runner.created_pages), set(timeout_runner.closed_pages))

        # 浏览器不可用
        offline_plugin = SocialMediaPlugin(browser_factory=lambda: None)
        offline_res = offline_plugin.collect(subject)
        self.assertEqual(offline_res.status, "degraded")
        self.assertEqual(set(offline_res.data["search_links"].keys()), set(SUPPORTED_PLATFORMS))
        for plat in SUPPORTED_PLATFORMS:
            self.assertEqual(offline_res.data["platforms"][plat]["status"], "degraded:browser_unavailable")

    def test_pipeline_wires_boss_and_social_with_skip_options(self) -> None:
        subject = ResearchSubject(company_short_name="示例星栅", company_full_name="杭州示例星栅虚构科技有限公司", brand_id="b1")
        captured_prompts: list[str] = []

        def fake_llm(prompt: str) -> str:
            captured_prompts.append(prompt)
            return (
                "## 工商速览与硬伤核验\n\n| 维度 | 事实 |\n| --- | --- |\n| 状态 | 存续 |\n\n"
                "## 公司业务与产品实况\n\n空间计算与3D重建产品矩阵。\n\n"
                "## 所在行业与赛道分析\n\n3D AI 行业处于落地期。\n\n"
                "## 岗位拆解与人岗匹配评估\n\n虚构岗位的要求包括维护库存演练验收清单。\n\n"
                "## 面试业务切入点与必问清单\n\n1. 当前付费场景是什么？\n\n"
                "## 证据来源与社媒直达\n\n- BOSS 简介\n"
            )

        boss_stub = _StubCollector(
            "boss",
            SourceResult(
                source="boss",
                status="ok",
                data={
                    "company_profile_text": "BOSS公司主页介绍",
                    "other_jobs": [{"job_title": "算法专家", "salary": "11-22K", "city": "杭州", "experience": "5年"}],
                },
            ),
        )
        social_stub = _StubCollector(
            "social",
            SourceResult(source="social", status="degraded", reason="degraded:captcha"),
        )
        pipe = ResearchPipeline(
            qcc_plugin=_StubCollector("qcc", SourceResult(source="qcc", status="ok")),
            web_search_plugin=_StubWeb(),
            boss_plugin=boss_stub,
            social_plugin=social_stub,
            llm_runner=fake_llm,
        )
        out = pipe.run(subject, write_archive=False)
        self.assertEqual(out["sources_status"]["boss"]["status"], "ok")
        self.assertEqual(out["sources_status"]["social"]["status"], "degraded")
        self.assertIn("BOSS公司主页介绍", captured_prompts[0])
        self.assertIn("算法专家", captured_prompts[0])
        # 不原地修改调用方传入的 subject
        self.assertEqual(subject.company_profile_text, "")
        self.assertEqual(subject.other_jobs, [])

        skipped = pipe.collect_evidence(subject, skip_boss=True, skip_social=True)
        self.assertEqual(skipped.get_source("boss").status, "skipped")
        self.assertEqual(skipped.get_source("social").status, "skipped")


if __name__ == "__main__":
    unittest.main()
