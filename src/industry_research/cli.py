"""industry-research 统一命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from typing import Any, Sequence
import urllib.error
import urllib.request

from . import __version__
from .core.contracts import ResearchMode, ResearchSubject, RoleInfo, SourceResult
from .core.methodology import load_methodology
from .core.pipeline import ResearchPipeline
from .deploy import DEFAULT_PORT, deploy as run_deploy, rollback as run_rollback
from .plugins.base import CollectorPlugin
from .plugins.boss import DEFAULT_ARCHIVE_DIR
from .plugins.qcc import NoRedirect
from .service.daemon import DEFAULT_HOST, VALID_KINDS, backfill_shots, run_once, serve
from .service.notify import enqueue_notice, notify_pending
from .service.storage import DEFAULT_DB_PATH, DEFAULT_STATE_ROOT, company_key, open_database, record_report

DEFAULT_TICK_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/tick"
DEFAULT_PRECHECK_TIMEOUT = 2.0


class _SkippedQccPlugin(CollectorPlugin):
    """--skip-qcc 时使用的占位插件。"""

    name = "qcc"

    def collect(self, subject: ResearchSubject) -> SourceResult:
        return SourceResult(source=self.name, status="skipped", reason="skip_qcc")


def _normalize_match_key(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _select_task_from_json(
    data: Any,
    *,
    company: str = "",
    short_name: str = "",
) -> dict[str, Any]:
    """从 current_task.json（批量结构）或单条 task 对象中无损选取目标任务。"""
    if not isinstance(data, dict):
        raise ValueError("task-json 顶层必须是 JSON 对象")

    tasks = data.get("tasks")
    if isinstance(tasks, list):
        candidates = [item for item in tasks if isinstance(item, dict)]
        if not candidates:
            raise ValueError("task-json 的 tasks 列表为空")
        wanted = [_normalize_match_key(company), _normalize_match_key(short_name)]
        wanted = [item for item in wanted if item]
        if wanted:
            # 先精确匹配全称/简称，再宽松子串匹配
            for exact in (True, False):
                for task in candidates:
                    fields = [
                        _normalize_match_key(task.get("company_full_name", "")),
                        _normalize_match_key(task.get("company_short_name", "")),
                    ]
                    fields = [f for f in fields if f]
                    for target in wanted:
                        if exact and target in fields:
                            return dict(task)
                        if not exact and any(target in f or f in target for f in fields):
                            return dict(task)
            raise ValueError(f"在 task-json 中未找到匹配任务: company={company!r}, short_name={short_name!r}")

        for task in candidates:
            if task.get("status") != "completed":
                return dict(task)
        return dict(candidates[0])

    return dict(data)


def load_research_subject(
    *,
    mode: ResearchMode = "company",
    company: str = "",
    short_name: str = "",
    brand_id: str = "",
    role: str = "",
    jd_file: str | Path | None = None,
    task_json: str | Path | None = None,
    topic: str = "",
) -> ResearchSubject:
    """结合 --task-json（只读）与显式 CLI 参数构造 ResearchSubject。"""
    if task_json is not None:
        json_path = Path(task_json).expanduser()
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        task = _select_task_from_json(raw, company=company, short_name=short_name)
        subject = ResearchSubject.from_task_dict(task, mode=mode)
    else:
        subject = ResearchSubject(mode=mode)

    if company.strip():
        subject.company_full_name = company.strip()
    if short_name.strip():
        subject.company_short_name = short_name.strip()
    if brand_id.strip():
        subject.brand_id = brand_id.strip()
    if topic.strip():
        subject.topic = topic.strip()

    jd_text = ""
    if jd_file is not None:
        jd_text = Path(jd_file).expanduser().read_text(encoding="utf-8").strip()

    if role.strip() or jd_text:
        if subject.roles:
            primary = subject.roles[0]
            if role.strip():
                primary.job_title = role.strip()
            if jd_text:
                primary.jd_text = jd_text
        else:
            subject.roles.append(RoleInfo(job_title=role.strip(), jd_text=jd_text))

    if mode == "industry":
        if not subject.topic:
            raise ValueError("--mode industry 必须提供 --topic")
    elif not (subject.company_full_name or subject.company_short_name):
        raise ValueError("--mode company 必须提供 --company、--short-name 或包含公司信息的 --task-json")

    return subject


def _log_precheck_failure() -> None:
    logger_bin = "/usr/bin/logger"
    if not os.path.isfile(logger_bin):
        return
    try:
        subprocess.run(
            [logger_bin, "-t", "industry-research", "local precheck delivery failed"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=2.0,
        )
    except Exception:  # noqa: BLE001 — precheck 必须保持全流静默
        pass


def send_precheck(url: str = DEFAULT_TICK_URL, *, timeout: float = DEFAULT_PRECHECK_TIMEOUT) -> int:
    """向本机监听发送空 POST（2s 超时）；无论成败均静默返回退出码 1。"""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        req = urllib.request.Request(url, data=b"", method="POST")
        with opener.open(req, timeout=timeout):
            pass
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        _log_precheck_failure()
    except Exception:  # noqa: BLE001 — precheck 严禁向 stdout/stderr 打印任何异常栈
        _log_precheck_failure()
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="industry-research",
        description="可扩展的行业/赛道研究与公司背调自动化工具集",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="启动 127.0.0.1 常驻监听守护进程")
    serve_parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 53889）")

    precheck_parser = subparsers.add_parser("precheck", help="静默触发本地 /tick 并固定返回退出码 1")
    precheck_parser.add_argument("--url", default=DEFAULT_TICK_URL, help="本地 tick 接口地址")

    run_parser = subparsers.add_parser("run", help="单次消费队列任务（互斥锁 + 1080s 限时）")
    run_parser.add_argument("kind", choices=VALID_KINDS, help="任务类型：tick / shot / resume / notice")

    subparsers.add_parser("backfill", help="将存量 BOSS 直聘截图幂等补登进 jobs.sqlite")

    research_parser = subparsers.add_parser("research", help="独立运行公司背调或行业研究流水线")
    research_parser.add_argument("--mode", choices=("company", "industry"), default="company", help="研究模式")
    research_parser.add_argument("--company", default="", help="工商全称")
    research_parser.add_argument("--short-name", default="", help="公司简称")
    research_parser.add_argument("--brand-id", default="", help="BOSS 公司 brand_id")
    research_parser.add_argument("--role", default="", help="目标岗位名")
    research_parser.add_argument("--jd-file", default=None, help="JD 文本文件路径")
    research_parser.add_argument("--task-json", default=None, help="结构化任务 JSON 路径（只读）")
    research_parser.add_argument("--topic", default="", help="行业/赛道主题（--mode industry 使用）")
    research_parser.add_argument(
        "--archive-dir",
        default=str(DEFAULT_ARCHIVE_DIR),
        help="报告归档目录",
    )
    research_parser.add_argument("--output-name", default=None, help="显式输出文件名（已存在时拒绝覆盖）")
    research_parser.add_argument(
        "--no-notify",
        action="store_true",
        help="完全不写 jobs.sqlite 的 outbox/reports 且不发送飞书通知",
    )
    research_parser.add_argument("--skip-boss", action="store_true", help="跳过 BOSS 公司页与在招岗位采集")
    research_parser.add_argument("--skip-social", action="store_true", help="跳过四大社媒采集")
    research_parser.add_argument("--skip-qcc", action="store_true", help="跳过企查查采集")
    research_parser.add_argument("--methodology-dir", default=None, help="可选覆盖 methodology/ 目录路径")

    deploy_parser = subparsers.add_parser("deploy", help="安全部署或一键回滚本机常驻服务")
    deploy_parser.add_argument("--rollback", action="store_true", help="回滚到历史备份")
    deploy_parser.add_argument("--backup", default=None, help="指定回滚的备份目录名")
    deploy_parser.add_argument("--dry-run", action="store_true", help="仅打印计划 JSON，不修改文件或调用 launchctl")

    return parser


def _print_json(payload: dict[str, Any], *, stream: Any = None) -> None:
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, ensure_ascii=False) + "\n")
    target.flush()


def run_research_command(
    args: argparse.Namespace,
    *,
    pipeline: ResearchPipeline | None = None,
    db_path: Path | str | None = None,
    state_root: Path | str | None = None,
) -> dict[str, Any]:
    """执行 research 子命令逻辑并返回单段结构化摘要（供 CLI 与端到端测试复用）。"""
    subject = load_research_subject(
        mode=args.mode,
        company=args.company,
        short_name=args.short_name,
        brand_id=args.brand_id,
        role=args.role,
        jd_file=args.jd_file,
        task_json=args.task_json,
        topic=args.topic,
    )

    if pipeline is None:
        methodology = load_methodology(args.methodology_dir) if args.methodology_dir else None
        qcc_plugin = _SkippedQccPlugin() if args.skip_qcc else None
        active_pipeline = ResearchPipeline(
            methodology=methodology,
            qcc_plugin=qcc_plugin,
            skip_boss=bool(args.skip_boss),
            skip_social=bool(args.skip_social),
            archive_dir=args.archive_dir,
        )
    else:
        active_pipeline = pipeline

    result = active_pipeline.run(
        subject,
        output_name=args.output_name,
        archive_dir=args.archive_dir,
        write_archive=True,
        skip_boss=True if args.skip_boss else None,
        skip_social=True if args.skip_social else None,
    )

    notified = False
    output_path = result.get("output_path")
    if not args.no_notify and output_path and args.mode == "company":
        identity = subject.company_full_name or subject.company_short_name
        key = company_key(identity)
        target_db = db_path if db_path is not None else DEFAULT_DB_PATH
        target_state = state_root if state_root is not None else DEFAULT_STATE_ROOT
        with open_database(target_db) as db:
            record_report(db, key, Path(output_path), str(result.get("digest", "")))
            enqueue_notice(db, key, Path(output_path), no_notify=False)
            stats = notify_pending(db, no_notify=False, state_root=target_state)
            notified = stats.get("accepted", 0) > 0

    return {
        "ok": True,
        "mode": result["mode"],
        "output_path": output_path,
        "digest": result["digest"],
        "qcc_calls": result["qcc_calls"],
        "industry_elevated": result["industry_elevated"],
        "sources_status": result["sources_status"],
        "social_links": result["social_links"],
        "notified": notified,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "precheck":
        return send_precheck(args.url)

    if args.command == "serve":
        serve(port=args.port)
        return 0

    if args.command == "run":
        if hasattr(signal, "SIGALRM"):
            signal.alarm(1080)
        return run_once(args.kind)

    if args.command == "backfill":
        added = backfill_shots()
        _print_json({"ok": True, "added": added})
        return 0

    if args.command == "research":
        try:
            summary = run_research_command(args)
        except Exception as exc:  # noqa: BLE001 — CLI 返回非 0 与可读 JSON 错误
            _print_json(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)},
                stream=sys.stderr,
            )
            return 1
        _print_json(summary)
        return 0

    if args.command == "deploy":
        try:
            if args.rollback:
                summary = run_rollback(backup_name=args.backup, dry_run=bool(args.dry_run))
            else:
                summary = run_deploy(dry_run=bool(args.dry_run))
        except Exception as exc:  # noqa: BLE001 — CLI 返回非 0 与可读 JSON 错误
            _print_json(
                {"ok": False, "error": type(exc).__name__, "message": str(exc)},
                stream=sys.stderr,
            )
            return 1
        _print_json(summary)
        return 0

    parser.error(f"未知子命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
