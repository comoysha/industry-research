"""核心数据结构与证据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
from typing import Any, Literal

SourceStatus = Literal["ok", "degraded", "skipped", "disabled"]
ResearchMode = Literal["company", "industry"]

VALID_SOURCE_STATUSES: frozenset[str] = frozenset({"ok", "degraded", "skipped", "disabled"})
VALID_MODES: frozenset[str] = frozenset({"company", "industry"})


def _today_iso() -> str:
    return dt.date.today().isoformat()


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_str_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


@dataclass
class SourceResult:
    """单个采集插件的标准返回结果（软降级契约）。"""

    source: str
    status: SourceStatus
    data: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    calls_made: int = 0
    warnings: list[str] = field(default_factory=list)
    fetched_at: str = field(default_factory=_today_iso)

    def __post_init__(self) -> None:
        if self.status not in VALID_SOURCE_STATUSES:
            raise ValueError(f"非法数据源状态: {self.status!r}")
        if self.calls_made < 0:
            raise ValueError("calls_made 不能为负数")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "data": self.data,
            "items": self.items,
            "reason": self.reason,
            "calls_made": self.calls_made,
            "warnings": list(self.warnings),
            "fetched_at": self.fetched_at,
        }


@dataclass
class RoleInfo:
    """招聘岗位详情结构（兼容 BOSS current_task.json 字段）。"""

    job_title: str = ""
    jd_text: str = ""
    header_salary: str = ""
    location: str = ""
    work_address: str = ""
    boss_name: str = ""
    boss_title: str = ""
    boss_active: str = ""
    job_meta: str = ""
    header_name: str = ""
    header_meta: str = ""
    job_tags: list[str] = field(default_factory=list)
    job_id: str = ""
    job_url: str = ""
    job_href: str = ""
    page_excerpt: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RoleInfo:
        return cls(
            job_title=_as_str(raw.get("job_title")),
            jd_text=_as_str(raw.get("jd_text")),
            header_salary=_as_str(raw.get("header_salary")),
            location=_as_str(raw.get("location")),
            work_address=_as_str(raw.get("work_address")),
            boss_name=_as_str(raw.get("boss_name")),
            boss_title=_as_str(raw.get("boss_title")),
            boss_active=_as_str(raw.get("boss_active")),
            job_meta=_as_str(raw.get("job_meta")),
            header_name=_as_str(raw.get("header_name")),
            header_meta=_as_str(raw.get("header_meta")),
            job_tags=_as_str_list(raw.get("job_tags")),
            job_id=_as_str(raw.get("job_id")),
            job_url=_as_str(raw.get("job_url")),
            job_href=_as_str(raw.get("job_href")),
            page_excerpt=_as_str(raw.get("page_excerpt")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_title": self.job_title,
            "jd_text": self.jd_text[:5000],
            "header_salary": self.header_salary,
            "location": self.location,
            "work_address": self.work_address,
            "boss_name": self.boss_name,
            "boss_title": self.boss_title,
            "boss_active": self.boss_active,
            "job_meta": self.job_meta,
            "header_name": self.header_name,
            "header_meta": self.header_meta,
            "job_tags": list(self.job_tags),
            "job_id": self.job_id,
            "job_url": self.job_url,
            "job_href": self.job_href,
            "page_excerpt": self.page_excerpt[:2500],
        }


@dataclass
class ResearchSubject:
    """研究对象（支持 company 背调与 industry 赛道研究双模式）。"""

    company_short_name: str = ""
    company_full_name: str = ""
    brand_id: str = ""
    company_tags: list[str] = field(default_factory=list)
    business_info: str = ""
    sider_company: str = ""
    work_address: str = ""
    boss_active: str = ""
    roles: list[RoleInfo] = field(default_factory=list)
    other_jobs: list[dict[str, Any]] = field(default_factory=list)
    company_profile_text: str = ""
    topic: str = ""
    mode: ResearchMode = "company"

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"非法研究模式: {self.mode!r}")

    @property
    def display_name(self) -> str:
        if self.mode == "industry" and self.topic:
            return self.topic
        return self.company_short_name or self.company_full_name or self.topic or "未命名对象"

    @classmethod
    def from_task_dict(cls, task: dict[str, Any], mode: ResearchMode = "company") -> ResearchSubject:
        raw_roles = task.get("roles") or []
        roles = [RoleInfo.from_dict(r) for r in raw_roles if isinstance(r, dict)]
        raw_other_jobs = task.get("other_jobs") or []
        other_jobs = [dict(item) for item in raw_other_jobs if isinstance(item, dict)]
        work_address = _as_str(task.get("work_address"))
        if not work_address and roles:
            work_address = roles[0].work_address
        boss_active = _as_str(task.get("boss_active"))
        if not boss_active and roles:
            boss_active = roles[0].boss_active
        return cls(
            company_short_name=_as_str(task.get("company_short_name")),
            company_full_name=_as_str(task.get("company_full_name")),
            brand_id=_as_str(task.get("brand_id")),
            company_tags=_as_str_list(task.get("company_tags")),
            business_info=_as_str(task.get("business_info")),
            sider_company=_as_str(task.get("sider_company")),
            work_address=work_address,
            boss_active=boss_active,
            roles=roles,
            other_jobs=other_jobs,
            company_profile_text=_as_str(task.get("company_profile_text")),
            topic=_as_str(task.get("topic")),
            mode=mode,
        )

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "topic": self.topic,
            "company_short_name": self.company_short_name,
            "company_full_name": self.company_full_name,
            "brand_id": self.brand_id,
            "company_tags": list(self.company_tags),
            "business_info": self.business_info,
            "sider_company": self.sider_company,
            "work_address": self.work_address,
            "boss_active": self.boss_active,
            "roles": [role.to_dict() for role in self.roles[:5]],
            "other_jobs": list(self.other_jobs[:20]),
            "company_profile_text": self.company_profile_text[:5000],
        }


@dataclass
class EvidenceBundle:
    """汇总全部采集结果、行业提升标记与社媒直达链接的证据包。"""

    subject: ResearchSubject
    sources: list[SourceResult] = field(default_factory=list)
    social_links: dict[str, str] = field(default_factory=dict)
    industry_elevated: bool = False
    industry_keywords: list[str] = field(default_factory=list)
    checked_date: str = field(default_factory=_today_iso)

    def get_source(self, name: str) -> SourceResult | None:
        for src in self.sources:
            if src.source == name:
                return src
        return None

    def sources_status_map(self) -> dict[str, dict[str, Any]]:
        return {
            src.source: {
                "status": src.status,
                "reason": src.reason,
                "calls_made": src.calls_made,
                "warnings": list(src.warnings),
                "item_count": len(src.items),
            }
            for src in self.sources
        }

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "checked_date": self.checked_date,
            "mode": self.subject.mode,
            "industry_elevated": self.industry_elevated,
            "industry_keywords": list(self.industry_keywords),
            "subject": self.subject.to_prompt_dict(),
            "sources": [src.to_dict() for src in self.sources],
            "social_links": dict(self.social_links),
        }
