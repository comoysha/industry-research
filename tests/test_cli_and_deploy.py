"""Stage 3 端到端回归测试：统一 CLI、静默 precheck、安全部署/轮转/回滚与双模式流水线。"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse

from industry_research import cli, deploy
from industry_research.core.methodology import load_methodology
from industry_research.core.pipeline import ResearchPipeline
from industry_research.core.validator import measure_section_ratio, validate_report
from industry_research.plugins.qcc import QccPlugin
from industry_research.plugins.web_search import WebSearchPlugin
from industry_research.service.storage import open_database

SAMPLE_COMPANY_REPORT = """## 工商速览与硬伤核验
登记信息暂缺，模拟接口返回 402。

## 公司业务与产品实况
虚构企业示例星栅设计仓库标签的三维识读原型，尚未提供上线验收记录。

## 所在行业与赛道分析
虚构样本将标签识读拆为图像输入、标签定位与人工复核。试点可记录每批误读次数、复核用时与故障回退次数。两条虚构流程分别采用设备采购和按批次计费。需要了解部署环境、批次容错区间和维护预算，再比较两种交付方式。

## 岗位拆解与人岗匹配评估
岗位练习侧重整理验收口径与复核清单。可用一条模拟仓储流程检验技能要求。

## 面试业务切入点与必问清单
1. 如何记录标签误读？
2. 如何回退到人工复核？
"""

SAMPLE_INDUSTRY_REPORT = """## 赛道定位与核心结论
虚构研习以试点的标签识读正确率衡量产出。

## 市场格局与代表玩家
虚构样本包含设备团队与集成团队。

## 商业模式与关键变量
练习比较设备采购和按批次计费。

## 机会风险与切入判断
需在模拟场景中验证回退与复核流程。

## 证据来源与检索直达
- 模拟检索，2000-01-02。
"""


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_file() and not item.is_symlink():
            result[rel] = item.read_bytes()
    return result


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeOpener402:
    """模拟企查查 MCP：首次调用返回 HTTP 402 额度不足。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def open(self, req: object, timeout: float = 0.0) -> object:
        self.calls.append(getattr(req, "full_url", ""))
        raise urllib.error.HTTPError(
            url=getattr(req, "full_url", "https://agent.qcc.com/mcp/company/stream"),
            code=402,
            msg="Payment Required",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )


class _FakeTickHandler(http.server.BaseHTTPRequestHandler):
    received_bodies: list[bytes] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if self.path == "/tick":
            self.received_bodies.append(body)
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)


class TestPrecheckCli(unittest.TestCase):
    def test_precheck_reachable_and_unreachable_always_silent_exit_1(self) -> None:
        _FakeTickHandler.received_bodies = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeTickHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli.main(["precheck", "--url", f"http://127.0.0.1:{port}/tick"])
            self.assertEqual(rc, 1)
            self.assertEqual(out_buf.getvalue(), "")
            self.assertEqual(err_buf.getvalue(), "")
            self.assertEqual(_FakeTickHandler.received_bodies, [b""])
        finally:
            server.shutdown()
            server.server_close()

        closed_port = _find_free_port()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "_log_precheck_failure", return_value=None),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            rc = cli.main(["precheck", "--url", f"http://127.0.0.1:{closed_port}/tick"])
        self.assertEqual(rc, 1)
        self.assertEqual(out_buf.getvalue(), "")
        self.assertEqual(err_buf.getvalue(), "")

        # 同步校验 deploy 生成的兼容 precheck 脚本执行行为（静默退出码 1）
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "precheck"
            script.write_text(deploy.render_precheck_script(f"http://127.0.0.1:{closed_port}/tick"), encoding="utf-8")
            os.chmod(script, 0o755)
            proc = subprocess.run(["/bin/sh", str(script)], capture_output=True, text=True, check=False, timeout=5)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, "")


