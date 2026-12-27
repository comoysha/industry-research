"""Orca 内置浏览器统一复用层：专用收藏页归属保护、临时后台 tab 安全关闭与风控检测。"""

from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Iterator, Literal
from urllib.parse import parse_qs, urljoin, urlsplit

LOG = logging.getLogger(__name__)

DEFAULT_CLI = "orca"
DEFAULT_ORCA_CONFIG = Path.home() / ".local/state/industry-research/orca-browser.json"
DEFAULT_PROFILE = "default"
ORIGIN = "https://www.zhipin.com"
FAVORITES_URL = ORIGIN + "/web/geek/recommend?tab=4&sub=1"

BlockKind = Literal["captcha", "login_wall", "rate_limited", "none"]
CommandRunner = Callable[..., dict[str, Any]]

RISK_JS = (
    "(() => /\\/(?:login|web\\/user)(?:[/?]|$)|security-check|verify-slider|captcha|geetest/i.test(location.href)"
    " || /登录|安全验证|验证码|人机验证/.test(document.title)"
    " || !!document.querySelector('.verify-slider,.geetest_holder,#nc_1_wrapper,.security-check,.login-dialog,.login-register'))()"
)

_CAPTCHA_URL_RE = re.compile(r"security-check|verify-slider|captcha|geetest|baxia|safe[-_]?verify", re.I)
_CAPTCHA_TEXT_RE = re.compile(
    r"滑块|拖动滑块|滑动验证|验证码|极验|安全验证|人机验证|点击完成验证|旋转图片|按语序点击|异常流量验证|geetest",
    re.I,
)
_LOGIN_URL_RE = re.compile(r"/(?:login|signin|passport|sso|web/user)(?:[/?#]|$)", re.I)
_LOGIN_TITLE_RE = re.compile(r"登录|请登录|账号登录|扫码登录|安全登录|sign\s*in|log\s*in", re.I)
_LOGIN_BODY_RE = re.compile(
    r"请先登录|登录后查看|扫码登录|立即登录查看|账号密码登录|短信登录|登录后继续|login\s*required|sign\s*in\s*to\s*continue",
    re.I,
)
_RATE_LIMIT_TEXT_RE = re.compile(
    r"请求过于频繁|访问过于频繁|操作太频繁|访问受限|稍后再试|rate\s*limit|too\s*many\s*requests",
    re.I,
)
_JOB_DETAIL_PATH_RE = re.compile(r"/job_detail/[\w-]+\.html")
_UNAVAILABLE_CODES = frozenset({"browser_host_unavailable", "runtime_unavailable"})


class OrcaBrowserError(RuntimeError):
    """Orca 浏览器层基础异常。"""


class OrcaUnavailableError(OrcaBrowserError):
    """Orca 桌面端或浏览器宿主不可用。"""


