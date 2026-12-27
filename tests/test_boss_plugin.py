"""Orca 浏览器层、BOSS FavoritesManager 与 BossCompanyPlugin 单测（全 mock，零真实浏览器）。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from industry_research.browser.orca import (
    FAVORITES_URL,
    Browser,
    OrcaCommandError,
    detect_block,
    is_favorites,
)
from industry_research.core.contracts import ResearchSubject
from industry_research.plugins.boss import (
    BossCompanyPlugin,
    FavoritesManager,
    build_enriched_task,
    build_favorites_extract_js,
    group_cards_into_tasks,
    parse_favorites_payload,
)


class _FakeOrcaRunner:
    def __init__(
        self,
        *,
        eval_by_url: dict[str, object] | None = None,
        http_status_by_url: dict[str, int] | None = None,
        tabs_initial: list[dict[str, object]] | None = None,
        raise_on_eval: Exception | None = None,
    ) -> None:
        self.eval_by_url = eval_by_url or {}
        self.http_status_by_url = http_status_by_url or {}
        self.raise_on_eval = raise_on_eval
        self.tabs: dict[str, dict[str, object]] = {
            str(t["browserPageId"]): dict(t) for t in (tabs_initial or [])
        }
        self.created_pages: list[str] = []
        self.closed_pages: list[str] = []
        self.commands: list[tuple[str, ...]] = []
        self._seq = 0

    def __call__(self, *args: str) -> dict[str, object]:
        self.commands.append(args)
        if args[:2] == ("tab", "create"):
            self._seq += 1
            page_id = f"tmp-page-{self._seq}"
            url = args[args.index("--url") + 1]
            profile = args[args.index("--profile") + 1] if "--profile" in args else "default"
            self.tabs[page_id] = {
                "browserPageId": page_id,
                "profileId": profile,
                "url": url,
                "title": "",
                "httpStatus": self.http_status_by_url.get(url, 200),
            }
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
            expr = args[args.index("--expression") + 1]
            tab = self.tabs.get(page_id, {})
            url = str(tab.get("url") or "")
            if self.raise_on_eval is not None:
                raise self.raise_on_eval
            if "body: (document.body" in expr:
                return {
                    "result": json.dumps(
                        {
                            "url": url,
                            "title": str(tab.get("title") or ""),
                            "body": "",
                            "risk": False,
                        }
                    )
                }
            val = self.eval_by_url.get(url, {})
            return {"result": json.dumps(val, ensure_ascii=False)}
        raise AssertionError(f"Unexpected Orca command: {args}")


class OrcaAndBossPluginTest(unittest.TestCase):
    def test_detect_block_and_is_favorites(self) -> None:
        self.assertEqual(detect_block(url="https://www.zhipin.com/security-check"), "captcha")
        self.assertEqual(detect_block(body_text="请拖动滑块完成安全验证"), "captcha")
        self.assertEqual(detect_block(body_text="极验验证码"), "captcha")
        self.assertEqual(detect_block(url="https://www.zhipin.com/web/user/?ka=login"), "login_wall")
        self.assertEqual(detect_block(title="账号登录"), "login_wall")
        self.assertEqual(detect_block(http_status=401), "login_wall")
        self.assertEqual(detect_block(http_status=429), "rate_limited")
        self.assertEqual(detect_block(http_status=403), "rate_limited")
        self.assertEqual(
            detect_block(url="https://www.zhipin.com/gongsi/abc.html", title="公司主页", body_text="正常内容", http_status=200),
            "none",
        )
        self.assertTrue(is_favorites(FAVORITES_URL))
        self.assertFalse(is_favorites("https://www.zhipin.com/web/geek/recommend?tab=1&sub=1"))

    def test_temp_tab_always_closes_on_exception_and_no_hijack(self) -> None:
        runner = _FakeOrcaRunner(
            tabs_initial=[
                {"browserPageId": "other-fav", "profileId": "default", "url": FAVORITES_URL},
            ]
        )
        browser = Browser(
            settings={"workspace": "path:/demo", "profile": "default", "page": "pinned-missing"},
            runner=runner,
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(OrcaCommandError):
            browser.favorite_page()

        with self.assertRaises(RuntimeError):
            with browser.temp_tab("https://www.zhipin.com/gongsi/test.html") as page:
                self.assertEqual(page, "tmp-page-1")
                raise RuntimeError("boom")
        self.assertEqual(runner.closed_pages, ["tmp-page-1"])

    def test_favorites_excludes_recommend_and_preserves_all_fields(self) -> None:
        js = build_favorites_extract_js()
        self.assertIn(".chat-history-wrap", js)
        self.assertIn(".item-recommend", js)
        self.assertIn("职位收藏", js)

        with self.assertRaises(RuntimeError):
            parse_favorites_payload({"favorites_confirmed": False, "cards": []})

        parsed = parse_favorites_payload(
            {
                "favorites_confirmed": True,
                "recommendations": 1,
                "cards": [
                    {
                        "job_id": "j1",
                        "job_href": "/job_detail/j1.html",
                        "job_title": "AI项目经理",
                        "company_short_name": "示例星栅",
                        "brand_id": "bid123",
                        "company_tags": ["A轮", "20-99人"],
                        "boss_name": "张女士",
                        "boss_title": "HR",
                        "class_name": "item-boss",
                    },
                    {
                        "job_id": "j_rec",
                        "job_href": "/job_detail/j_rec.html",
                        "job_title": "推荐干扰项",
                        "company_short_name": "推荐公司",
                        "class_name": "item-boss item-recommend",
                    },
                ],
            }
        )
        self.assertEqual(len(parsed["cards"]), 1)
        self.assertEqual(parsed["cards"][0]["job_id"], "j1")
        self.assertEqual(parsed["recommendations"], 2)

        tasks, skipped_exp, skipped_arch = group_cards_into_tasks(
            cards=parsed["cards"] + [{"job_id": "j_rec2", "is_recommend": True}],
            seen_job_ids=set(),
            archived_tokens=set(),
            existing_queue_keys=set(),
            only_new=True,
        )
        self.assertEqual(len(tasks), 1)
        self.assertEqual(skipped_exp, [])
        self.assertEqual(skipped_arch, [])

        enriched = build_enriched_task(
            tasks[0],
            [
                {
                    "url": "https://www.zhipin.com/job_detail/j1.html",
                    "company_full_name": "杭州示例星栅虚构科技有限公司",
                    "business_info": "空间计算与3D重建团队，虚构小组负责",
                    "sider_company": "示例星栅 DemoStarGrid",
                    "work_address": "示例园区 A 座",
                    "boss_active": "刚刚活跃",
                    "header_name": "AI项目经理",
                    "header_salary": "11-22K",
                    "header_meta": "杭州 5-10年 本科",
                    "job_tags": ["AI产品", "3D"],
                    "jd_text": "负责空间计算产品落地",
                }
            ],
        )
        for key in (
            "company_short_name",
            "company_full_name",
            "brand_id",
            "company_tags",
            "business_info",
            "sider_company",
            "work_address",
            "boss_active",
        ):
            self.assertTrue(enriched[key], f"missing task field {key}")
        role = enriched["roles"][0]
        for key in (
            "boss_name",
            "boss_title",
            "header_name",
            "header_salary",
            "header_meta",
            "job_tags",
            "jd_text",
        ):
            self.assertTrue(role[key], f"missing role field {key}")

    def test_legacy_state_readonly_import_and_risk_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_path = root / "legacy_state.json"
            new_path = root / "boss_favorites_state.json"
            legacy_payload = {
                "seen_job_ids": ["old-1", "old-2"],
                "completed": [{"company_key": "brand:x"}],
                "skipped_archived": [{"job_id": "arch-1"}],
                "skipped_expired": [{"job_id": "exp-1"}],
                "extra_ignored": "keep-untouched",
            }
            legacy_bytes = json.dumps(legacy_payload, ensure_ascii=False, indent=2).encode("utf-8")
            legacy_path.write_bytes(legacy_bytes)

            mgr = FavoritesManager(
                state_path=new_path,
                current_task_path=root / "current_task.json",
                lock_path=root / "fav.lock",
                legacy_state_path=legacy_path,
                archive_dir=root / "archive",
            )
            state = mgr.load_state()
            self.assertEqual(state["seen_job_ids"], ["old-1", "old-2"])
            self.assertEqual(state["completed"], [{"company_key": "brand:x"}])
            self.assertEqual(state["skipped_archived"], [{"job_id": "arch-1"}])
            self.assertEqual(state["skipped_expired"], [{"job_id": "exp-1"}])
            # 原旧文件一字未动
            self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
            self.assertTrue(new_path.is_file())

            mgr.trigger_risk_pause(state, "captcha")
            reloaded = mgr.load_state()
            self.assertTrue(reloaded["risk_paused"])
            self.assertEqual(reloaded["risk_reason"], "captcha")

    def test_boss_company_plugin_overview_jobs_and_risk_closes_tab(self) -> None:
        brand_id = "demo-star-grid123"
        company_url = f"https://www.zhipin.com/gongsi/{brand_id}.html"
        jobs_url = f"https://www.zhipin.com/gongsi/job/{brand_id}.html"
        runner = _FakeOrcaRunner(
            eval_by_url={
                company_url: {
                    "risk_blocked": False,
                    "company_name": "示例星栅科技",
                    "company_profile_text": "聚焦空间计算与三维重建",
                    "company_tags": ["A轮", "20-99人"],
                    "work_address": "杭州余杭",
                    "business_highlights": ["自研3D引擎"],
                    "other_jobs": [
                        {"job_title": "算法工程师", "salary": "11-22K", "city": "杭州", "experience": "3-5年"}
                    ],
                },
                jobs_url: {
                    "risk_blocked": False,
                    "other_jobs": [
                        {"job_title": "算法工程师", "salary": "11-22K", "city": "杭州", "experience": "3-5年"},
                        {"job_title": "产品经理", "salary": "11-22K", "city": "杭州", "experience": "5-10年"},
                    ],
                },
            }
        )
        browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=runner, sleep_fn=lambda _: None)
        plugin = BossCompanyPlugin(browser=browser, poll_attempts=2, poll_interval=0.0, sleep_fn=lambda _: None)
        subject = ResearchSubject(company_short_name="示例星栅", brand_id=brand_id)
        res = plugin.collect(subject)
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.data["company_profile_text"], "聚焦空间计算与三维重建")
        self.assertEqual(len(res.data["other_jobs"]), 2)
        self.assertEqual(set(runner.created_pages), set(runner.closed_pages))

        # 验证码风控场景：软降级且关闭临时 tab
        captcha_runner = _FakeOrcaRunner(
            eval_by_url={
                company_url: {"risk_blocked": True, "url": company_url, "title": "安全验证", "body_text": "拖动滑块"}
            }
        )
        captcha_browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=captcha_runner, sleep_fn=lambda _: None)
        captcha_plugin = BossCompanyPlugin(browser=captcha_browser, poll_attempts=2, poll_interval=0.0, sleep_fn=lambda _: None)
        cap_res = captcha_plugin.collect(subject)
        self.assertEqual(cap_res.status, "degraded")
        self.assertEqual(cap_res.reason, "degraded:captcha")
        self.assertEqual(set(captcha_runner.created_pages), set(captcha_runner.closed_pages))

        # 登录墙场景：401 软降级且关闭临时 tab
        login_runner = _FakeOrcaRunner(http_status_by_url={company_url: 401})
        login_browser = Browser(settings={"workspace": "path:/demo", "profile": "default"}, runner=login_runner, sleep_fn=lambda _: None)
        login_plugin = BossCompanyPlugin(browser=login_browser, poll_attempts=2, poll_interval=0.0, sleep_fn=lambda _: None)
        login_res = login_plugin.collect(subject)
        self.assertEqual(login_res.status, "degraded")
        self.assertEqual(login_res.reason, "degraded:login_wall")
        self.assertEqual(set(login_runner.created_pages), set(login_runner.closed_pages))

        # 无 brand_id 或无浏览器
        no_bid = plugin.collect(ResearchSubject(company_short_name="无ID公司"))
        self.assertEqual(no_bid.status, "degraded")
        self.assertEqual(no_bid.reason, "degraded:missing_brand_id")

        offline_plugin = BossCompanyPlugin(browser_factory=lambda: None)
        offline_res = offline_plugin.collect(subject)
        self.assertEqual(offline_res.status, "degraded")
        self.assertEqual(offline_res.reason, "degraded:browser_unavailable")


if __name__ == "__main__":
    unittest.main()
