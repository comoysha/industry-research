"""service 兼容存储、截图 OCR、飞书推送状态机与 HTTP 守护进程单测。"""

from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error

from industry_research.service.daemon import ResearchDaemonServer, backfill_shots
from industry_research.service.notify import (
    AUTH_MARKER_NAME,
    enqueue_notice,
    notify_pending,
    webhook_target,
)
from industry_research.service.screenshot import process_screenshot, redact_pii
from industry_research.service.storage import (
    EXPECTED_TABLES,
    list_pending_shots,
    mark_finished,
    open_database,
    record_event,
    record_report,
    record_shot_retry,
    worker_lock,
)

# 用于验证旧版兼容性的 6 表 schema
PROD_SCHEMA_SQL = """
CREATE TABLE delivery_attempt (key TEXT PRIMARY KEY, status TEXT NOT NULL);
CREATE TABLE events (key TEXT PRIMARY KEY, path TEXT NOT NULL);
CREATE TABLE finished (key TEXT PRIMARY KEY);
CREATE TABLE outbox (key TEXT PRIMARY KEY, path TEXT NOT NULL, receipt TEXT);
CREATE TABLE reports (key TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE shot_retry (key TEXT PRIMARY KEY, attempted_at REAL NOT NULL);
"""

FAKE_HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/" + "00000000-1111-2222-3333-444444444444"