class OrcaCommandError(OrcaBrowserError):
    """单次 Orca CLI 命令返回错误。"""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def run_orca_command(*args: str, cli: str = DEFAULT_CLI, timeout: float = 35.0) -> dict[str, Any]:
    """调用本地 Orca CLI 的 browser 子命令并返回 result 字典。"""
    try:
        proc = subprocess.run(
            [cli, "browser", *args, "--json"],
            cwd="/",
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        answer = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise OrcaUnavailableError("Orca browser unavailable") from exc

    if proc.returncode or not answer.get("ok"):
        code = str((answer.get("error") or {}).get("code") or "")
        if code in _UNAVAILABLE_CODES:
            raise OrcaUnavailableError(code)
        if code == "browser_expected_url_mismatch":
            raise OrcaCommandError(code, code=code)
        raise OrcaCommandError("Orca browser command failed", code=code)

    result = answer.get("result")
    return result if isinstance(result, dict) else {}


def is_favorites(url: str) -> bool:
    """严格判断 URL 是否为 BOSS 职位收藏列表页（tab=4&sub=1）。"""
    route = urlsplit(str(url or ""))
    query = parse_qs(route.query)
    return (
        route.scheme,
        route.netloc,
        route.path,
        query.get("tab"),
        query.get("sub"),
    ) == (
        "https",
        "www.zhipin.com",
        "/web/geek/recommend",
        ["4"],
        ["1"],
    )


def detect_block(
    url: str = "",
    title: str = "",
    body_text: str = "",
    http_status: int | None = None,
) -> BlockKind:
    """统一风控检测：区分 captcha / login_wall / rate_limited / none。

    严禁任何自动点击滑块、破解验证码或绕过登录墙行为，仅作识别与软降级依据。
    """
    u = str(url or "")
    t = str(title or "")
    b = str(body_text or "")

    # 1. 优先识别验证码/滑块/安全验证（哪怕同时返回 403/200）
    if _CAPTCHA_URL_RE.search(u) or _CAPTCHA_TEXT_RE.search(t) or _CAPTCHA_TEXT_RE.search(b):
        return "captcha"

    # 2. HTTP 状态码硬信号
    if http_status in (429, 403):
        return "rate_limited"
    if http_status == 401:
        return "login_wall"

    # 3. 登录墙特征
    if _LOGIN_URL_RE.search(u) or _LOGIN_TITLE_RE.search(t) or _LOGIN_BODY_RE.search(b):
        return "login_wall"

    # 4. 限流/频控文案特征
    if _RATE_LIMIT_TEXT_RE.search(t) or _RATE_LIMIT_TEXT_RE.search(b):
        return "rate_limited"

    return "none"


def load_orca_settings(config_path: Path | str | None = None) -> dict[str, Any]:
    """读取 orca-browser.json 配置（文件不存在时返回空字典）。"""
    path = Path(config_path).expanduser() if config_path is not None else DEFAULT_ORCA_CONFIG
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class Browser:
    """封装 Orca 内置浏览器 tab 生命周期，严格维护 BOSS 专用收藏页归属与临时 tab 清理。"""

    def __init__(
        self,
        config: Path | str | None = None,
        *,
        settings: dict[str, Any] | None = None,
        workspace: str | None = None,
        profile: str | None = None,
        runner: CommandRunner | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        cli: str = DEFAULT_CLI,
    ) -> None:
        self.config = Path(config).expanduser() if config is not None else None
        if settings is not None:
            self.settings = dict(settings)
        elif self.config is not None and self.config.is_file():
            self.settings = json.loads(self.config.read_text(encoding="utf-8"))
        else:
            self.settings = {}
        self.scope = workspace or str(self.settings.get("workspace") or "")
        self.profile = profile or str(self.settings.get("profile") or DEFAULT_PROFILE)
        self._runner = runner
        self._sleep = sleep_fn
        self._cli = cli

    def _cmd(self, *args: str, timeout: float = 35.0) -> dict[str, Any]:
        if self._runner is not None:
            return self._runner(*args)
        return run_orca_command(*args, cli=self._cli, timeout=timeout)

    def create(self, url: str, *, profile: str | None = None, workspace: str | None = None) -> str:
        scope = workspace if workspace is not None else self.scope
        prof = profile if profile is not None else self.profile
        args: list[str] = ["tab", "create"]
        if scope:
            args.extend(["--worktree", scope])
        if prof:
            args.extend(["--profile", prof])
        args.extend(["--url", url])
        result = self._cmd(*args)
        page_id = str(result.get("browserPageId") or "")
        if not page_id:
            raise OrcaCommandError("Orca tab create did not return browserPageId")
        return page_id

    def close(self, page: str) -> None:
        if not page:
            return
        self._cmd("tab", "close", "--page", page)

    @contextmanager
    def temp_tab(
        self,
        url: str,
        *,
        profile: str | None = None,
        workspace: str | None = None,
    ) -> Iterator[str]:
        """在指定 workspace + profile 创建后台临时 tab，并在 finally 中确保关闭。"""
        page = self.create(url, profile=profile, workspace=workspace)
        try:
            yield page
        finally:
            try:
                self.close(page)
            except Exception as exc:  # noqa: BLE001 — 清理阶段绝不覆盖业务异常
                LOG.warning("failed closing Orca temp tab: %s", type(exc).__name__)

    def evaluate(self, page: str, expression: str, url: str | None = None) -> Any:
        guard = ("--expect-url", url) if url else ()
        answer = self._cmd("eval", "--page", page, *guard, "--expression", expression)
        raw = answer.get("result")
        if isinstance(raw, str):
            return json.loads(raw)
        return raw

    def list_tabs(self, *, workspace: str | None = None) -> list[dict[str, Any]]:
        scope = workspace if workspace is not None else self.scope
        args: list[str] = ["tab", "list"]
        if scope:
            args.extend(["--worktree", scope])
        res = self._cmd(*args)
        tabs = res.get("tabs", [])
        return [t for t in tabs if isinstance(t, dict)]

    def tab(self, page: str, *, profile: str | None = None, workspace: str | None = None) -> dict[str, Any]:
        tabs = self.list_tabs(workspace=workspace)
        expected_profile = profile if profile is not None else self.profile
        selected = next((t for t in tabs if t.get("browserPageId") == page), None)
        if not selected or (expected_profile and selected.get("profileId") != expected_profile):
            raise OrcaCommandError("BOSS dedicated page or profile missing")
        return selected

    def tab_optional(self, page: str, *, workspace: str | None = None) -> dict[str, Any] | None:
        tabs = self.list_tabs(workspace=workspace)
        return next((t for t in tabs if t.get("browserPageId") == page), None)

    def favorite_page(self) -> tuple[str, bool]:
        """定位或创建 BOSS 专用收藏页，绝不劫持其他已存在的收藏页。"""
        if not self.scope:
            raise OrcaCommandError("BOSS dedicated workspace missing")
        tabs = self.list_tabs()
        pinned = str(self.settings.get("page") or "")
        if pinned and any(t.get("browserPageId") == pinned for t in tabs):
            return pinned, False
        if any(is_favorites(str(t.get("url") or "")) for t in tabs):
            raise OrcaCommandError("BOSS dedicated page missing and another favorites page exists")
        pinned = self.create(FAVORITES_URL)
        self.settings["page"] = pinned
        if self.config is not None:
            self.config.parent.mkdir(parents=True, exist_ok=True)
            temp = self.config.with_suffix(".tmp")
            temp.write_text(json.dumps(self.settings, ensure_ascii=False) + "\n", encoding="utf-8")
            temp.replace(self.config)
        return pinned, True

    def blocked(self, page: str, tab: dict[str, Any]) -> bool:
        status = tab.get("httpStatus")
        url = str(tab.get("url") or "")
        title = str(tab.get("title") or "")
        if detect_block(url=url, title=title, http_status=status) != "none":
            return True
        return bool(self.evaluate(page, f"JSON.stringify({RISK_JS})"))

    def detect_tab_block(self, page: str, tab: dict[str, Any]) -> BlockKind:
        status = tab.get("httpStatus")
        url = str(tab.get("url") or "")
        title = str(tab.get("title") or "")
        initial = detect_block(url=url, title=title, http_status=status)
        if initial != "none":
            return initial
        probe_js = (
            "JSON.stringify({url: location.href || '', title: document.title || '', "
            "body: (document.body && document.body.innerText ? document.body.innerText.slice(0, 2000) : ''), "
            "risk: " + RISK_JS + "})"
        )
        info = self.evaluate(page, probe_js)
        if isinstance(info, dict):
            kind = detect_block(
                url=str(info.get("url") or url),
                title=str(info.get("title") or title),
                body_text=str(info.get("body") or ""),
                http_status=status,
            )
            if kind != "none":
                return kind
            if info.get("risk"):
                return "captcha"
        return "none"

    def read_favorites(self, expression: str, reload_tab: bool = False, *, max_polls: int = 15) -> dict[str, Any]:
        page, created = self.favorite_page()
        tab = self.tab(page)
        if self.blocked(page, tab):
            return {"risk_blocked": True}
        if reload_tab and not created:
            url = str(tab.get("url") or "")
            if not is_favorites(url):
                raise OrcaCommandError("BOSS dedicated favorites route changed")
            self._cmd("reload", "--page", page, "--expect-url", url)
        for _ in range(max_polls):
            tab = self.tab(page)
            if self.blocked(page, tab):
                return {"risk_blocked": True}
            url = str(tab.get("url") or "")
            if is_favorites(url):
                try:
                    result = self.evaluate(page, expression, url)
                except OrcaCommandError as exc:
                    if exc.code != "browser_expected_url_mismatch" and str(exc) != "browser_expected_url_mismatch":
                        raise
                    self._sleep(1)
                    continue
                if isinstance(result, dict) and (result.get("risk_blocked") or result.get("favorites_confirmed")):
                    return result
            self._sleep(1)
        raise OrcaCommandError("BOSS favorites panel could not be confirmed")

    def fetch_detail(self, href: str, expression: str, *, max_polls: int = 15) -> dict[str, Any]:
        url = urljoin(ORIGIN, href)
        target = urlsplit(url)
        if (target.scheme, target.netloc) != ("https", "www.zhipin.com") or not _JOB_DETAIL_PATH_RE.fullmatch(
            target.path
        ):
            raise OrcaCommandError("Unexpected BOSS job detail URL")
        with self.temp_tab(url) as page:
            for _ in range(max_polls):
                tab = self.tab(page)
                block_kind = self.detect_tab_block(page, tab)
                if block_kind != "none":
                    return {"risk_blocked": True, "block_kind": block_kind, "url": tab.get("url") or url}
                actual = str(tab.get("url") or "")
                current = urlsplit(actual)
                if (current.scheme, current.netloc, current.path) == (
                    target.scheme,
                    target.netloc,
                    target.path,
                ):
                    detail = self.evaluate(page, expression, actual)
                    if isinstance(detail, dict):
                        if detail.get("risk_blocked"):
                            return detail
                        if detail.get("header_name") or detail.get("jd_text") or detail.get("is_closed"):
                            return detail
                self._sleep(1)
            raise OrcaCommandError("BOSS job detail could not be confirmed")


@contextmanager
def temp_tab(
    url: str,
    *,
    profile: str | None = None,
    workspace: str | None = None,
    config: Path | str | None = None,
    browser: Browser | None = None,
    runner: CommandRunner | None = None,
) -> Iterator[str]:
    """模块级临时后台 tab 上下文管理器：确保异常/风控/超时均关闭 tab。"""
    if browser is not None:
        with browser.temp_tab(url, profile=profile, workspace=workspace) as page:
            yield page
        return
    cfg_path = Path(config).expanduser() if config is not None else DEFAULT_ORCA_CONFIG
    settings = load_orca_settings(cfg_path)
    instance = Browser(
        config=None,
        settings=settings,
        workspace=workspace or str(settings.get("workspace") or ""),
        profile=profile or str(settings.get("profile") or DEFAULT_PROFILE),
        runner=runner,
    )
    with instance.temp_tab(url, profile=profile, workspace=workspace) as page:
        yield page