class TestResearchCliEndToEnd(unittest.TestCase):
    def _write_fake_qcc_config(self, path: Path) -> None:
        payload = {
            "mcpServers": {
                "qcc-company": {
                    "args": ["https://agent.qcc.com/mcp/company/stream"],
                    "env": {"QCC_AUTH": "fake-token-never-print"},
                },
                "qcc-risk": {
                    "args": ["https://agent.qcc.com/mcp/risk/stream"],
                    "env": {"QCC_AUTH": "fake-risk-token-never-print"},
                },
            }
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_company_research_task_json_no_notify_and_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "公司调查"
            db_path = root / "state" / "jobs.sqlite"
            qcc_cfg = root / "claude_desktop_config.json"
            self._write_fake_qcc_config(qcc_cfg)

            task_json_path = root / "current_task.json"
            task_payload = {
                "kind": "investigate_batch",
                "status": "in_progress",
                "tasks": [
                    {
                        "kind": "investigate",
                        "status": "pending",
                        "company_short_name": "其他公司",
                        "company_full_name": "杭州其他科技有限公司",
                        "brand_id": "other-brand",
                        "roles": [{"job_title": "产品经理", "jd_text": "其他 JD"}],
                    },
                    {
                        "kind": "investigate",
                        "status": "pending",
                        "company_short_name": "示例星栅",
                        "company_full_name": "杭州示例星栅虚构科技有限公司",
                        "brand_id": "demo-star-grid-001",
                        "company_tags": ["A轮", "20-99人", "空间计算"],
                        "business_info": "示例星栅科技（DemoStarGrid）由虚构原型小组创立，专注三维重建与空间计算。",
                        "sider_company": "DemoStarGrid 示例星栅",
                        "work_address": "示例园区 A 座",
                        "boss_active": "刚刚活跃",
                        "roles": [
                            {
                                "job_title": "AI项目经理",
                                "header_salary": "11-22K",
                                "jd_text": "负责 仓储标签识读原型验收演练与跨团队统筹。",
                                "work_address": "示例园区 A 座",
                            }
                        ],
                    },
                ],
            }
            original_task_bytes = json.dumps(task_payload, ensure_ascii=False, indent=2).encode("utf-8")
            task_json_path.write_bytes(original_task_bytes)

            captured_prompts: list[str] = []

            def fake_llm(prompt: str) -> str:
                captured_prompts.append(prompt)
                return SAMPLE_COMPANY_REPORT

            fake_opener = _FakeOpener402()
            qcc_plugin = QccPlugin(
                config_path=qcc_cfg,
                opener_factory=lambda: fake_opener,
            )

            industry_calls: list[str] = []

            def fake_http_get(url: str, timeout: float = 10.0, max_bytes: int = 512000) -> bytes:
                decoded = urllib.parse.unquote_plus(url)
                if "so.com/s?q=" in url:
                    if any(term in decoded for term in ("市场规模", "竞争格局", "商业模式", "代表玩家")):
                        industry_calls.append(decoded)
                        return (
                            '<html><body><ul class="res-list">'
                            '<li class="res-list"><h3><a href="https://example.org/spatial-industry">'
                            "空间计算与三维重建行业报告</a></h3>"
                            '<p class="res-desc">分析市场格局、代表玩家与商业模式。</p></li>'
                            "</ul></body></html>"
                        ).encode("utf-8")
                    return b'<html><body><ul class="res-list"></ul></body></html>'
                if "api.github.com" in url or "itunes.apple.com" in url:
                    return b"{}"
                return b"<html><body>sample</body></html>"

            web_plugin = WebSearchPlugin(
                http_get=fake_http_get,
                resolver=lambda host: ["93.184.216.34"],
            )
            methodology = load_methodology()
            pipeline = ResearchPipeline(
                methodology=methodology,
                qcc_plugin=qcc_plugin,
                web_search_plugin=web_plugin,
                skip_boss=True,
                skip_social=True,
                llm_runner=fake_llm,
                archive_dir=archive_dir,
            )

            out_name = "2000-01-02_示例星栅_AI项目经理_v2.md"
            parser = cli._build_parser()
            args = parser.parse_args(
                [
                    "research",
                    "--mode",
                    "company",
                    "--task-json",
                    str(task_json_path),
                    "--short-name",
                    "示例星栅",
                    "--archive-dir",
                    str(archive_dir),
                    "--output-name",
                    out_name,
                    "--no-notify",
                    "--skip-boss",
                    "--skip-social",
                ]
            )
            summary = cli.run_research_command(args, pipeline=pipeline, db_path=db_path)

            # 原 task JSON 绝不被修改
            self.assertEqual(task_json_path.read_bytes(), original_task_bytes)
            # Prompt 完整保留 BOSS 已有关键字段与求职者画像
            self.assertEqual(len(captured_prompts), 1)
            prompt = captured_prompts[0]
            self.assertIn("虚构原型小组", prompt)
            self.assertIn("空间计算", prompt)
            self.assertIn("示例园区 A 座", prompt)
            self.assertIn("11-22K", prompt)
            self.assertIn("仓储标签识读原型验收演练", prompt)
            self.assertIn("根据岗位证据说明要求", prompt)
            # QCC <= 3 次且 HTTP 402 软降级，不泄露凭据
            self.assertLessEqual(summary["qcc_calls"], 3)
            self.assertEqual(summary["sources_status"]["qcc"]["status"], "degraded")
            self.assertNotIn("fake-token-never-print", json.dumps(summary, ensure_ascii=False))
            # 公开信息稀缺自动触发行业补查
            self.assertTrue(summary["industry_elevated"])
            self.assertTrue(industry_calls)
            # 4 社媒直达链接齐全、无禁用套话、工商段紧凑
            self.assertEqual(
                set(summary["social_links"].keys()),
                {"bilibili", "zhihu", "xiaohongshu", "douyin"},
            )
            report_path = Path(summary["output_path"])
            self.assertEqual(report_path.name, out_name)
            report_text = report_path.read_text(encoding="utf-8")
            self.assertEqual(hashlib.sha256(report_text.encode("utf-8")).hexdigest(), summary["digest"])
            validate_report(report_text, "company", methodology)
            self.assertLessEqual(measure_section_ratio(report_text, methodology.registry_heading()), 0.25)
            # --no-notify 完全不写 jobs.sqlite / outbox
            self.assertFalse(summary["notified"])
            self.assertFalse(db_path.exists())

            # 同名 --output-name 二次执行必须抛 FileExistsError 且不覆写
            with self.assertRaises(FileExistsError):
                cli.run_research_command(args, pipeline=pipeline, db_path=db_path)
            self.assertEqual(report_path.read_text(encoding="utf-8"), report_text)

            # 通过 cli.main 验证非 0 退出码与错误 JSON
            err_buf = io.StringIO()
            with (
                mock.patch.object(cli, "ResearchPipeline", return_value=pipeline),
                redirect_stderr(err_buf),
            ):
                rc = cli.main(
                    [
                        "research",
                        "--task-json",
                        str(task_json_path),
                        "--short-name",
                        "示例星栅",
                        "--archive-dir",
                        str(archive_dir),
                        "--output-name",
                        out_name,
                        "--no-notify",
                        "--skip-boss",
                        "--skip-social",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("FileExistsError", err_buf.getvalue())

    def test_single_task_json_and_industry_mode_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "公司调查"
            single_task = root / "single.json"
            single_task.write_text(
                json.dumps(
                    {
                        "company_short_name": "示例纸帆",
                        "company_full_name": "杭州示例纸帆智能科技有限公司",
                        "business_info": "AI 工作流平台",
                        "roles": [{"job_title": "AI 架构师", "header_salary": "11-22K"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            subject = cli.load_research_subject(task_json=single_task, mode="company")
            self.assertEqual(subject.company_short_name, "示例纸帆")
            self.assertEqual(subject.business_info, "AI 工作流平台")
            self.assertEqual(subject.roles[0].header_salary, "11-22K")

            # industry 模式端到端 CLI
            fake_web = WebSearchPlugin(
                http_get=lambda url, timeout=10.0, max_bytes=512000: (
                    '<html><body><ul class="res-list">'
                    '<li class="res-list"><h3><a href="https://example.org/embodied">具身智能行业研报</a></h3>'
                    '<p class="res-desc">市场格局与商业模式分析。</p></li>'
                    "</ul></body></html>"
                ).encode("utf-8"),
                resolver=lambda host: ["93.184.216.34"],
            )
            pipeline = ResearchPipeline(
                methodology=load_methodology(),
                web_search_plugin=fake_web,
                skip_boss=True,
                skip_social=True,
                llm_runner=lambda prompt: SAMPLE_INDUSTRY_REPORT,
                archive_dir=archive_dir,
            )
            out_buf = io.StringIO()
            with (
                mock.patch.object(cli, "ResearchPipeline", return_value=pipeline),
                redirect_stdout(out_buf),
            ):
                rc = cli.main(
                    [
                        "research",
                        "--mode",
                        "industry",
                        "--topic",
                        "工业具身智能与空间计算",
                        "--archive-dir",
                        str(archive_dir),
                        "--output-name",
                        "2000-01-02_行业研究_工业具身智能.md",
                        "--no-notify",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out_buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "industry")
            self.assertTrue(payload["industry_elevated"])
            self.assertFalse(payload["notified"])
            self.assertTrue(Path(payload["output_path"]).is_file())

            # industry 模式缺少 --topic 返回非 0
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli.main(["research", "--mode", "industry", "--no-notify"])
            self.assertEqual(rc, 1)

    def test_backfill_and_run_cli_dispatch(self) -> None:
        out_buf = io.StringIO()
        with (
            mock.patch.object(cli, "backfill_shots", return_value=3) as mocked_backfill,
            redirect_stdout(out_buf),
        ):
            rc = cli.main(["backfill"])
        self.assertEqual(rc, 0)
        mocked_backfill.assert_called_once()
        self.assertEqual(json.loads(out_buf.getvalue()), {"ok": True, "added": 3})

        with mock.patch.object(cli, "run_once", return_value=0) as mocked_run:
            rc = cli.main(["run", "tick"])
        self.assertEqual(rc, 0)
        mocked_run.assert_called_once_with("tick")

        out_buf = io.StringIO()
        with (
            mock.patch.object(cli, "run_deploy", return_value={"ok": True, "action": "deploy", "dry_run": True}) as m_dep,
            redirect_stdout(out_buf),
        ):
            rc = cli.main(["deploy", "--dry-run"])
        self.assertEqual(rc, 0)
        m_dep.assert_called_once_with(dry_run=True)
        self.assertTrue(json.loads(out_buf.getvalue())["dry_run"])

        out_buf = io.StringIO()
        with (
            mock.patch.object(cli, "run_rollback", return_value={"ok": True, "action": "rollback"}) as m_rb,
            redirect_stdout(out_buf),
        ):
            rc = cli.main(["deploy", "--rollback", "--backup", "20000102-120000"])
        self.assertEqual(rc, 0)
        m_rb.assert_called_once_with(backup_name="20000102-120000", dry_run=False)
        self.assertEqual(json.loads(out_buf.getvalue())["action"], "rollback")


class TestDeployAndRollback(unittest.TestCase):
    def _setup_fake_repo(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / "src" / "industry_research").mkdir(parents=True)
        (repo / "src" / "industry_research" / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
        (repo / "methodology").mkdir(parents=True)
        (repo / "methodology" / "report_schema.json").write_text("{}\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text("[project]\nname='industry-research'\n", encoding="utf-8")
        (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (repo / "README.md").write_text("# test\n", encoding="utf-8")
        return repo

    def _setup_fake_home(self, root: Path) -> dict[str, Path]:
        home = root / "home"
        share_dir = home / ".local/share/industry-research"
        state_dir = home / ".local/state/industry-research"
        launch_dir = home / "Library/LaunchAgents"
        quick_shot_dir = home / ".config/quick-shot"
        archive_dir = home / ".local/state/industry-research/reports"

        share_dir.mkdir(parents=True)
        (share_dir / "worker.py").write_text("print('legacy worker')\n", encoding="utf-8")
        (share_dir / "precheck").write_text("#!/bin/sh\necho legacy\nexit 1\n", encoding="utf-8")
        os.chmod(share_dir / "precheck", 0o755)

        launch_dir.mkdir(parents=True)
        plist_path = launch_dir / "local.industry-research.plist"
        plist_bytes = plistlib.dumps(
            {
                "Label": "local.industry-research",
                "ProgramArguments": ["/usr/bin/python3", str(share_dir / "worker.py"), "serve"],
                "RunAtLoad": True,
                "KeepAlive": True,
                "StandardOutPath": str(state_dir / "service.log"),
                "StandardErrorPath": str(state_dir / "service.log"),
            },
            sort_keys=True,
        )
        plist_path.write_bytes(plist_bytes)

        state_dir.mkdir(parents=True)
        db_path = state_dir / "jobs.sqlite"
        with open_database(db_path) as db:
            db.execute("INSERT INTO events VALUES ('abc', '/tmp/a.png')")
            db.commit()
        (state_dir / "orca-browser.json").write_text('{"workspace":"ws1"}\n', encoding="utf-8")
        (state_dir / "authorized-notification-channel").write_text("", encoding="utf-8")
        (state_dir / "quick-shot-routes.before.json").write_text('{"routes":{}}\n', encoding="utf-8")

        quick_shot_dir.mkdir(parents=True)
        webhooks = quick_shot_dir / "webhooks.json"
        webhooks.write_text(
            json.dumps({"routes": {"其他分类": {"url": "http://127.0.0.1:9999/other", "enabled": True}}}, ensure_ascii=False),
            encoding="utf-8",
        )

        archive_dir.mkdir(parents=True)
        report = archive_dir / "2000-01-01_历史报告.md"
        report.write_text("# 不可覆盖的历史报告\n", encoding="utf-8")

        return {
            "home": home,
            "share_dir": share_dir,
            "state_dir": state_dir,
            "backups_dir": state_dir / "backups",
            "plist_path": plist_path,
            "db_path": db_path,
            "webhooks": webhooks,
            "report": report,
        }

    def test_deploy_dry_run_zero_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._setup_fake_repo(root)
            paths = self._setup_fake_home(root)
            before_share = _snapshot_tree(paths["share_dir"])
            before_plist = paths["plist_path"].read_bytes()
            called_cmds: list[list[str]] = []

            plan = deploy.deploy(
                home=paths["home"],
                repo_root=repo,
                launchctl_runner=lambda cmd: (called_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")),
                health_checker=lambda url: False,
                uv_runner=lambda target: self.fail("dry-run 不应调用 uv"),
                dry_run=True,
            )
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["dry_run"])
            self.assertEqual(called_cmds, [])
            self.assertFalse(paths["backups_dir"].exists())
            self.assertEqual(_snapshot_tree(paths["share_dir"]), before_share)
            self.assertEqual(paths["plist_path"].read_bytes(), before_plist)

    def test_deploy_7_times_retains_5_backups_rotates_log_and_rollback_restores_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._setup_fake_repo(root)
            paths = self._setup_fake_home(root)

            original_share = _snapshot_tree(paths["share_dir"])
            original_plist = paths["plist_path"].read_bytes()
            original_db = paths["db_path"].read_bytes()
            original_orca = (paths["state_dir"] / "orca-browser.json").read_bytes()
            original_auth = (paths["state_dir"] / "authorized-notification-channel").read_bytes()
            original_routes_before = (paths["state_dir"] / "quick-shot-routes.before.json").read_bytes()
            original_report = paths["report"].read_bytes()

            # 写入 >10MB service.log 验证单份轮转
            service_log = paths["state_dir"] / "service.log"
            service_log.write_bytes(b"x" * (deploy.MAX_SERVICE_LOG_BYTES + 1024))

            launchctl_calls: list[list[str]] = []

            def fake_launchctl(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                launchctl_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            def fake_uv(target: Path) -> None:
                bin_dir = target / ".venv" / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                exe = bin_dir / "industry-research"
                exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
                os.chmod(exe, 0o755)

            base_time = dt.datetime(2000, 1, 2, 12, 0, 0)
            results: list[dict[str, object]] = []
            for idx in range(7):
                res = deploy.deploy(
                    home=paths["home"],
                    repo_root=repo,
                    launchctl_runner=fake_launchctl,
                    health_checker=lambda url: True,
                    uv_runner=fake_uv,
                    now_dt=base_time + dt.timedelta(seconds=idx),
                    poll_interval=0.01,
                )
                results.append(res)

            # 连续部署 7 次后严格仅保留最新 5 份备份
            kept = deploy.list_backups(paths["backups_dir"])
            self.assertEqual(len(kept), 5)
            self.assertEqual(
                kept,
                [
                    "20000102-120002",
                    "20000102-120003",
                    "20000102-120004",
                    "20000102-120005",
                    "20000102-120006",
                ],
            )

            # 校验 plist 合法且由 plistlib 生成
            parsed_plist = plistlib.loads(paths["plist_path"].read_bytes())
            self.assertEqual(parsed_plist["Label"], "local.industry-research")
            self.assertTrue(parsed_plist["RunAtLoad"])
            self.assertTrue(parsed_plist["KeepAlive"])
            self.assertEqual(
                parsed_plist["ProgramArguments"],
                [str(paths["share_dir"].resolve() / ".venv/bin/industry-research"), "serve"],
            )
            self.assertEqual(parsed_plist["StandardOutPath"], str(service_log.resolve()))
            self.assertEqual(parsed_plist["StandardErrorPath"], str(service_log.resolve()))

            # 校验旧 precheck 兼容脚本静默且退出 1、无 >> 日志追加
            precheck_path = paths["share_dir"] / "precheck"
            self.assertTrue(os.access(precheck_path, os.X_OK))
            precheck_text = precheck_path.read_text(encoding="utf-8")
            self.assertIn("exit 1", precheck_text)
            self.assertNotIn(">>", precheck_text)

            # 校验 service.log 超 10MB 已轮转为单份 service.log.1
            self.assertFalse(service_log.exists())
            rotated = paths["state_dir"] / "service.log.1"
            self.assertTrue(rotated.is_file())
            self.assertEqual(rotated.stat().st_size, deploy.MAX_SERVICE_LOG_BYTES + 1024)

            # 校验 quick-shot webhooks.json 保留其他分类并补齐 BOSS直聘
            webhooks_data = json.loads(paths["webhooks"].read_text(encoding="utf-8"))
            self.assertIn("其他分类", webhooks_data["routes"])
            self.assertEqual(webhooks_data["routes"]["BOSS直聘"]["url"], "http://127.0.0.1:53889/shot")
            self.assertTrue(webhooks_data["routes"]["BOSS直聘"]["enabled"])

            # 校验回滚：使用保存着初始旧版的备份先单独验证逐字节还原
            first_home_root = Path(tempfile.mkdtemp())
            try:
                repo2 = self._setup_fake_repo(first_home_root)
                p2 = self._setup_fake_home(first_home_root)
                snap_share = _snapshot_tree(p2["share_dir"])
                snap_plist = p2["plist_path"].read_bytes()
                snap_db = p2["db_path"].read_bytes()
                snap_report = p2["report"].read_bytes()

                deploy.deploy(
                    home=p2["home"],
                    repo_root=repo2,
                    launchctl_runner=fake_launchctl,
                    health_checker=lambda url: True,
                    uv_runner=fake_uv,
                    now_dt=base_time,
                    poll_interval=0.01,
                )
                self.assertNotEqual(_snapshot_tree(p2["share_dir"]), snap_share)
                # 模拟部署后新增了一行数据库记录，回滚严禁覆盖
                with open_database(p2["db_path"]) as db:
                    db.execute("INSERT INTO events VALUES ('new', '/tmp/new.png')")
                    db.commit()
                updated_db_bytes = p2["db_path"].read_bytes()
                self.assertNotEqual(updated_db_bytes, snap_db)

                rb = deploy.rollback(
                    home=p2["home"],
                    launchctl_runner=fake_launchctl,
                    health_checker=lambda url: True,
                    poll_interval=0.01,
                )
                self.assertTrue(rb["ok"])
                self.assertEqual(_snapshot_tree(p2["share_dir"]), snap_share)
                self.assertEqual(p2["plist_path"].read_bytes(), snap_plist)
                self.assertEqual(p2["db_path"].read_bytes(), updated_db_bytes)
                self.assertEqual(p2["report"].read_bytes(), snap_report)
            finally:
                import shutil

                shutil.rmtree(first_home_root, ignore_errors=True)

            # 保护文件在 7 次部署过程中原样未动
            self.assertEqual(paths["db_path"].read_bytes(), original_db)
            self.assertEqual((paths["state_dir"] / "orca-browser.json").read_bytes(), original_orca)
            self.assertEqual((paths["state_dir"] / "authorized-notification-channel").read_bytes(), original_auth)
            self.assertEqual((paths["state_dir"] / "quick-shot-routes.before.json").read_bytes(), original_routes_before)
            self.assertEqual(paths["report"].read_bytes(), original_report)
            self.assertTrue(original_share)
            self.assertTrue(original_plist)

            # 非法备份名防路径穿越
            with self.assertRaises(ValueError):
                deploy.rollback(home=paths["home"], backup_name="../escape", launchctl_runner=fake_launchctl)

    def test_deploy_health_check_timeout_reports_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self._setup_fake_repo(root)
            paths = self._setup_fake_home(root)
            with self.assertRaises(RuntimeError) as ctx:
                deploy.deploy(
                    home=paths["home"],
                    repo_root=repo,
                    launchctl_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
                    health_checker=lambda url: False,
                    uv_runner=lambda target: None,
                    health_timeout=0.05,
                    poll_interval=0.01,
                )
            self.assertIn("--rollback", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
