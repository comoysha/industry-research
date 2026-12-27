"""安全可回滚的本机部署器：备份上限 5 份、独立运行态、plistlib、日志轮转与一键回滚。"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from .plugins.qcc import NoRedirect

LAUNCHD_LABEL = "local.industry-research"
DEFAULT_PORT = 53889
BACKUP_KEEP_LIMIT = 5
MAX_SERVICE_LOG_BYTES = 10 * 1024 * 1024  # 10 MB

PROTECTED_STATE_FILES: tuple[str, ...] = (
    "jobs.sqlite",
    "orca-browser.json",
    "authorized-notification-channel",
    "quick-shot-routes.before.json",
)
RUNTIME_COPY_ITEMS: tuple[str, ...] = (
    "src",
    "methodology",
    "pyproject.toml",
    "uv.lock",
    "README.md",
)

LaunchctlRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
HealthChecker = Callable[[str], bool]
UvRunner = Callable[[Path], None]


def default_repo_root() -> Path:
    """解析当前仓库根目录（src/industry_research/deploy.py -> parents[2]）。"""
    return Path(__file__).resolve().parents[2]


def _resolve_paths(home: Path | None, port: int) -> dict[str, Any]:
    base_home = (home if home is not None else Path.home()).expanduser().resolve()
    share_dir = base_home / ".local/share/industry-research"
    state_dir = base_home / ".local/state/industry-research"
    backups_dir = state_dir / "backups"
    plist_path = base_home / "Library/LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    service_log = state_dir / "service.log"
    service_log_rotated = state_dir / "service.log.1"
    quick_shot_config = base_home / ".config/quick-shot/webhooks.json"
    return {
        "home": base_home,
        "share_dir": share_dir,
        "state_dir": state_dir,
        "backups_dir": backups_dir,
        "plist_path": plist_path,
        "service_log": service_log,
        "service_log_rotated": service_log_rotated,
        "quick_shot_config": quick_shot_config,
        "tick_url": f"http://127.0.0.1:{port}/tick",
        "shot_url": f"http://127.0.0.1:{port}/shot",
        "health_url": f"http://127.0.0.1:{port}/healthz",
    }


def render_precheck_script(tick_url: str) -> str:
    """生成兼容旧路径与 Orca 定时任务的静默 precheck 脚本（始终 exit 1、全流为空）。"""
    return (
        "#!/bin/sh\n"
        "# The clock must never wake a conversation. Keep all streams empty.\n"
        f"if ! /usr/bin/curl --silent --fail --max-time 2 --request POST --data '' {tick_url} >/dev/null 2>&1; then\n"
        "    /usr/bin/logger -t industry-research 'local precheck delivery failed' >/dev/null 2>&1\n"
        "fi\n"
        "exit 1\n"
    )


def build_plist_payload(share_dir: Path, service_log: Path) -> dict[str, Any]:
    """构造 LaunchAgent plist 字典（仅通过标准库 plistlib 序列化）。"""
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [str(share_dir / ".venv/bin/industry-research"), "serve"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(service_log),
        "StandardErrorPath": str(service_log),
    }


def _atomic_write_bytes(target: Path, data: bytes, *, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ""
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        tmp_path = tmp.name
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _ignore_python_cache(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name == "__pycache__" or name.endswith(".pyc")}


def _default_launchctl_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False, timeout=30)


def _default_health_checker(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=2.0) as resp:
            if resp.status != 200:
                return False
            payload = json.loads(resp.read(4096).decode("utf-8"))
            return isinstance(payload, dict) and payload.get("ok") is True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _default_uv_runner(target_dir: Path) -> None:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("未找到 uv 可执行文件，无法在目标目录构建独立 .venv")
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    lock_file = target_dir / "uv.lock"
    cmd = [uv_bin, "sync", "--no-dev"]
    if lock_file.is_file():
        cmd.append("--locked")
    result = subprocess.run(
        cmd,
        cwd=str(target_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-400:]
        raise RuntimeError(f"uv sync 失败 (exit={result.returncode}): {detail}")


def _next_backup_name(backups_dir: Path, now_dt: dt.datetime) -> str:
    base = now_dt.strftime("%Y%m%d-%H%M%S")
    candidate = base
    seq = 1
    while (backups_dir / candidate).exists():
        candidate = f"{base}-{seq:02d}"
        seq += 1
    return candidate


def list_backups(backups_dir: Path) -> list[str]:
    """按时间名升序列出可用备份目录名。"""
    if not backups_dir.is_dir():
        return []
    items = [
        entry.name
        for entry in backups_dir.iterdir()
        if entry.is_dir() and not entry.is_symlink() and (entry / "manifest.json").is_file()
    ]
    return sorted(items)


def prune_backups(backups_dir: Path, keep: int = BACKUP_KEEP_LIMIT) -> list[str]:
    """仅保留最新 keep 份备份，删除更旧备份并返回被删除的名称列表。"""
    if keep < 1:
        raise ValueError("备份保留上限必须 >= 1")
    names = list_backups(backups_dir)
    if len(names) <= keep:
        return []
    removed: list[str] = []
    for name in names[:-keep]:
        shutil.rmtree(backups_dir / name)
        removed.append(name)
    return removed


def create_backup(
    *,
    share_dir: Path,
    plist_path: Path,
    backups_dir: Path,
    repo_root: Path | None = None,
    now_dt: dt.datetime | None = None,
    keep: int = BACKUP_KEEP_LIMIT,
) -> tuple[str | None, list[str]]:
    """若目标运行态或 plist 已存在，创建快照备份并执行上限裁剪。"""
    has_share = share_dir.exists()
    has_plist = plist_path.exists()
    if not has_share and not has_plist:
        return None, []

    backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = now_dt or dt.datetime.now()
    name = _next_backup_name(backups_dir, current)
    target = backups_dir / name
    target.mkdir(mode=0o700, parents=True, exist_ok=False)

    if has_share:
        shutil.copytree(share_dir, target / "share", symlinks=True)
    if has_plist:
        shutil.copy2(plist_path, target / plist_path.name)

    manifest = {
        "backup_name": name,
        "created_at": current.isoformat(timespec="seconds"),
        "label": LAUNCHD_LABEL,
        "has_share": has_share,
        "has_plist": has_plist,
        "repo_root": str(repo_root) if repo_root is not None else "",
        "protected_state_files": list(PROTECTED_STATE_FILES),
    }
    _atomic_write_bytes(
        target / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    pruned = prune_backups(backups_dir, keep=keep)
    return name, pruned


def rotate_service_log(service_log: Path, rotated_log: Path, *, max_bytes: int = MAX_SERVICE_LOG_BYTES) -> bool:
    """若 service.log 超过 max_bytes，轮转为单份 service.log.1 防止无限膨胀。"""
    if not service_log.is_file() or service_log.is_symlink():
        return False
    if service_log.stat().st_size <= max_bytes:
        return False
    os.replace(service_log, rotated_log)
    return True


def ensure_quick_shot_route(config_path: Path, shot_url: str) -> bool:
    """确保 ~/.config/quick-shot/webhooks.json 的 BOSS直聘 路由指向本机监听而不动其他分类。"""
    if config_path.is_file():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"quick-shot 配置解析失败: {config_path}") from exc
        if not isinstance(raw, dict):
            raise RuntimeError(f"quick-shot 配置顶层不是对象: {config_path}")
    else:
        raw = {}

    routes = raw.get("routes")
    if not isinstance(routes, dict):
        routes = {}
        raw["routes"] = routes

    existing = routes.get("BOSS直聘")
    if isinstance(existing, dict):
        if existing.get("url") == shot_url and existing.get("enabled", True) is True:
            return False
        updated = dict(existing)
        updated["url"] = shot_url
        updated["enabled"] = True
    else:
        updated = {"url": shot_url, "enabled": True}

    routes["BOSS直聘"] = updated
    _atomic_write_bytes(
        config_path,
        (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    return True


def _copy_runtime_sources(repo_root: Path, destination: Path, tick_url: str) -> None:
    for item in RUNTIME_COPY_ITEMS:
        src_path = repo_root / item
        if not src_path.exists():
            continue
        dst_path = destination / item
        if src_path.is_dir():
            shutil.copytree(src_path, dst_path, ignore=_ignore_python_cache, symlinks=False)
        else:
            shutil.copy2(src_path, dst_path)

    precheck_path = destination / "precheck"
    _atomic_write_bytes(precheck_path, render_precheck_script(tick_url).encode("utf-8"), mode=0o755)


def _swap_directory(staging_dir: Path, target_dir: Path) -> None:
    """用临时备份移出旧目录并原子替换 target_dir，失败时尽量恢复原目录。"""
    old_dir: Path | None = None
    if target_dir.exists() or target_dir.is_symlink():
        old_dir = target_dir.parent / f".{target_dir.name}.old-{os.getpid()}-{time.time_ns()}"
        os.replace(target_dir, old_dir)
    try:
        os.replace(staging_dir, target_dir)
    except Exception:
        if old_dir is not None and old_dir.exists() and not target_dir.exists():
            os.replace(old_dir, target_dir)
        raise
    if old_dir is not None and old_dir.exists():
        if old_dir.is_dir() and not old_dir.is_symlink():
            shutil.rmtree(old_dir)
        else:
            old_dir.unlink()


def _restart_launch_agent(
    plist_path: Path,
    launchctl_runner: LaunchctlRunner,
    *,
    load_new: bool = True,
) -> list[list[str]]:
    domain = f"gui/{os.getuid()}"
    commands: list[list[str]] = []

    bootout_cmd = ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"]
    commands.append(bootout_cmd)
    launchctl_runner(bootout_cmd)

    if load_new and plist_path.is_file():
        bootstrap_cmd = ["launchctl", "bootstrap", domain, str(plist_path)]
        commands.append(bootstrap_cmd)
        result = launchctl_runner(bootstrap_cmd)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                f"launchctl bootstrap 失败 (exit={result.returncode}): {detail}。"
                "可执行 `industry-research deploy --rollback` 回滚。"
            )
    return commands


def _poll_health(
    url: str,
    health_checker: HealthChecker,
    *,
    timeout: float,
    interval: float,
    backup_name: str | None,
) -> bool:
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        if health_checker(url):
            return True
        if time.monotonic() >= deadline:
            rollback_cmd = (
                f"industry-research deploy --rollback --backup {backup_name}"
                if backup_name
                else "industry-research deploy --rollback"
            )
            raise RuntimeError(f"健康检查超时（{url} 未返回 200 ok），请执行回滚：{rollback_cmd}")
        time.sleep(max(interval, 0.01))


def _resolve_backup_dir(backups_dir: Path, backup_name: str | None) -> Path:
    if backup_name is not None:
        cleaned = backup_name.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(f"非法备份名称: {backup_name!r}")
        target = backups_dir / cleaned
        if not target.is_dir() or not (target / "manifest.json").is_file():
            raise FileNotFoundError(f"未找到指定备份: {cleaned}")
        return target

    names = list_backups(backups_dir)
    if not names:
        raise FileNotFoundError(f"备份目录为空，无法回滚: {backups_dir}")
    return backups_dir / names[-1]


def deploy(
    *,
    home: Path | None = None,
    repo_root: Path | None = None,
    launchctl_runner: LaunchctlRunner | None = None,
    health_checker: HealthChecker | None = None,
    uv_runner: UvRunner | None = None,
    now_dt: dt.datetime | None = None,
    port: int = DEFAULT_PORT,
    dry_run: bool = False,
    health_timeout: float = 15.0,
    poll_interval: float = 0.25,
    backup_keep: int = BACKUP_KEEP_LIMIT,
) -> dict[str, Any]:
    """备份现网并安装独立运行态、生成静默 precheck、更新 plist、轮转日志并验证 /healthz。"""
    source_root = (repo_root if repo_root is not None else default_repo_root()).expanduser().resolve()
    paths = _resolve_paths(home, port)
    share_dir: Path = paths["share_dir"]
    state_dir: Path = paths["state_dir"]
    backups_dir: Path = paths["backups_dir"]
    plist_path: Path = paths["plist_path"]
    service_log: Path = paths["service_log"]
    service_log_rotated: Path = paths["service_log_rotated"]
    quick_shot_config: Path = paths["quick_shot_config"]
    tick_url: str = paths["tick_url"]
    shot_url: str = paths["shot_url"]
    health_url: str = paths["health_url"]

    will_backup = share_dir.exists() or plist_path.exists()
    will_rotate = (
        service_log.is_file()
        and not service_log.is_symlink()
        and service_log.stat().st_size > MAX_SERVICE_LOG_BYTES
    )
    plan: dict[str, Any] = {
        "ok": True,
        "action": "deploy",
        "dry_run": dry_run,
        "repo_root": str(source_root),
        "share_dir": str(share_dir),
        "state_dir": str(state_dir),
        "backups_dir": str(backups_dir),
        "plist_path": str(plist_path),
        "health_url": health_url,
        "backup_keep_limit": backup_keep,
        "will_backup": will_backup,
        "will_rotate_log": will_rotate,
        "protected_state_files": list(PROTECTED_STATE_FILES),
    }
    if dry_run:
        return plan

    for required in ("src", "methodology", "pyproject.toml"):
        if not (source_root / required).exists():
            raise FileNotFoundError(f"仓库根目录缺少部署必需项 {required}: {source_root}")

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup_name, pruned = create_backup(
        share_dir=share_dir,
        plist_path=plist_path,
        backups_dir=backups_dir,
        repo_root=source_root,
        now_dt=now_dt,
        keep=backup_keep,
    )

    share_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = share_dir.parent / f".{share_dir.name}.staging-{os.getpid()}-{time.time_ns()}"
    staging_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        _copy_runtime_sources(source_root, staging_dir, tick_url)
        _swap_directory(staging_dir, share_dir)
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    runner_uv = uv_runner or _default_uv_runner
    runner_uv(share_dir)

    rotated = rotate_service_log(service_log, service_log_rotated)
    quick_shot_updated = ensure_quick_shot_route(quick_shot_config, shot_url)

    plist_bytes = plistlib.dumps(build_plist_payload(share_dir, service_log), sort_keys=True)
    _atomic_write_bytes(plist_path, plist_bytes, mode=0o644)

    runner_launchctl = launchctl_runner or _default_launchctl_runner
    launchctl_cmds = _restart_launch_agent(plist_path, runner_launchctl, load_new=True)

    checker = health_checker or _default_health_checker
    _poll_health(
        health_url,
        checker,
        timeout=health_timeout,
        interval=poll_interval,
        backup_name=backup_name,
    )

    plan.update(
        {
            "backup_name": backup_name,
            "pruned_backups": pruned,
            "log_rotated": rotated,
            "quick_shot_updated": quick_shot_updated,
            "launchctl_commands": launchctl_cmds,
            "healthy": True,
        }
    )
    return plan


def rollback(
    *,
    home: Path | None = None,
    backup_name: str | None = None,
    launchctl_runner: LaunchctlRunner | None = None,
    health_checker: HealthChecker | None = None,
    port: int = DEFAULT_PORT,
    dry_run: bool = False,
    health_timeout: float = 15.0,
    poll_interval: float = 0.25,
) -> dict[str, Any]:
    """一键无损回滚运行态目录与 plist，严禁触碰 jobs.sqlite 与历史报告目录。"""
    paths = _resolve_paths(home, port)
    share_dir: Path = paths["share_dir"]
    state_dir: Path = paths["state_dir"]
    backups_dir: Path = paths["backups_dir"]
    plist_path: Path = paths["plist_path"]
    health_url: str = paths["health_url"]

    backup_dir = _resolve_backup_dir(backups_dir, backup_name)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError(f"备份 manifest.json 非法: {backup_dir}")

    result: dict[str, Any] = {
        "ok": True,
        "action": "rollback",
        "dry_run": dry_run,
        "backup_name": backup_dir.name,
        "backup_dir": str(backup_dir),
        "share_dir": str(share_dir),
        "state_dir": str(state_dir),
        "plist_path": str(plist_path),
        "has_share": bool(manifest.get("has_share")),
        "has_plist": bool(manifest.get("has_plist")),
        "protected_state_files": list(PROTECTED_STATE_FILES),
    }
    if dry_run:
        return result

    backup_share = backup_dir / "share"
    if backup_share.exists():
        share_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = share_dir.parent / f".{share_dir.name}.restore-{os.getpid()}-{time.time_ns()}"
        shutil.copytree(backup_share, staging_dir, symlinks=True)
        try:
            _swap_directory(staging_dir, share_dir)
        except Exception:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise
    elif manifest.get("has_share") is False and share_dir.exists():
        shutil.rmtree(share_dir)

    backup_plist = backup_dir / plist_path.name
    if backup_plist.is_file():
        _atomic_write_bytes(plist_path, backup_plist.read_bytes(), mode=0o644)
    elif manifest.get("has_plist") is False and plist_path.exists():
        plist_path.unlink()

    runner_launchctl = launchctl_runner or _default_launchctl_runner
    launchctl_cmds = _restart_launch_agent(plist_path, runner_launchctl, load_new=plist_path.is_file())
    result["launchctl_commands"] = launchctl_cmds

    if health_checker is not None:
        _poll_health(
            health_url,
            health_checker,
            timeout=health_timeout,
            interval=poll_interval,
            backup_name=backup_dir.name,
        )
        result["healthy"] = True

    return result
