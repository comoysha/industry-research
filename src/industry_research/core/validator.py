"""报告结构校验、禁语拦截、社媒直达链接幂等补齐与工商篇幅占比测算。"""

from __future__ import annotations

import re

from .methodology import MethodologyBundle

HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)


def extract_headings(markdown: str) -> list[str]:
    """提取报告中的全部二级标题文本。"""
    return [match.group(1).strip() for match in HEADING_RE.finditer(markdown or "")]


def find_forbidden_matches(markdown: str, patterns: list[str]) -> list[str]:
    """查找报告中命中的禁用保守套话正则。"""
    hits: list[str] = []
    for pattern in patterns:
        if re.search(pattern, markdown or ""):
            hits.append(pattern)
    return hits


def validate_report(markdown: str, mode: str, methodology: MethodologyBundle) -> list[str]:
    """严格校验必填二级标题与禁用套话，不合规直接抛出 ValueError。"""
    text = (markdown or "").strip()
    if not text:
        raise ValueError("报告内容为空")

    required = methodology.required_headings(mode)
    present = extract_headings(text)
    missing = [title for title in required if title not in present]
    if missing:
        raise ValueError(f"报告缺少必填二级标题: {missing}")

    forbidden_hits = find_forbidden_matches(text, methodology.forbidden_patterns())
    if forbidden_hits:
        raise ValueError(f"报告命中禁用套话: {forbidden_hits}")

    return present


def ensure_social_links_section(
    markdown: str,
    social_links: dict[str, str],
    platforms: dict[str, dict[str, str]],
    heading: str = "证据来源与社媒直达",
) -> str:
    """幂等补齐 4 平台直达搜索链接，避免模型遗漏或重复追加。"""
    if not social_links:
        return markdown
    missing_lines: list[str] = []
    for key, url in social_links.items():
        if not url or url in markdown:
            continue
        label = platforms.get(key, {}).get("label", key)
        missing_lines.append(f"- {label}（{key}）搜索直达：{url}")

    if not missing_lines:
        return markdown

    block = "\n".join(["### 社媒直达搜索链接", *missing_lines])
    pattern = re.compile(rf"(^##\s+{re.escape(heading)}\s*$)", re.M)
    match = pattern.search(markdown)
    if not match:
        return markdown.rstrip() + f"\n\n## {heading}\n\n{block}\n"

    # 找到该节末尾（下一个 ## 之前或文末）
    next_heading = re.search(r"^##\s+", markdown[match.end() :], re.M)
    if next_heading:
        insert_pos = match.end() + next_heading.start()
        return markdown[:insert_pos].rstrip() + f"\n\n{block}\n\n" + markdown[insert_pos:]
    return markdown.rstrip() + f"\n\n{block}\n"


def measure_section_ratio(markdown: str, heading: str) -> float:
    """计算指定二级标题正文占整篇报告去空白字符数的比例。"""
    text = markdown or ""
    total_chars = len(re.sub(r"\s+", "", text))
    if total_chars == 0:
        return 0.0
    pattern = re.compile(rf"^##\s+{re.escape(heading)}\s*$", re.M)
    match = pattern.search(text)
    if not match:
        return 0.0
    start = match.end()
    next_heading = re.search(r"^##\s+", text[start:], re.M)
    section_body = text[start : start + next_heading.start()] if next_heading else text[start:]
    section_chars = len(re.sub(r"\s+", "", section_body))
    return round(section_chars / total_chars, 4)
