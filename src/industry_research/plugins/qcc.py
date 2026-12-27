"""精简企查查 MCP 插件（硬限单家 ≤3 次调用，402/额度不足自动软降级）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any, Callable
import urllib.error
import urllib.request

from ..core.contracts import ResearchSubject, SourceResult
from .base import CollectorPlugin

LOG = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
MAX_CALLS = 3
ALLOWED_TOOLS: dict[str, tuple[str, ...]] = {
    "company": ("get_company_registration_info", "get_company_profile"),
    "risk": ("get_company_risk_scan",),
}
CALL_PLAN: tuple[tuple[str, str], ...] = (
    ("company", "get_company_registration_info"),
    ("company", "get_company_profile"),
    ("risk", "get_company_risk_scan"),
)
QUOTA_ERROR_RE = re.compile(r"300008|额度不足|余额不足")
SUFFIX_RE = re.compile(r"(?:网络|信息|电子|数据|数字|智能|软件)?(?:科技|技术)?(?:有限|股份有限|有限责任)公司$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止跟随 HTTP 重定向，避免 Authorization 凭据泄露至第三方域名。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class _QccCallError(Exception):
    """内部安全错误（仅携带不含凭据的原因码）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _scrub(text: str, secret: str) -> str:
    """防御性脱敏，确保授权凭据绝不出现在任何字符串中。"""
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _read_service_config(service: str, config_path: Path) -> tuple[str, str]:
    """原地读取本地桌面端配置中的企查查 MCP URL 与授权值，严禁记录或抛出凭据。"""
    url = f"https://agent.qcc.com/mcp/{service}/stream"
    if not config_path.is_file():
        raise _QccCallError("config_missing")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        entry = raw["mcpServers"][f"qcc-{service}"]
    except (OSError, ValueError, KeyError, TypeError):
        raise _QccCallError("config_invalid") from None

    if not isinstance(entry, dict) or entry.get("disabled"):
        raise _QccCallError("config_disabled")
    args = entry.get("args") or []
    if url not in args:
        raise _QccCallError("config_url_mismatch")
    env = entry.get("env") or {}
    auth = env.get("QCC_AUTH") if isinstance(env, dict) else ""
    if not isinstance(auth, str) or not auth.strip():
        raise _QccCallError("auth_missing")
    return url, auth


def _build_default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoRedirect())


def _is_subject_match(registration: Any, subject: ResearchSubject) -> bool:
    """仅当 registration 有实际内容时校验是否与目标主体明显不符。"""
    serialized = json.dumps(registration, ensure_ascii=False)
    if not serialized or serialized in ("[]", "{}", '""', "null"):
        return True
    candidates: list[str] = []
    if subject.company_full_name:
        candidates.append(subject.company_full_name.strip())
        core = SUFFIX_RE.sub("", subject.company_full_name.strip()).strip()
        if len(core) >= 2:
            candidates.append(core)
    if subject.company_short_name and len(subject.company_short_name.strip()) >= 2:
        candidates.append(subject.company_short_name.strip())
    if not candidates:
        return True
    lowered = serialized.lower()
    return any(token.lower() in lowered for token in candidates)


class _McpSession:
    """最小化 MCP Streamable HTTP 会话封装。"""

    def __init__(
        self,
        url: str,
        auth_value: str,
        opener: Any,
        timeout: float,
    ) -> None:
        self._url = url
        self._auth = auth_value
        self._opener = opener
        self._timeout = timeout
        self._serial = 0
        self._headers = {
            "Authorization": auth_value,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self._available_tools: set[str] | None = None

    def _request(self, method: str, params: dict[str, Any], notification: bool = False) -> Any:
        self._serial += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            message["id"] = self._serial
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self._url, data=body, headers=dict(self._headers), method="POST")
        try:
            with self._opener.open(req, timeout=self._timeout) as response:
                session_id = response.headers.get("Mcp-Session-Id")
                if session_id:
                    self._headers["Mcp-Session-Id"] = session_id
                if notification:
                    return None
                content_type = response.headers.get_content_type()
                if content_type == "application/json":
                    reply = json.loads(response.read(1_000_000))
                else:
                    reply = {}
                    for _ in range(50):
                        line = response.readline(1_000_000)
                        if not line:
                            break
                        if line.startswith(b"data:"):
                            candidate = json.loads(line[5:])
                            if candidate.get("id") == self._serial:
                                reply = candidate
                                break
        except urllib.error.HTTPError as exc:
            if exc.code == 402:
                raise _QccCallError("quota_exhausted:http_402") from None
            if exc.code in (401, 403):
                raise _QccCallError(f"auth_error:http_{exc.code}") from None
            if exc.code == 429:
                raise _QccCallError("rate_limited:http_429") from None
            raise _QccCallError(f"http_error:{exc.code}") from None
        except TimeoutError:
            raise _QccCallError("timeout") from None
        except (urllib.error.URLError, OSError):
            raise _QccCallError("network_error") from None
        except (ValueError, TypeError):
            raise _QccCallError("invalid_response") from None

        if not isinstance(reply, dict) or reply.get("id") != self._serial or "result" not in reply:
            raise _QccCallError("rpc_error")
        return reply["result"]

    def initialize_and_list_tools(self) -> set[str]:
        if self._available_tools is not None:
            return self._available_tools
        initialized = self._request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "industry-research", "version": "1"},
            },
        )
        protocol_version = initialized.get("protocolVersion") if isinstance(initialized, dict) else ""
        if protocol_version:
            self._headers["MCP-Protocol-Version"] = str(protocol_version)
        self._request("notifications/initialized", {}, notification=True)
        listed = self._request("tools/list", {})
        tools = listed.get("tools", []) if isinstance(listed, dict) else []
        self._available_tools = {
            str(tool.get("name")) for tool in tools if isinstance(tool, dict) and tool.get("name")
        }
        return self._available_tools

    def call_tool(self, tool_name: str, search_key: str) -> dict[str, Any]:
        result = self._request(
            "tools/call",
            {"name": tool_name, "arguments": {"searchKey": search_key}},
        )
        if not isinstance(result, dict):
            raise _QccCallError("rpc_error")
        return result


