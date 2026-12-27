"""飞书单人群防重复推送（原地读凭据、SHA-256 校验、delivery_attempt 状态机、no_notify 拦截）。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
from pathlib import Path
import re
import shlex
import sqlite3
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from ..plugins.qcc import NoRedirect
from .storage import DEFAULT_STATE_ROOT

LOG = logging.getLogger(__name__)

DEFAULT_SECRETS_PATH = Path.home() / ".config/industry-research/secrets.env"
AUTH_MARKER_NAME = "authorized-notification-channel"
HOOK_PATH_RE = re.compile(r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+")
RETRYABLE_HTTP_CODES = frozenset({400, 401, 403, 404, 429})

WebhookPoster = Callable[[str, str], dict[str, Any]]


def webhook_target(secrets_path: Path | str | None = None) -> str:
    """原地读取本机 secrets.env 中的 FEISHU_NOTIFY_WEBHOOK 并严格校验域名与路径。"""
    config = Path(secrets_path).expanduser() if secrets_path is not None else DEFAULT_SECRETS_PATH
    for raw_line in config.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip().removeprefix("export ")
        if line.startswith("FEISHU_NOTIFY_WEBHOOK="):
            value = shlex.split(line, comments=True)[0].split("=", 1)[1]
            parsed = urllib.parse.urlsplit(value)
            if (
                parsed.scheme == "https"
                and parsed.netloc == "open.feishu.cn"
                and HOOK_PATH_RE.fullmatch(parsed.path)
                and not (parsed.query or parsed.fragment)
            ):
                return value
            break
    raise ValueError("Configured Feishu webhook is unavailable")


def webhook_post(url: str, filename: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """向已授权单人群飞书 Webhook 发送仅含文件名的纯文本提醒（禁重定向、绕代理）。"""
    payload = {"msg_type": "text", "content": {"text": "BOSS 岗位背调已归档\n" + filename}}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, body, {"Content-Type": "application/json; charset=utf-8"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=timeout) as response:
        data = json.loads(response.read(65536))
    return data if isinstance(data, dict) else {}


def enqueue_notice(
    db: sqlite3.Connection,
    key: str,
    path: Path | str,
    *,
    no_notify: bool = False,
) -> bool:
    """写入 outbox 待推队列；no_notify=True 时完全跳过，返回是否实际入队。"""
    if no_notify:
        return False
    db.execute("INSERT OR IGNORE INTO outbox VALUES (?, ?, NULL)", (key, str(path)))
    db.commit()
    return True


def notify_pending(
    db: sqlite3.Connection,
    *,
    no_notify: bool = False,
    state_root: Path | str | None = None,
    secrets_path: Path | str | None = None,
    poster: WebhookPoster | None = None,
) -> dict[str, int]:
    """发送 outbox 待推通知，保留 rejected 可重试 / uncertain 防重复 / code==0 记回执语义。"""
    stats = {"accepted": 0, "rejected": 0, "uncertain": 0, "skipped": 0}
    if no_notify:
        return stats

    root = Path(state_root).expanduser() if state_root is not None else DEFAULT_STATE_ROOT
    if not (root / AUTH_MARKER_NAME).is_file():
        return stats

    try:
        target = webhook_target(secrets_path)
    except (OSError, ValueError):
        LOG.warning("Feishu pending: configured webhook unavailable")
        return stats

    send_fn = poster or webhook_post
    rows = db.execute(
        """SELECT outbox.key, outbox.path, reports.digest FROM outbox
           JOIN reports USING (key) LEFT JOIN delivery_attempt USING (key)
           WHERE outbox.receipt IS NULL
             AND COALESCE(delivery_attempt.status, '') NOT IN ('sending', 'uncertain')
           ORDER BY outbox.rowid"""
    ).fetchall()

    for key, raw_path, digest in rows:
        report = Path(raw_path)
        if (
            not report.is_file()
            or report.is_symlink()
            or hashlib.sha256(report.read_bytes()).hexdigest() != digest
        ):
            LOG.warning("Feishu pending: archive validation failed")
            stats["skipped"] += 1
            continue

        db.execute("INSERT OR REPLACE INTO delivery_attempt VALUES (?, 'sending')", (key,))
        db.commit()
        try:
            result = send_fn(target, report.name)
            code = result.get("code", result.get("StatusCode"))
            if code == 0:
                receipt = json.dumps({"code": 0, "time": dt.datetime.now().astimezone().isoformat()})
                db.execute("UPDATE outbox SET receipt=? WHERE key=?", (receipt, key))
                db.execute("DELETE FROM delivery_attempt WHERE key=?", (key,))
                db.commit()
                LOG.info("Feishu accepted business_code=0")
                stats["accepted"] += 1
                continue
            status = "rejected" if isinstance(code, int) else "uncertain"
            LOG.warning(
                "Feishu pending status=%s business_code=%s",
                status,
                code if isinstance(code, int) else "unknown",
            )
        except urllib.error.HTTPError as exc:
            status = "rejected" if exc.code in RETRYABLE_HTTP_CODES else "uncertain"
            LOG.warning("Feishu pending status=%s HTTP=%s", status, exc.code)
        except (OSError, ValueError, AttributeError):
            status = "uncertain"
            LOG.warning("Feishu pending: delivery cannot be confirmed")

        db.execute("UPDATE delivery_attempt SET status=? WHERE key=?", (status, key))
        db.commit()
        stats[status] += 1

    return stats
