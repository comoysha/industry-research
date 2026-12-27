"""方法论模板与报告 schema 加载器。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any

ENV_METHODOLOGY_DIR = "INDUSTRY_RESEARCH_METHODOLOGY_DIR"
REQUIRED_FILES = (
    "company_due_diligence.md",
    "industry_research.md",
    "report_schema.json",
)
REQUIRED_SOCIAL_PLATFORMS = ("bilibili", "zhihu", "xiaohongshu", "douyin")


@dataclass(frozen=True)
class MethodologyBundle:
    """加载后的完整方法论与报告规范。"""

    root: Path
    candidate_profile: str
    company_guide: str
    industry_guide: str
    schema: dict[str, Any]

    def required_headings(self, mode: str) -> list[str]:
        modes = self.schema.get("modes", {})
        if mode not in modes:
            raise ValueError(f"report_schema.json 缺少模式定义: {mode}")
        headings = modes[mode].get("required_headings")
        if not isinstance(headings, list) or not headings:
            raise ValueError(f"模式 {mode} 缺少有效的 required_headings")
        return [str(h) for h in headings]

    def forbidden_patterns(self) -> list[str]:
        patterns = self.schema.get("forbidden_patterns", [])
        return [str(p) for p in patterns]

    def social_platforms(self) -> dict[str, dict[str, str]]:
        platforms = self.schema.get("social_platforms", {})
        return {str(k): dict(v) for k, v in platforms.items()}

    def qcc_policy(self) -> dict[str, Any]:
        return dict(self.schema.get("qcc_policy", {}))

    def registry_heading(self) -> str:
        return str(self.schema.get("modes", {}).get("company", {}).get("registry_heading", "工商速览与硬伤核验"))

    def max_registry_section_ratio(self) -> float:
        return float(self.schema.get("modes", {}).get("company", {}).get("max_registry_section_ratio", 0.25))

    def social_links_heading(self) -> str:
        return str(self.schema.get("modes", {}).get("company", {}).get("social_links_heading", "证据来源与社媒直达"))


def default_methodology_dir() -> Path:
    """优先读取环境变量，否则解析仓库相对路径下的 methodology/。"""
    env_dir = os.environ.get(ENV_METHODOLOGY_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    # src/industry_research/core/methodology.py -> parents[3] 为仓库根目录
    return Path(__file__).resolve().parents[3] / "methodology"


def validate_methodology(bundle: MethodologyBundle) -> None:
    """校验方法论模板与 report_schema.json 完整性。"""
    if not bundle.company_guide.strip():
        raise ValueError("company_due_diligence.md 不能为空")
    if not bundle.industry_guide.strip():
        raise ValueError("industry_research.md 不能为空")
    if not isinstance(bundle.schema, dict):
        raise ValueError("report_schema.json 必须是 JSON 对象")

    for mode in ("company", "industry"):
        headings = bundle.required_headings(mode)
        if any(not h.strip() for h in headings):
            raise ValueError(f"模式 {mode} 存在空二级标题")

    for pattern in bundle.forbidden_patterns():
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"forbidden_patterns 含非法正则: {pattern}") from exc

    platforms = bundle.social_platforms()
    missing_platforms = [p for p in REQUIRED_SOCIAL_PLATFORMS if p not in platforms]
    if missing_platforms:
        raise ValueError(f"social_platforms 缺少必需平台: {missing_platforms}")
    for key, meta in platforms.items():
        tmpl = meta.get("search_url_template", "")
        if "{query}" not in tmpl or not tmpl.startswith("https://"):
            raise ValueError(f"社媒平台 {key} 缺少合法的 HTTPS search_url_template")

    max_calls = bundle.qcc_policy().get("max_calls", 3)
    if not isinstance(max_calls, int) or not 0 < max_calls <= 3:
        raise ValueError("qcc_policy.max_calls 必须在 1..3 范围内")


def load_methodology(base_dir: Path | str | None = None) -> MethodologyBundle:
    """从指定目录或默认路径加载并校验方法论包。"""
    root = Path(base_dir).expanduser() if base_dir is not None else default_methodology_dir()
    missing = [name for name in REQUIRED_FILES if not (root / name).is_file()]
    if missing:
        raise FileNotFoundError(f"方法论目录缺少必需文件 {missing}: {root}")

    schema_text = (root / "report_schema.json").read_text(encoding="utf-8")
    try:
        schema = json.loads(schema_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"report_schema.json 解析失败: {exc}") from exc

    profile_path = root / "candidate_profile.md"
    bundle = MethodologyBundle(
        root=root,
        candidate_profile=profile_path.read_text(encoding="utf-8").strip() if profile_path.is_file() else "",
        company_guide=(root / "company_due_diligence.md").read_text(encoding="utf-8"),
        industry_guide=(root / "industry_research.md").read_text(encoding="utf-8"),
        schema=schema,
    )
    validate_methodology(bundle)
    return bundle