class QccPlugin(CollectorPlugin):
    """精简版企查查采集器：仅调用 3 个核心接口，任何异常均软降级且不泄露凭据。"""

    name = "qcc"

    def __init__(
        self,
        config_path: Path | str | None = None,
        opener_factory: Callable[[], Any] | None = None,
        max_calls: int = MAX_CALLS,
        timeout: float = 15.0,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        self._opener_factory = opener_factory or _build_default_opener
        # 硬上限锁定在 MAX_CALLS（3）以内，防止误配导致额度损耗
        self.max_calls = min(max(0, int(max_calls)), MAX_CALLS)
        self.timeout = timeout

    def collect(self, subject: ResearchSubject) -> SourceResult:
        if subject.mode == "industry":
            return SourceResult(source=self.name, status="skipped", reason="industry_mode")
        search_key = (subject.company_full_name or subject.company_short_name).strip()
        if not search_key:
            return SourceResult(source=self.name, status="skipped", reason="missing_company_name")
        if self.max_calls <= 0:
            return SourceResult(source=self.name, status="disabled", reason="max_calls_zero")

        results: dict[str, dict[str, Any]] = {"company": {}, "risk": {}}
        warnings: list[str] = []
        calls_made = 0
        sessions: dict[str, _McpSession] = {}
        degraded_reason = ""
        known_secrets: list[str] = []

        for service, tool_name in CALL_PLAN:
            if tool_name not in ALLOWED_TOOLS.get(service, ()):
                continue
            if calls_made >= self.max_calls:
                break

            try:
                if service not in sessions:
                    url, auth_value = _read_service_config(service, self.config_path)
                    known_secrets.append(auth_value)
                    session = _McpSession(url, auth_value, self._opener_factory(), self.timeout)
                    session.initialize_and_list_tools()
                    sessions[service] = session

                session = sessions[service]
                available = session.initialize_and_list_tools()
                if tool_name not in available:
                    warnings.append(f"tool_unavailable:{tool_name}")
                    continue

                calls_made += 1
                reply = session.call_tool(tool_name, search_key)
                if reply.get("isError"):
                    detail = json.dumps(reply.get("content", []), ensure_ascii=False)
                    for secret in known_secrets:
                        detail = _scrub(detail, secret)
                    if QUOTA_ERROR_RE.search(detail):
                        degraded_reason = "quota_exhausted"
                        LOG.warning("QCC service=%s quota exhausted", service)
                        break
                    degraded_reason = f"tool_error:{tool_name}"
                    LOG.warning("QCC service=%s tool=%s returned error", service, tool_name)
                    break

                content = reply.get("content", [])
                serialized = json.dumps(content, ensure_ascii=False)
                for secret in known_secrets:
                    serialized = _scrub(serialized, secret)
                cleaned = json.loads(serialized)
                results[service][tool_name] = cleaned

                if tool_name == "get_company_registration_info" and not _is_subject_match(cleaned, subject):
                    warnings.append("subject_mismatch")
            except _QccCallError as exc:
                degraded_reason = exc.reason
                LOG.warning("QCC service=%s degraded reason=%s", service, degraded_reason)
                break
            except Exception as exc:  # noqa: BLE001 — 防止任何意外异常阻断流水线或泄露凭据
                degraded_reason = f"unexpected:{type(exc).__name__}"
                LOG.warning("QCC service=%s degraded reason=%s", service, degraded_reason)
                break

        has_any_data = bool(results["company"] or results["risk"])
        if degraded_reason:
            return SourceResult(
                source=self.name,
                status="degraded",
                data=results,
                reason=degraded_reason,
                calls_made=calls_made,
                warnings=warnings,
            )
        if not has_any_data:
            return SourceResult(
                source=self.name,
                status="degraded",
                data=results,
                reason="no_data_returned",
                calls_made=calls_made,
                warnings=warnings,
            )
        return SourceResult(
            source=self.name,
            status="ok",
            data=results,
            calls_made=calls_made,
            warnings=warnings,
        )
