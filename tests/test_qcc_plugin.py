"""精简企查查 MCP 插件单测：≤3 次硬上限、402/300008 软降级、主体告警与防凭据泄露。"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
import tempfile
import unittest
import urllib.error

from industry_research.core.contracts import ResearchSubject
from industry_research.plugins.qcc import ALLOWED_TOOLS, NoRedirect, QccPlugin

FAKE_AUTH = "Bearer TEST_SECRET_QCC_TOKEN_XYZ_987654"


class _FakeHeaders(dict):
    def get_content_type(self) -> str:
        ctype = self.get("Content-Type", "application/json")
        return ctype.split(";", 1)[0].strip()


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "application/json", session_id: str = "sess-1") -> None:
        self._stream = io.BytesIO(body)
        self.headers = _FakeHeaders({"Content-Type": content_type, "Mcp-Session-Id": session_id})

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def readline(self, size: int = -1) -> bytes:
        return self._stream.readline(size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeMcpOpener:
    def __init__(self, tool_handler, use_sse: bool = False) -> None:
        self.tool_handler = tool_handler
        self.use_sse = use_sse
        self.tool_calls: list[tuple[str, str]] = []

    def open(self, request, timeout: float = 15.0) -> _FakeResponse:
        url = request.full_url
        service = "company" if "/company/" in url else "risk"
        payload = json.loads(request.data.decode("utf-8"))
        method = payload.get("method")
        req_id = payload.get("id")

        if method == "initialize":
            reply = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}}
        elif method == "notifications/initialized":
            return _FakeResponse(b"", content_type="application/json")
        elif method == "tools/list":
            # 故意多暴露不在白名单里的工具，确保插件严格只调白名单 3 个
            extra = ["get_shareholder_info", "get_annual_reports", "get_financial_data"] if service == "company" else ["get_administrative_penalty"]
            tools = [{"name": name} for name in (*ALLOWED_TOOLS[service], *extra)]
            reply = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
        elif method == "tools/call":
            tool_name = payload["params"]["name"]
            self.tool_calls.append((service, tool_name))
            result = self.tool_handler(service, tool_name, payload["params"]["arguments"])
            reply = {"jsonrpc": "2.0", "id": req_id, "result": result}
        else:
            raise AssertionError(f"Unexpected MCP method: {method}")

        raw = json.dumps(reply, ensure_ascii=False).encode("utf-8")
        if self.use_sse:
            return _FakeResponse(b"event: message\ndata: " + raw + b"\n\n", content_type="text/event-stream")
        return _FakeResponse(raw, content_type="application/json")


def _write_fake_config(folder: Path, *, disabled: bool = False) -> Path:
    cfg = {
        "mcpServers": {
            "qcc-company": {
                "disabled": disabled,
                "args": ["https://agent.qcc.com/mcp/company/stream"],
                "env": {"QCC_AUTH": FAKE_AUTH},
            },
            "qcc-risk": {
                "disabled": disabled,
                "args": ["https://agent.qcc.com/mcp/risk/stream"],
                "env": {"QCC_AUTH": FAKE_AUTH},
            },
        }
    }
    path = folder / "claude_desktop_config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


class QccPluginTest(unittest.TestCase):
    def test_normal_flow_calls_exactly_three_whitelisted_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fake_config(Path(tmp))

            def handler(service: str, tool_name: str, args: dict) -> dict:
                if tool_name == "get_company_registration_info":
                    return {"content": [{"text": "杭州示例星栅虚构科技有限公司 存续"}]}
                if tool_name == "get_company_profile":
                    return {"content": [{"text": "空间计算与三维重建"}]}
                return {"content": [{"text": "未检出经营异常"}]}

            opener = _FakeMcpOpener(handler, use_sse=True)
            plugin = QccPlugin(config_path=cfg, opener_factory=lambda: opener, max_calls=99)
            self.assertEqual(plugin.max_calls, 3)

            subject = ResearchSubject(company_short_name="示例星栅", company_full_name="杭州示例星栅虚构科技有限公司")
            result = plugin.collect(subject)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.calls_made, 3)
            self.assertEqual(
                opener.tool_calls,
                [
                    ("company", "get_company_registration_info"),
                    ("company", "get_company_profile"),
                    ("risk", "get_company_risk_scan"),
                ],
            )
            self.assertEqual(result.warnings, [])
            self.assertNotIn(FAKE_AUTH, json.dumps(result.to_dict(), ensure_ascii=False))

    def test_http_402_immediately_degrades_without_raising_or_leaking_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fake_config(Path(tmp))
            calls = []

            def handler(service: str, tool_name: str, args: dict) -> dict:
                calls.append(tool_name)
                if tool_name == "get_company_registration_info":
                    return {"content": [{"text": "杭州示例星栅虚构科技有限公司"}]}
                raise urllib.error.HTTPError(
                    url="https://agent.qcc.com/mcp/company/stream",
                    code=402,
                    msg=f"Payment Required {FAKE_AUTH}",
                    hdrs=_FakeHeaders(),
                    fp=None,
                )

            opener = _FakeMcpOpener(handler)
            plugin = QccPlugin(config_path=cfg, opener_factory=lambda: opener)
            with self.assertLogs("industry_research.plugins.qcc", level=logging.WARNING) as logs:
                result = plugin.collect(ResearchSubject(company_full_name="杭州示例星栅虚构科技有限公司"))

            self.assertEqual(result.status, "degraded")
            self.assertEqual(result.reason, "quota_exhausted:http_402")
            self.assertEqual(result.calls_made, 2)
            self.assertEqual(calls, ["get_company_registration_info", "get_company_profile"])
            # 保留已采集的部分结果
            self.assertIn("get_company_registration_info", result.data["company"])
            self.assertNotIn(FAKE_AUTH, json.dumps(result.to_dict(), ensure_ascii=False))
            self.assertNotIn(FAKE_AUTH, "\n".join(logs.output))

    def test_business_error_300008_degrades_and_scrubs_echoed_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fake_config(Path(tmp))

            def handler(service: str, tool_name: str, args: dict) -> dict:
                return {"isError": True, "content": [{"text": f"300008 额度不足 {FAKE_AUTH}"}]}

            opener = _FakeMcpOpener(handler)
            plugin = QccPlugin(config_path=cfg, opener_factory=lambda: opener)
            result = plugin.collect(ResearchSubject(company_full_name="杭州示例星栅虚构科技有限公司"))
            self.assertEqual(result.status, "degraded")
            self.assertEqual(result.reason, "quota_exhausted")
            self.assertEqual(result.calls_made, 1)
            self.assertNotIn(FAKE_AUTH, json.dumps(result.to_dict(), ensure_ascii=False))

    def test_subject_mismatch_emits_soft_warning_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _write_fake_config(Path(tmp))

            def handler(service: str, tool_name: str, args: dict) -> dict:
                return {"content": [{"text": "完全无关的另一家公司"}]}

            opener = _FakeMcpOpener(handler)
            plugin = QccPlugin(config_path=cfg, opener_factory=lambda: opener)
            result = plugin.collect(ResearchSubject(company_short_name="示例星栅", company_full_name="杭州示例星栅虚构科技有限公司"))
            self.assertEqual(result.status, "ok")
            self.assertIn("subject_mismatch", result.warnings)
            self.assertEqual(result.calls_made, 3)

    def test_missing_config_and_industry_mode_and_no_redirect(self) -> None:
        plugin = QccPlugin(config_path="/tmp/does-not-exist-qcc-cfg.json")
        res = plugin.collect(ResearchSubject(company_full_name="测试公司"))
        self.assertEqual(res.status, "degraded")
        self.assertEqual(res.reason, "config_missing")
        self.assertEqual(res.calls_made, 0)

        skipped = plugin.collect(ResearchSubject(mode="industry", topic="AI Agent"))
        self.assertEqual(skipped.status, "skipped")

        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example"))


if __name__ == "__main__":
    unittest.main()
