"""常驻监听守护进程：绑定 127.0.0.1:53889，支持 /tick、/shot、/healthz 与单进程串行 drain。"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from typing import Any, Callable

from .. import __version__
from ..core.contracts import ResearchSubject
from ..core.pipeline import ResearchPipeline
from ..plugins.boss import (
    ACTIVE_HOUR_END,
    ACTIVE_HOUR_START,
    FavoritesManager,
    match_archived,
    scan_archived_companies,
)
from .notify import enqueue_notice, notify_pending
from .screenshot import DEFAULT_SHOTS_DIR, IMAGE_TYPES, MAX_SHOT_BYTES, process_screenshot
from .storage import (
    DEFAULT_DB_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_STATE_ROOT,
    company_key,
    get_report,
    list_pending_shots,
    mark_finished,
    open_database,
    record_event,
    record_report,
    record_shot_retry,
    worker_lock,
)

LOG = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 53889
MAX_REQUEST_BYTES = 8192
SHA256_RE = re.compile(r"[a-f0-9]{64}")
RUN_PRIORITY = ("resume", "tick", "shot")
VALID_KINDS = ("tick", "shot", "resume", "notice")

WorkerRunner = Callable[[str], int]


def backfill_shots(
    *,
    shots_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> int:
    """扫描截图目录中的有效图片并按 SHA-256 幂等补录进 events 表。"""
    target_dir = Path(shots_dir).expanduser() if shots_dir is not None else DEFAULT_SHOTS_DIR
    if not target_dir.is_dir():
        return 0
    added = 0
    with open_database(db_path) as db:
        for path in sorted(target_dir.iterdir()):
            if (
                path.suffix.lower() in IMAGE_TYPES
                and path.is_file()
                and not path.is_symlink()
                and path.stat().st_size <= MAX_SHOT_BYTES
            ):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                before = db.total_changes
                db.execute("INSERT OR IGNORE INTO events VALUES (?, ?)", (digest, str(path)))
                added += db.total_changes - before
        db.commit()
    return added


def _collect_and_record(
    task: dict[str, Any],
    *,
    db: Any,
    key: str,
    pipeline: ResearchPipeline,
    archive_dir: Path,
) -> Path:
    """执行报告采集归档并写入 reports 表（复用已校验通过的历史落盘结果）。"""
    prior = get_report(db, key)
    if prior is not None:
        path, digest = Path(prior[0]), prior[1]
        if path.parent.resolve() != archive_dir.resolve():
            raise RuntimeError("Archive journal path changed")
        if (
            path.is_file()
            and not path.is_symlink()
            and hashlib.sha256(path.read_bytes()).hexdigest() == digest
        ):
            return path

    identity = str(task.get("company_full_name") or "").strip()
    if not identity:
        raise ValueError("工商主体未确认")

    subject = ResearchSubject.from_task_dict(task, mode="company")
    result = pipeline.run(subject, archive_dir=archive_dir, write_archive=True)
    out_path = Path(str(result["output_path"]))
    record_report(db, key, out_path, str(result["digest"]))
    return out_path


def _process_favorites(
    manager: FavoritesManager,
    db: Any,
    *,
    pipeline: ResearchPipeline,
    no_notify: bool = False,
) -> None:
    with manager.poll_lock() as acquired:
        if not acquired.acquired:
            return
        state = manager.load_state()
        current = manager.load_current_task()
        now = dt.datetime.now()
        if state.get("risk_paused"):
            if not ACTIVE_HOUR_START <= now.hour <= ACTIVE_HOUR_END:
                return
            page = manager.read_favorites_page(reload_tab=False)
            if page.get("risk_blocked") or not page.get("cards"):
                return
            state.update(risk_paused=False, risk_notified=False, risk_reason="")
            manager.save_state(state)

        if (
            ACTIVE_HOUR_START <= now.hour <= ACTIVE_HOUR_END
            and now.timestamp() - float(state.get("boss_local_last_scan", 0)) >= 225
        ):
            state["boss_local_last_scan"] = now.timestamp()
            manager.save_state(state)
            try:
                manager.sync_reload(state, reload_tab=True)
            except (OSError, RuntimeError, ValueError) as exc:
                LOG.warning("BOSS favorites scan unavailable: %s", type(exc).__name__)
                if manager.orca_config.is_file():
                    return

        if state.get("risk_paused"):
            return
        if current.get("status") != "in_progress" or current.get("kind") not in (
            "investigate_batch",
            "investigate",
        ):
            current = manager.prepare_batch_tasks(state, max_batch=5) or {}
        if state.get("risk_paused"):
            return

        tasks = (
            current.get("tasks", [])
            if current.get("kind") == "investigate_batch"
            else ([current] if current.get("kind") == "investigate" else [])
        )
        for task in tasks[:5]:
            if task.get("status") == "completed":
                continue
            identity = str(task.get("company_full_name") or "")
            key = company_key(identity) if identity else "favorite:" + str(task.get("company_key") or "")
            try:
                report_path = _collect_and_record(
                    task,
                    db=db,
                    key=key,
                    pipeline=pipeline,
                    archive_dir=manager.archive_dir,
                )
                enqueue_notice(db, key, report_path, no_notify=no_notify)
                if current.get("kind") == "investigate_batch":
                    manager.mark_batch_item_completed(state, current, task, str(report_path))
                else:
                    manager.mark_current_completed(state, current, str(report_path))
                LOG.info("favorite report verified")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                LOG.warning("favorite pending: %s", type(exc).__name__)


def _process_screenshots(
    manager: FavoritesManager,
    db: Any,
    *,
    pipeline: ResearchPipeline,
    shots_dir: Path | str | None = None,
    no_notify: bool = False,
) -> None:
    for digest, filename in list_pending_shots(db, limit=5):
        try:
            task = process_screenshot(Path(filename), digest, shots_dir=shots_dir)
            if task:
                key = company_key(task["company_full_name"])
                tokens, _ = scan_archived_companies(manager.archive_dir)
                if not match_archived([task["company_full_name"]], tokens):
                    report = _collect_and_record(
                        task,
                        db=db,
                        key=key,
                        pipeline=pipeline,
                        archive_dir=manager.archive_dir,
                    )
                    enqueue_notice(db, key, report, no_notify=no_notify)
                    LOG.info("screenshot report verified")
                else:
                    LOG.info("screenshot skipped: company already archived")
            else:
                LOG.info("screenshot skipped: not an active job detail")
            mark_finished(db, digest)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            record_shot_retry(db, digest, dt.datetime.now().timestamp())
            LOG.warning("screenshot pending: %s", type(exc).__name__)


def run_once(
    kind: str,
    *,
    db_path: Path | str | None = None,
    lock_path: Path | str | None = None,
    state_root: Path | str | None = None,
    shots_dir: Path | str | None = None,
    manager: FavoritesManager | None = None,
    pipeline: ResearchPipeline | None = None,
    no_notify: bool = False,
) -> int:
    """串行执行单次 tick / shot / resume / notice 任务。"""
    if kind not in VALID_KINDS:
        raise ValueError(f"非法任务类型: {kind!r}")
    target_db = Path(db_path).expanduser() if db_path is not None else DEFAULT_DB_PATH
    target_lock = Path(lock_path).expanduser() if lock_path is not None else DEFAULT_LOCK_PATH
    target_root = Path(state_root).expanduser() if state_root is not None else DEFAULT_STATE_ROOT

    with open_database(target_db):
        pass

    with worker_lock(target_lock) as acquired:
        if not acquired:
            return 0
        try:
            with open_database(target_db) as db:
                if kind == "notice":
                    notify_pending(db, no_notify=no_notify, state_root=target_root)
                    return 0
                mgr = manager or FavoritesManager()
                pipe = pipeline or ResearchPipeline(archive_dir=mgr.archive_dir)
                if kind in ("tick", "resume"):
                    _process_favorites(mgr, db, pipeline=pipe, no_notify=no_notify)
                _process_screenshots(mgr, db, pipeline=pipe, shots_dir=shots_dir, no_notify=no_notify)
                notify_pending(db, no_notify=no_notify, state_root=target_root)
            return 0
        except Exception as exc:  # noqa: BLE001 — 守护任务统一记录类型并退出 1
            LOG.error("worker failed: %s", type(exc).__name__)
            return 1


def _default_worker_runner(kind: str) -> int:
    with subprocess.Popen(
        [sys.executable, "-m", "industry_research.service.daemon", "run", kind],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            return child.wait(timeout=1100)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            LOG.error("worker timeout event=%s", kind)
            return 124


class ResearchDaemonServer(http.server.ThreadingHTTPServer):
    """本地单线程串行 drain HTTP 服务（127.0.0.1:53889）。"""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int] = (DEFAULT_HOST, DEFAULT_PORT),
        *,
        db_path: Path | str | None = None,
        shots_dir: Path | str | None = None,
        worker_runner: WorkerRunner | None = None,
        version: str = __version__,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path is not None else DEFAULT_DB_PATH
        self.shots_dir = Path(shots_dir).expanduser() if shots_dir is not None else DEFAULT_SHOTS_DIR
        self.worker_runner = worker_runner or _default_worker_runner
        self.version = version
        self.start_lock = threading.Lock()
        self.process: threading.Thread | None = None
        self.pending: set[str] = set()
        self.busy = False
        super().__init__(server_address, DaemonRequestHandler)

    def enqueue(self, kind: str) -> None:
        with self.start_lock:
            self.pending.add(kind)
            if self.process is not None and self.process.is_alive():
                return
            self.process = threading.Thread(target=self._drain, daemon=True)
            self.process.start()

    def is_busy(self) -> bool:
        with self.start_lock:
            return bool(self.busy or self.pending)

    def _drain(self) -> None:
        while True:
            with self.start_lock:
                if not self.pending:
                    self.busy = False
                    self.process = None
                    return
                kind = next(name for name in RUN_PRIORITY if name in self.pending)
                self.pending.remove(kind)
                self.busy = True
            LOG.info("worker started event=%s", kind)
            try:
                rc = self.worker_runner(kind)
                LOG.info("worker event=%s exit=%s", kind, rc)
            except Exception as exc:  # noqa: BLE001 — 不中断 drain 循环
                LOG.error("worker error event=%s err=%s", kind, type(exc).__name__)


class DaemonRequestHandler(http.server.BaseHTTPRequestHandler):
    """处理 GET /healthz、POST /tick 与 POST /shot。"""

    server: ResearchDaemonServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            self._send_json(
                200,
                {"ok": True, "version": self.server.version, "busy": self.server.is_busy()},
            )
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        self.connection.settimeout(5)
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if not 0 <= length <= MAX_REQUEST_BYTES:
                raise ValueError("Invalid request size")
            data = self.rfile.read(length)
            if self.path == "/tick":
                if data:
                    raise ValueError("Tick body must be empty")
                LOG.info("precheck tick accepted")
                self.server.enqueue("tick")
            elif self.path == "/shot":
                event = json.loads(data)
                if not isinstance(event, dict):
                    raise ValueError("Invalid event JSON")
                digest = str(event["sha256"])
                path = Path(str(event["path"]))
                if (
                    event["event"] != "quick_shot.uploaded"
                    or event["category"] != "BOSS直聘"
                    or not SHA256_RE.fullmatch(digest)
                    or path.parent.resolve() != self.server.shots_dir.resolve()
                ):
                    raise ValueError("Invalid Quick Shot event")
                with open_database(self.server.db_path) as db:
                    record_event(db, digest, path)
                LOG.info("Quick Shot event accepted")
                self.server.enqueue("shot")
            else:
                raise ValueError("Invalid event endpoint")
        except (ValueError, TypeError, OSError, KeyError, json.JSONDecodeError):
            self.send_error(400)
            return
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()


def serve(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: Path | str | None = None,
    shots_dir: Path | str | None = None,
    start_shot_drain: bool = True,
) -> None:
    """启动常驻 HTTP 守护进程（日志统一输出至 stdout/stderr 由 LaunchAgent 接管）。"""
    os.umask(0o077)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    with ResearchDaemonServer((host, port), db_path=db_path, shots_dir=shots_dir) as server:
        if start_shot_drain:
            server.enqueue("shot")
        server.serve_forever()


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="industry-research daemon")
    parser.add_argument("action", choices=("serve", "backfill", "run"))
    parser.add_argument("kind", nargs="?", choices=VALID_KINDS)
    args = parser.parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    if args.action == "backfill":
        backfill_shots()
        return 0
    if args.action == "serve":
        serve()
        return 0
    if not args.kind:
        parser.error("run requires a kind argument")
    signal.alarm(1080)
    return run_once(args.kind)


if __name__ == "__main__":
    sys.exit(_main())