class ServiceAndStorageTest(unittest.TestCase):
    def test_storage_compatible_with_legacy_6_tables_zero_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "jobs.sqlite"
            raw = sqlite3.connect(db_path)
            raw.executescript(PROD_SCHEMA_SQL)
            raw.execute("INSERT INTO events VALUES ('k1', '/tmp/a.png')")
            raw.execute("INSERT INTO reports VALUES ('r1', '/tmp/r.md', 'abc')")
            raw.execute("INSERT INTO outbox VALUES ('r1', '/tmp/r.md', '{\"code\":0}')")
            raw.execute("INSERT INTO finished VALUES ('k_done')")
            raw.execute("INSERT INTO shot_retry VALUES ('k_retry', 1234.5)")
            raw.execute("INSERT INTO delivery_attempt VALUES ('r_old', 'uncertain')")
            raw.commit()
            raw.close()

            with open_database(db_path) as db:
                tables = tuple(
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                )
                self.assertEqual(tables, EXPECTED_TABLES)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM finished").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM shot_retry").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM delivery_attempt").fetchone()[0], 1)

                record_event(db, "k2", root / "b.png")
                record_report(db, "r2", root / "r2.md", "def")
                record_shot_retry(db, "k2", 2000.0)
                pending = list_pending_shots(db)
                self.assertEqual([k for k, _ in pending], ["k1", "k2"])
                mark_finished(db, "k1")
                self.assertEqual([k for k, _ in list_pending_shots(db)], ["k2"])

            lock_path = root / "worker.lock"
            with worker_lock(lock_path) as first:
                self.assertTrue(first)
                with worker_lock(lock_path) as second:
                    self.assertFalse(second)

    def test_screenshot_redacts_pii_and_validates_digest(self) -> None:
        self.assertEqual(redact_pii("联系 13000000001 或 hr@example.com"), "联系 [遮蔽] 或 [遮蔽]")
        with tempfile.TemporaryDirectory() as tmp:
            shots_dir = Path(tmp) / "BOSS直聘"
            shots_dir.mkdir()
            img = shots_dir / "sample.png"
            data = b"fake-png-content"
            img.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()

            captured_prompt: list[str] = []

            def fake_llm(prompt: str) -> str:
                captured_prompt.append(prompt)
                return json.dumps({"title": "AI产品经理", "jd": "负责工作流产品"}, ensure_ascii=False)

            task = process_screenshot(
                img,
                digest,
                shots_dir=shots_dir,
                ocr_runner=lambda _p: "杭州示例星栅虚构科技有限公司\n职位描述\n联系 13000000000 contact@example.org",
                llm_runner=fake_llm,
            )
            self.assertEqual(task["company_full_name"], "杭州示例星栅虚构科技有限公司")
            self.assertEqual(task["roles"][0]["job_title"], "AI产品经理")
            self.assertNotIn("13000000000", captured_prompt[0])
            self.assertNotIn("contact@example.org", captured_prompt[0])

            # 摘要不符直接拒绝
            with self.assertRaises(ValueError):
                process_screenshot(img, "0" * 64, shots_dir=shots_dir, ocr_runner=lambda _p: "")

            # 已关闭职位返回 None
            closed = process_screenshot(
                img,
                digest,
                shots_dir=shots_dir,
                ocr_runner=lambda _p: "职位已关闭 杭州示例星栅虚构科技有限公司",
                llm_runner=fake_llm,
            )
            self.assertIsNone(closed)

    def test_feishu_notify_state_machine_and_no_notify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secrets_file = root / "secrets.env"
            secrets_file.write_text(f"export FEISHU_NOTIFY_WEBHOOK={FAKE_HOOK}\n", encoding="utf-8")
            self.assertEqual(webhook_target(secrets_file), FAKE_HOOK)
            (root / AUTH_MARKER_NAME).write_text("", encoding="utf-8")

            report = root / "2000-01-02_demo.md"
            report.write_text("# demo\n", encoding="utf-8")
            report_digest = hashlib.sha256(report.read_bytes()).hexdigest()

            with open_database(root / "jobs.sqlite") as db:
                record_report(db, "k_skip", report, report_digest)
                self.assertFalse(enqueue_notice(db, "k_skip", report, no_notify=True))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
                stats_skip = notify_pending(
                    db,
                    no_notify=True,
                    state_root=root,
                    secrets_path=secrets_file,
                    poster=lambda *_: (_ for _ in ()).throw(AssertionError("should not send")),
                )
                self.assertEqual(stats_skip["accepted"], 0)

                # 1) HTTP 429 -> rejected（可重试）
                record_report(db, "k1", report, report_digest)
                self.assertTrue(enqueue_notice(db, "k1", report))

                def poster_429(_url: str, _name: str) -> dict[str, object]:
                    raise urllib.error.HTTPError(FAKE_HOOK, 429, "Too Many Requests", {}, None)

                s1 = notify_pending(db, state_root=root, secrets_path=secrets_file, poster=poster_429)
                self.assertEqual(s1["rejected"], 1)
                self.assertEqual(
                    db.execute("SELECT status FROM delivery_attempt WHERE key='k1'").fetchone()[0],
                    "rejected",
                )

                # 2) 重试返回 code==0 -> 写入 receipt 且清理 delivery_attempt，后续不重发
                sent_count = 0

                def poster_ok(_url: str, _name: str) -> dict[str, object]:
                    nonlocal sent_count
                    sent_count += 1
                    return {"code": 0}

                s2 = notify_pending(db, state_root=root, secrets_path=secrets_file, poster=poster_ok)
                self.assertEqual(s2["accepted"], 1)
                self.assertEqual(sent_count, 1)
                self.assertIsNotNone(db.execute("SELECT receipt FROM outbox WHERE key='k1'").fetchone()[0])
                self.assertIsNone(db.execute("SELECT status FROM delivery_attempt WHERE key='k1'").fetchone())
                notify_pending(db, state_root=root, secrets_path=secrets_file, poster=poster_ok)
                self.assertEqual(sent_count, 1)

                # 3) uncertain -> 防重复，不再发送
                record_report(db, "k2", report, report_digest)
                enqueue_notice(db, "k2", report)

                def poster_timeout(_url: str, _name: str) -> dict[str, object]:
                    raise TimeoutError("network glitch")

                s3 = notify_pending(db, state_root=root, secrets_path=secrets_file, poster=poster_timeout)
                self.assertEqual(s3["uncertain"], 1)
                self.assertEqual(
                    db.execute("SELECT status FROM delivery_attempt WHERE key='k2'").fetchone()[0],
                    "uncertain",
                )
                s4 = notify_pending(db, state_root=root, secrets_path=secrets_file, poster=poster_ok)
                self.assertEqual(s4["accepted"], 0)
                self.assertEqual(sent_count, 1)

    def test_daemon_endpoints_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shots_dir = root / "BOSS直聘"
            shots_dir.mkdir()
            shot_file = shots_dir / "shot1.png"
            shot_bytes = b"image-bytes"
            shot_file.write_bytes(shot_bytes)
            shot_sha = hashlib.sha256(shot_bytes).hexdigest()
            db_path = root / "jobs.sqlite"

            # backfill
            self.assertEqual(backfill_shots(shots_dir=shots_dir, db_path=db_path), 1)
            self.assertEqual(backfill_shots(shots_dir=shots_dir, db_path=db_path), 0)

            dispatched: list[str] = []
            done = threading.Event()

            def fake_worker(kind: str) -> int:
                dispatched.append(kind)
                if len(dispatched) >= 2:
                    done.set()
                return 0

            server = ResearchDaemonServer(
                ("127.0.0.1", 0),
                db_path=db_path,
                shots_dir=shots_dir,
                worker_runner=fake_worker,
                version="0.1.0-test",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["version"], "0.1.0-test")
                self.assertIn("busy", body)

                # /tick 非空体 400，空体 202
                conn.request("POST", "/tick", body=b"bad", headers={"Content-Length": "3"})
                self.assertEqual(conn.getresponse().status, 400)
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("POST", "/tick", body=b"", headers={"Content-Length": "0"})
                r_tick = conn.getresponse()
                r_tick.read()
                self.assertEqual(r_tick.status, 202)

                # /shot 非法事件 400
                bad_payload = json.dumps({"event": "other", "category": "BOSS直聘", "sha256": shot_sha, "path": str(shot_file)}).encode()
                conn.request("POST", "/shot", body=bad_payload, headers={"Content-Length": str(len(bad_payload))})
                r_bad = conn.getresponse()
                r_bad.read()
                self.assertEqual(r_bad.status, 400)

                # /shot 越界路径 400
                outside = root / "outside.png"
                outside.write_bytes(shot_bytes)
                out_payload = json.dumps({"event": "quick_shot.uploaded", "category": "BOSS直聘", "sha256": shot_sha, "path": str(outside)}).encode()
                conn.request("POST", "/shot", body=out_payload, headers={"Content-Length": str(len(out_payload))})
                r_out = conn.getresponse()
                r_out.read()
                self.assertEqual(r_out.status, 400)

                # /shot 合法事件 202
                good_payload = json.dumps(
                    {
                        "event": "quick_shot.uploaded",
                        "category": "BOSS直聘",
                        "sha256": shot_sha,
                        "path": str(shot_file),
                    }
                ).encode()
                conn.request("POST", "/shot", body=good_payload, headers={"Content-Length": str(len(good_payload))})
                r_good = conn.getresponse()
                r_good.read()
                self.assertEqual(r_good.status, 202)
                conn.close()

                done.wait(timeout=3)
                self.assertIn("tick", dispatched)
                self.assertIn("shot", dispatched)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
