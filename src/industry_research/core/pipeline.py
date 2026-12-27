"""双模式（company / industry）研究流水线编排引擎。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from ..plugins.base import CollectorPlugin, safe_collect
from ..plugins.boss import BossCompanyPlugin
from ..plugins.qcc import QccPlugin
from ..plugins.social import SocialMediaPlugin, build_social_search_links
from ..plugins.web_search import (
    WebSearchPlugin,
    extract_industry_keywords,
    is_company_info_scarce,
)
from .archive import archive_report, build_default_filename_stem
from .contracts import EvidenceBundle, ResearchSubject, SourceResult
from .llm import ModelRunner, generate_text
from .methodology import MethodologyBundle, load_methodology
from .prompt import build_prompt, build_social_links
from .validator import ensure_social_links_section, measure_section_ratio, validate_report


class ResearchPipeline:
    """编排采集插件、行业稀缺补查、推理生成、校验与原子归档。"""

    def __init__(
        self,
        *,
        methodology: MethodologyBundle | None = None,
        qcc_plugin: CollectorPlugin | None = None,
        web_search_plugin: WebSearchPlugin | None = None,
        boss_plugin: CollectorPlugin | None = None,
        social_plugin: CollectorPlugin | None = None,
        skip_boss: bool = False,
        skip_social: bool = False,
        extra_plugins: Sequence[CollectorPlugin] = (),
        llm_runner: ModelRunner | None = None,
        archive_dir: Path | str | None = None,
    ) -> None:
        self.methodology = methodology or load_methodology()
        self.qcc_plugin = qcc_plugin if qcc_plugin is not None else QccPlugin()
        self.web_search_plugin = web_search_plugin if web_search_plugin is not None else WebSearchPlugin()
        self.boss_plugin = boss_plugin
        self.social_plugin = social_plugin
        self.skip_boss = bool(skip_boss)
        self.skip_social = bool(skip_social)
        self.extra_plugins = list(extra_plugins)
        self.llm_runner = llm_runner
        self.archive_dir = Path(archive_dir) if archive_dir is not None else None

    def _safe_search_industry(self, keywords: list[str]) -> SourceResult:
        try:
            return self.web_search_plugin.search_industry(keywords)
        except Exception as exc:  # noqa: BLE001 — 软降级保护
            return SourceResult(
                source="industry_search",
                status="degraded",
                data={"keywords": keywords},
                reason=f"exception:{type(exc).__name__}",
            )

    def collect_evidence(
        self,
        subject: ResearchSubject,
        *,
        legal_person: str = "",
        skip_boss: bool | None = None,
        skip_social: bool | None = None,
    ) -> EvidenceBundle:
        """按研究模式采集全部证据并执行行业稀缺补查判定。"""
        effective_subject = replace(subject)
        bundle = EvidenceBundle(subject=effective_subject)

        if effective_subject.mode == "industry":
            keywords = extract_industry_keywords(effective_subject)
            bundle.industry_keywords = keywords
            bundle.industry_elevated = True
            bundle.sources.append(self._safe_search_industry(keywords))
            for plugin in self.extra_plugins:
                bundle.sources.append(safe_collect(plugin, effective_subject))
            return bundle

        # 公司背调模式：qcc + web_search + boss + social
        qcc_result = safe_collect(self.qcc_plugin, effective_subject)
        bundle.sources.append(qcc_result)

        if isinstance(self.web_search_plugin, WebSearchPlugin) and legal_person:
            try:
                web_result = self.web_search_plugin.collect(effective_subject, legal_person=legal_person)
            except Exception as exc:  # noqa: BLE001 — 软降级保护
                web_result = SourceResult(
                    source=self.web_search_plugin.name,
                    status="degraded",
                    reason=f"exception:{type(exc).__name__}",
                )
        else:
            web_result = safe_collect(self.web_search_plugin, effective_subject)
        bundle.sources.append(web_result)

        do_skip_boss = self.skip_boss if skip_boss is None else bool(skip_boss)
        if do_skip_boss:
            boss_result = SourceResult(source="boss", status="skipped", reason="skip_boss")
        else:
            plugin = self.boss_plugin if self.boss_plugin is not None else BossCompanyPlugin()
            boss_result = safe_collect(plugin, effective_subject)
            if boss_result.status == "ok":
                if not effective_subject.company_profile_text and boss_result.data.get("company_profile_text"):
                    effective_subject.company_profile_text = str(boss_result.data["company_profile_text"])
                if not effective_subject.other_jobs and boss_result.data.get("other_jobs"):
                    effective_subject.other_jobs = list(boss_result.data["other_jobs"])
        bundle.sources.append(boss_result)

        do_skip_social = self.skip_social if skip_social is None else bool(skip_social)
        if do_skip_social:
            keyword = (
                effective_subject.company_short_name
                or effective_subject.company_full_name
                or effective_subject.topic
            ).strip()
            social_result = SourceResult(
                source="social",
                status="skipped",
                reason="skip_social",
                data={"search_links": build_social_search_links(keyword) if keyword else {}, "platforms": {}},
            )
        else:
            plugin = self.social_plugin if self.social_plugin is not None else SocialMediaPlugin()
            social_result = safe_collect(plugin, effective_subject)
        bundle.sources.append(social_result)

        for plugin in self.extra_plugins:
            bundle.sources.append(safe_collect(plugin, effective_subject))

        # 公开信息稀缺时自动补查行业/赛道并升为正文主角
        if is_company_info_scarce(web_result.items, effective_subject):
            keywords = extract_industry_keywords(effective_subject)
            bundle.industry_keywords = keywords
            bundle.industry_elevated = True
            bundle.sources.append(self._safe_search_industry(keywords))

        bundle.social_links = build_social_links(effective_subject, self.methodology.social_platforms())
        return bundle

    def run(
        self,
        subject: ResearchSubject,
        *,
        output_name: str | None = None,
        legal_person: str = "",
        archive_dir: Path | str | None = None,
        write_archive: bool = True,
        skip_boss: bool | None = None,
        skip_social: bool | None = None,
    ) -> dict[str, Any]:
        """执行完整研究流水线，返回结构化摘要。"""
        bundle = self.collect_evidence(
            subject,
            legal_person=legal_person,
            skip_boss=skip_boss,
            skip_social=skip_social,
        )
        prompt = build_prompt(bundle, self.methodology)
        report = generate_text(prompt, runner=self.llm_runner)

        if subject.mode == "company":
            report = ensure_social_links_section(
                report,
                bundle.social_links,
                self.methodology.social_platforms(),
                heading=self.methodology.social_links_heading(),
            )

        validate_report(report, subject.mode, self.methodology)

        qcc_source = bundle.get_source("qcc")
        qcc_calls = qcc_source.calls_made if qcc_source else 0
        registry_ratio = (
            measure_section_ratio(report, self.methodology.registry_heading())
            if subject.mode == "company"
            else 0.0
        )

        output_path: str | None = None
        digest = ""
        if write_archive:
            target_dir = Path(archive_dir) if archive_dir is not None else self.archive_dir
            if target_dir is None:
                raise ValueError("启用归档时必须提供 archive_dir")
            default_stem = build_default_filename_stem(subject, checked_date=bundle.checked_date)
            path, digest = archive_report(
                report,
                target_dir,
                output_name=output_name,
                default_stem=default_stem,
            )
            output_path = str(path)

        return {
            "mode": subject.mode,
            "subject": subject.display_name,
            "output_path": output_path,
            "digest": digest,
            "qcc_calls": qcc_calls,
            "industry_elevated": bundle.industry_elevated,
            "industry_keywords": list(bundle.industry_keywords),
            "sources_status": bundle.sources_status_map(),
            "social_links": dict(bundle.social_links),
            "registry_ratio": registry_ratio,
            "report": report,
        }
