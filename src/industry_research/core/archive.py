"""报告原子归档：同目录临时文件 + fsync + os.link 绝不覆写 + SHA-256 回读校验。"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
from pathlib import Path
import re
import tempfile

from .contracts import ResearchSubject

ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_filename(value: str, max_len: int = 60) -> str:
    """清理文件名非法字符，防止路径穿越与空白名。"""
    cleaned = ILLEGAL_FILENAME_CHARS_RE.sub("_", str(value or "")).strip(". ")
    cleaned = cleaned.replace("..", "_")
    return cleaned[:max_len].strip(". ") or "未标注"


def normalize_output_name(output_name: str) -> str:
    """规范化显式 output_name：仅取文件名部分、净化非法字符并确保 .md 后缀。"""
    raw = str(output_name or "").strip()
    if not raw:
        raise ValueError("output_name 不能为空")
    leaf = raw.replace("\\", "/").split("/")[-1]
    if leaf.lower().endswith(".md"):
        stem = sanitize_filename(leaf[:-3], max_len=120)
    else:
        stem = sanitize_filename(leaf, max_len=120)
    return f"{stem}.md"


def build_default_filename_stem(subject: ResearchSubject, checked_date: str | None = None) -> str:
    """生成默认报告文件名主干（不含 .md 后缀）。"""
    date_part = checked_date or dt.date.today().isoformat()
    if subject.mode == "industry":
        topic_part = sanitize_filename(subject.topic or "行业研究")
        return f"{date_part}_行业研究_{topic_part}"
    company_part = sanitize_filename(subject.company_short_name or subject.company_full_name or "公司背调")
    role_title = subject.roles[0].job_title if subject.roles else "岗位"
    role_part = sanitize_filename(role_title)
    return f"{date_part}_{company_part}_{role_part}"


def _atomic_write_no_overwrite(target: Path, content: bytes) -> None:
    """通过同目录临时文件 + fsync + os.link 原子落盘，目标已存在时抛 FileExistsError。"""
    archive_dir = target.parent
    tmp_path = ""
    with tempfile.NamedTemporaryFile(dir=archive_dir, delete=False) as tmp:
        tmp_path = tmp.name
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.link(tmp_path, target)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass

    readback = target.read_bytes()
    if readback != content or hashlib.sha256(readback).hexdigest() != hashlib.sha256(content).hexdigest():
        raise RuntimeError("归档回读 SHA-256 校验失败")

    dir_fd = os.open(archive_dir, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def archive_report(
    content: str,
    archive_dir: Path | str,
    *,
    output_name: str | None = None,
    default_stem: str = "report",
) -> tuple[Path, str]:
    """原子归档报告，返回 (落盘路径, sha256)。

    - 显式传入 output_name 且目标已存在时，直接抛出 FileExistsError，绝不覆写。
    - 未传 output_name 时，允许自动追加 _2 ~ _99 后缀避免覆盖历史报告。
    """
    folder = Path(archive_dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    raw_bytes = (content.rstrip("\n") + "\n").encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()

    if output_name is not None:
        safe_name = normalize_output_name(output_name)
        target = folder / safe_name
        if target.parent.resolve() != folder.resolve():
            raise ValueError("非法归档文件名")
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"目标报告已存在，拒绝覆盖: {target.name}")
        _atomic_write_no_overwrite(target, raw_bytes)
        return target, digest

    stem = sanitize_filename(default_stem, max_len=120)
    for index in range(1, 100):
        candidate_name = f"{stem}.md" if index == 1 else f"{stem}_{index}.md"
        target = folder / candidate_name
        if target.exists() or target.is_symlink():
            continue
        try:
            _atomic_write_no_overwrite(target, raw_bytes)
            return target, digest
        except FileExistsError:
            continue
    raise FileExistsError("归档文件名后缀 _2.._99 已耗尽")
