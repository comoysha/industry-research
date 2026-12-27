"""BOSS 插件与自包含收藏队列（无动态导入旧脚本，保留全字段并抓取同公司页概况与其他在招岗位）。"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import logging
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from ..browser.orca import (
    DEFAULT_ORCA_CONFIG,
    ORIGIN,
    RISK_JS,
    Browser,
    OrcaBrowserError,
    OrcaCommandError,
    OrcaUnavailableError,
    detect_block,
)
from ..core.contracts import ResearchSubject, SourceResult
from .base import CollectorPlugin

LOG = logging.getLogger(__name__)

DEFAULT_STATE_ROOT = Path.home() / ".local/state/industry-research"
DEFAULT_STATE_PATH = DEFAULT_STATE_ROOT / "boss_favorites_state.json"
DEFAULT_CURRENT_TASK_PATH = DEFAULT_STATE_ROOT / "current_task.json"
DEFAULT_LOCK_PATH = DEFAULT_STATE_ROOT / "boss_favorites.lock"
DEFAULT_LEGACY_STATE_PATH = (
    Path.home() / ".local/state/industry-research/legacy-favorites.json"
)
DEFAULT_ARCHIVE_DIR = Path.home() / ".local/state/industry-research/reports"

LEGACY_IMPORT_KEYS = ("seen_job_ids", "completed", "skipped_archived", "skipped_expired")
CITY_STOP_TOKENS = frozenset(
    {
        "杭州", "杭州市", "浙江", "浙江省", "上海", "上海市", "北京", "北京市",
        "深圳", "深圳市", "广州", "广州市", "苏州", "苏州市", "南京", "南京市",
        "温州", "温州市", "嘉兴", "嘉兴市", "宁波", "宁波市", "天津", "天津市",
        "中国", "公司", "有限公司", "有限责任公司", "科技", "信息", "网络",
    }
)
COMPANY_SUFFIX_RE = re.compile(
    r"(人工智能科技有限公司|网络科技有限公司|智能科技有限公司|信息技术有限公司|信息科技有限公司|"
    r"电子科技有限公司|教育科技有限公司|数字科技有限公司|软件科技有限公司|科技有限公司|"
    r"技术有限公司|计算机科技有限公司|有限责任公司|股份有限公司|集团有限公司|有限公司|"
    r"科技|网络|信息|软件|技术|智能|人工智能|数字)$"
)
BRAND_ID_RE = re.compile(r"^[\w-]+$")
ACTIVE_HOUR_START = 9
ACTIVE_HOUR_END = 22
MAX_COMPANY_JOBS = 20

PRESERVED_TASK_FIELDS = (
    "company_short_name",
    "company_full_name",
    "brand_id",
    "company_tags",
    "business_info",
    "sider_company",
    "work_address",
    "boss_active",
)
PRESERVED_ROLE_FIELDS = (
    "boss_name",
    "boss_title",
    "header_name",
    "header_salary",
    "header_meta",
    "job_tags",
    "jd_text",
)


def _now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("failed reading %s: %s", path.name, type(exc).__name__)
        return default


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def default_favorites_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "risk_paused": False,
        "risk_notified": False,
        "risk_reason": "",
        "next_reload_epoch": 0,
        "boss_local_last_scan": 0,
        "last_list_scan_at": None,
        "seen_job_ids": [],
        "queue": [],
        "completed": [],
        "skipped_expired": [],
        "skipped_archived": [],
    }


def norm_company_name(name: str) -> str:
    if not name:
        return ""
    s = name.strip().lower()
    return re.sub(r"[\s·•\-—_()（）\[\]【】,，。.:：/\\]+", "", s)


def norm_company_core(name: str) -> str:
    s = norm_company_name(name)
    for _ in range(3):
        ns = COMPANY_SUFFIX_RE.sub("", s)
        if ns == s or len(ns) < 2:
            break
        s = ns
    for pref in ("杭州", "浙江", "上海", "北京", "深圳", "广州", "苏州", "南京", "温州", "嘉兴", "宁波"):
        if s.startswith(pref) and len(s) - len(pref) >= 2:
            s = s[len(pref) :]
            break
    return s


def extract_company_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    if not text:
        return tokens
    raw = text.strip()
    for part in (raw, *re.split(r"[（()）｜|]", raw)):
        for cand in (norm_company_name(part), norm_company_core(part)):
            if len(cand) >= 2 and cand not in CITY_STOP_TOKENS:
                tokens.add(cand)
    return tokens


def scan_archived_companies(archive_dir: Path | str | None = None) -> tuple[set[str], list[str]]:
    """扫描已归档报告目录，生成去重公司 token 集合与文件名列表。"""
    target = Path(archive_dir).expanduser() if archive_dir is not None else DEFAULT_ARCHIVE_DIR
    tokens: set[str] = set()
    files: list[str] = []
    if not target.is_dir():
        return tokens, files
    for path in sorted(target.glob("*.md")):
        files.append(path.name)
        parts = path.stem.split("_")
        if len(parts) >= 2:
            tokens.update(extract_company_tokens(parts[1]))
        try:
            head_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[:12]
        except OSError:
            continue
        for line in head_lines:
            if "目标岗位" in line or line.startswith("# "):
                match = re.search(r"目标岗位[：:]\s*([^｜|\n（(]+)", line)
                if match:
                    tokens.update(extract_company_tokens(match.group(1)))
                match2 = re.match(r"#\s+([^\n尽调报告]+)", line)
                if match2:
                    comp = match2.group(1).replace("尽调报告", "").strip()
                    if comp:
                        tokens.update(extract_company_tokens(comp))
    return tokens, files


def match_archived(candidates: list[str], archived_tokens: set[str]) -> str | None:
    """判断候选公司名是否已在历史归档中出现。"""
    for cand in candidates:
        if not cand:
            continue
        cand_clean = cand.replace("...", "").replace("…", "").strip()
        if len(cand_clean) < 2:
            continue
        for ct in extract_company_tokens(cand_clean):
            if ct in archived_tokens:
                return ct
            if cand != cand_clean and len(ct) >= 4:
                for at in archived_tokens:
                    if len(at) >= 4 and (at.startswith(ct) or ct.startswith(at)):
                        return at
    return None


def company_group_key(card: dict[str, Any]) -> str:
    bid = str(card.get("brand_id") or "").strip()
    if bid:
        return f"brand:{bid}"
    short = str(card.get("company_short_name") or "")
    return f"name:{norm_company_core(short) or short}"


def dedupe_append(lst: list[dict[str, Any]], items: list[dict[str, Any]], key: str = "job_id") -> None:
    existing = {item.get(key) for item in lst if isinstance(item, dict)}
    for item in items:
        item_key = item.get(key)
        if item_key not in existing:
            lst.append(item)
            existing.add(item_key)


def build_favorites_extract_js() -> str:
    """生成严格校验 .chat-history-wrap「职位收藏」并排除 .item-recommend 的提取 JS。"""
    return (
        "(function() {"
        " var url = location.href || '';"
        " var title = document.title || '';"
        " var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';"
        f" var riskBlocked = {RISK_JS} || (bodyText.indexOf('安全验证') >= 0 && bodyText.indexOf('拖动滑块') >= 0);"
        " if (riskBlocked) { return JSON.stringify({ risk_blocked: true, url: url, title: title, body_text: bodyText.slice(0, 500) }); }"
        " var route = new URL(url);"
        " var panels = Array.from(document.querySelectorAll('.chat-history-wrap')).filter(function(panel) {"
        "   var selected = panel.querySelector('.user-jobs-sub-nav .current');"
        "   return selected && selected.textContent.trim() === '职位收藏';"
        " });"
        " var lists = panels.length === 1 ? panels[0].querySelectorAll('ul.user-jobs-ul') : [];"
        " if (route.origin !== 'https://www.zhipin.com' || route.pathname !== '/web/geek/recommend'"
        "     || route.searchParams.get('tab') !== '4' || route.searchParams.get('sub') !== '1' || lists.length !== 1) {"
        "   return JSON.stringify({ favorites_unconfirmed: true, url: url, title: title });"
        " }"
        " var recommendationCount = document.querySelectorAll('li.item-recommend, .item-recommend').length;"
        " var items = Array.from(lists[0].children).filter(function(row) {"
        "   return row.matches('li.item-boss') && !row.matches('.item-recommend');"
        " });"
        " var cards = items.map(function(li, idx) {"
        "   var jobLink = li.querySelector('.job-info .job-name a.name');"
        "   var jobHref = jobLink ? (jobLink.getAttribute('href') || '') : '';"
        "   var m = jobHref.match(/\\/job_detail\\/([^./?]+)\\.html/);"
        "   var jobId = m ? m[1] : '';"
        "   var jobTitleEl = li.querySelector('.job-info .job-name .job-name-text');"
        "   var locEl = li.querySelector('.job-info .job-name .location');"
        "   var metaEl = li.querySelector('.job-info p.gray');"
        "   var compLink = li.querySelector('.company-info .text b a');"
        "   var compHref = compLink ? (compLink.getAttribute('href') || '') : '';"
        "   var bm = compHref.match(/\\/gongsi\\/([^./?]+)\\.html/);"
        "   var compTags = Array.from(li.querySelectorAll('.company-info .text p.gray span'))"
        "     .map(function(sp) { return (sp.innerText || '').trim(); }).filter(Boolean);"
        "   var bossNameEl = li.querySelector('.info-header .img-box h3.name span:first-child');"
        "   var bossTitleEl = li.querySelector('.info-header .img-box h3.name span.gray');"
        "   var hasStartChat = !!li.querySelector('.btns .btn-startchat');"
        "   var cardText = (li.innerText || '').replace(/\\s+/g, ' ').trim();"
        "   var isClosed = li.classList.contains('job-closed') || !hasStartChat"
        "     || cardText.indexOf('停止招聘') >= 0 || cardText.indexOf('职位已关闭') >= 0 || cardText.indexOf('已失效') >= 0;"
        "   var closeReason = li.classList.contains('job-closed') ? 'job-closed'"
        "     : cardText.indexOf('停止招聘') >= 0 ? '停止招聘'"
        "     : cardText.indexOf('职位已关闭') >= 0 ? '职位已关闭'"
        "     : cardText.indexOf('已失效') >= 0 ? '已失效'"
        "     : (!hasStartChat ? 'no-startchat-button' : '');"
        "   return {"
        "     index: idx, job_id: jobId, job_href: jobHref,"
        "     job_title: jobTitleEl ? (jobTitleEl.innerText || '').trim() : '',"
        "     location: locEl ? (locEl.innerText || '').replace(/^\\[|\\]$/g, '').trim() : '',"
        "     job_meta: metaEl ? (metaEl.innerText || '').replace(/\\s+/g, ' ').trim() : '',"
        "     company_short_name: compLink ? (compLink.innerText || '').trim() : '',"
        "     brand_id: bm ? bm[1] : '', company_tags: compTags,"
        "     boss_name: bossNameEl ? (bossNameEl.innerText || '').trim() : '',"
        "     boss_title: bossTitleEl ? (bossTitleEl.innerText || '').trim() : '',"
        "     class_name: li.className || '', is_closed: isClosed, close_reason: closeReason"
        "   };"
        " });"
        " return JSON.stringify({"
        "   risk_blocked: false, favorites_confirmed: true, recommendations: recommendationCount,"
        "   url: url, title: title, cards: cards"
        " });"
        "})()"
    )


def build_detail_extract_js() -> str:
    """生成保留全部 BOSS 详情字段的提取 JS。"""
    return (
        "(function() {"
        " var url = location.href || '';"
        " var title = document.title || '';"
        " var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';"
        f" var riskBlocked = {RISK_JS} || (bodyText.indexOf('安全验证') >= 0 && bodyText.indexOf('拖动滑块') >= 0);"
        " if (riskBlocked) { return JSON.stringify({ risk_blocked: true, url: url, title: title, body_text: bodyText.slice(0, 500) }); }"
        " function txt(sel) { var el = document.querySelector(sel); return el ? (el.innerText || '').trim() : ''; }"
        " var statusText = txt('.job-status');"
        " var hasStartChat = !!document.querySelector(\".btn-startchat, .op-btn-chat, a[ka*='top_chat']\");"
        " var closedByText = statusText.indexOf('关闭') >= 0 || statusText.indexOf('停止') >= 0"
        "   || (!hasStartChat && (bodyText.indexOf('职位已关闭') >= 0 || bodyText.indexOf('停止招聘') >= 0"
        "   || bodyText.indexOf('该职位已失效') >= 0 || bodyText.indexOf('您访问的职位不存在') >= 0));"
        " var jdEl = document.querySelector('.job-sec-text') || document.querySelector('.job-detail-section .text');"
        " var jdText = jdEl ? (jdEl.innerText || '').trim() : '';"
        " var fullComp = '';"
        " var sels = ['.level-list .company-name','.business-detail-box .company-name','.job-boss-info .company-name','.company-info .name','li.company-name'];"
        " for (var j = 0; j < sels.length; j++) {"
        "   var cel = document.querySelector(sels[j]);"
        "   if (cel) {"
        "     var raw = (cel.innerText || '').replace(/^公司名称\\s*[:：]?\\s*/, '').replace(/^企业名称\\s*[:：]?\\s*/, '').trim();"
        "     if (raw) { fullComp = raw; break; }"
        "   }"
        " }"
        " var bizParts = [];"
        " ['.level-list','.business-detail-box','.job-detail-company .level-list','.job-detail-company'].forEach(function(sel) {"
        "   var el = document.querySelector(sel); var t = el ? (el.innerText || '').trim() : '';"
        "   if (t && bizParts.indexOf(t) < 0) bizParts.push(t);"
        " });"
        " var bizText = bizParts.join('\\n').slice(0, 2000);"
        " if (!fullComp && bizText) {"
        "   var m1 = bizText.match(/(?:公司名称|企业名称)\\s*[：:\\n\\t ]*\\s*([^\\n]{2,50})/);"
        "   if (m1 && m1[1]) fullComp = m1[1].trim();"
        " }"
        " var sinfoComp = txt('.sider-company .company-info a[title]') || txt('.sider-company .company-info');"
        " var jobTags = Array.from(document.querySelectorAll('.job-keyword-list li'))"
        "   .map(function(li) { return (li.innerText || '').trim(); }).filter(Boolean);"
        " var compLink = document.querySelector('.sider-company .company-info a[href*=\"/gongsi/\"]');"
        " var compHref = compLink ? (compLink.getAttribute('href') || '') : '';"
        " var bm = compHref.match(/\\/gongsi\\/([^./?]+)\\.html/);"
        " return JSON.stringify({"
        "   risk_blocked: false, url: url, title: title, is_closed: closedByText, status_text: statusText,"
        "   brand_id: bm ? bm[1] : '',"
        "   header_name: txt('.job-banner .name h1') || txt('.info-primary .name h1'),"
        "   header_salary: txt('.job-banner .salary') || txt('.info-primary .salary'),"
        "   header_meta: txt('.job-banner p') || txt('.info-primary p'),"
        "   job_tags: jobTags, jd_text: jdText, company_full_name: fullComp, business_info: bizText,"
        "   sider_company: sinfoComp.slice(0, 400),"
        "   work_address: txt('.location-address') || txt('.job-address .address-desc'),"
        "   boss_active: txt('.boss-active-time') || txt('.boss-info-attr'),"
        "   page_excerpt: jdText ? '' : bodyText.slice(0, 3500)"
        " });"
        "})()"
    )


def build_company_extract_js(max_jobs: int = MAX_COMPANY_JOBS) -> str:
    """生成 BOSS 公司主页概况 + 规模/融资标签 + 地址 + 业务亮点 + 在招岗位提取 JS。"""
    return (
        "(function() {"
        " var url = location.href || '';"
        " var title = document.title || '';"
        " var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';"
        f" var riskBlocked = {RISK_JS} || (bodyText.indexOf('安全验证') >= 0 && bodyText.indexOf('拖动滑块') >= 0);"
        " if (riskBlocked) { return JSON.stringify({ risk_blocked: true, url: url, title: title, body_text: bodyText.slice(0, 500) }); }"
        " function txt(sel) { var el = document.querySelector(sel); return el ? (el.innerText || '').trim() : ''; }"
        " var tags = Array.from(document.querySelectorAll('.info-primary p, .company-banner p, .company-tags span'))"
        "   .map(function(el) { return (el.innerText || '').replace(/\\s+/g, ' ').trim(); }).filter(Boolean);"
        " var highlights = Array.from(document.querySelectorAll('.company-hot-job, .business-detail, .company-introduce-box .text, .job-sec .tag-list li'))"
        "   .map(function(el) { return (el.innerText || '').replace(/\\s+/g, ' ').trim(); }).filter(Boolean).slice(0, 10);"
        " var cards = Array.from(document.querySelectorAll('.company-job-list li, .job-list-box li.job-card-wrapper, ul.job-list li'))"
        f"   .slice(0, {int(max_jobs)}).map(function(li) {{"
        "     var link = li.querySelector('a[href*=\"/job_detail/\"]');"
        "     var titleEl = li.querySelector('.job-name, .job-title, .info-primary .name');"
        "     var salEl = li.querySelector('.salary, .red');"
        "     var cityEl = li.querySelector('.job-area, .location');"
        "     var expEl = li.querySelector('.tag-list, .job-limit, p.gray');"
        "     return {"
        "       job_title: titleEl ? (titleEl.innerText || '').replace(/\\s+/g, ' ').trim() : '',"
        "       salary: salEl ? (salEl.innerText || '').trim() : '',"
        "       city: cityEl ? (cityEl.innerText || '').trim() : '',"
        "       experience: expEl ? (expEl.innerText || '').replace(/\\s+/g, ' ').trim() : '',"
        "       job_url: link ? (link.getAttribute('href') || '') : ''"
        "     };"
        "   }).filter(function(item) { return !!item.job_title; });"
        " var profileText = txt('.company-sec .fold-text') || txt('.job-sec .text') || txt('.company-introduce-box');"
        " return JSON.stringify({"
        "   risk_blocked: false, url: url, title: title,"
        "   company_name: txt('.company-banner .name') || txt('.info-primary h1'),"
        "   company_profile_text: profileText.slice(0, 4000),"
        "   company_tags: tags.slice(0, 15),"
        "   work_address: txt('.location-address') || txt('.company-address'),"
        "   business_highlights: highlights,"
        "   other_jobs: cards"
        " });"
        "})()"
    )


def build_company_jobs_extract_js(max_jobs: int = MAX_COMPANY_JOBS) -> str:
    """生成 BOSS 公司在招岗位列表页（/gongsi/job/<brand_id>.html）提取 JS。"""
    return (
        "(function() {"
        " var url = location.href || '';"
        " var title = document.title || '';"
        " var bodyText = (document.body && document.body.innerText) ? document.body.innerText : '';"
        f" var riskBlocked = {RISK_JS} || (bodyText.indexOf('安全验证') >= 0 && bodyText.indexOf('拖动滑块') >= 0);"
        " if (riskBlocked) { return JSON.stringify({ risk_blocked: true, url: url, title: title, body_text: bodyText.slice(0, 500) }); }"
        " var rows = Array.from(document.querySelectorAll('.job-list-box li.job-card-wrapper, ul.job-list li, .company-job-list li'))"
        f"   .slice(0, {int(max_jobs)}).map(function(li) {{"
        "     var link = li.querySelector('a[href*=\"/job_detail/\"]');"
        "     var titleEl = li.querySelector('.job-name, .job-title, .info-primary .name');"
        "     var salEl = li.querySelector('.salary, .red');"
        "     var cityEl = li.querySelector('.job-area, .location');"
        "     var expEl = li.querySelector('.tag-list, .job-limit, p.gray');"
        "     return {"
        "       job_title: titleEl ? (titleEl.innerText || '').replace(/\\s+/g, ' ').trim() : '',"
        "       salary: salEl ? (salEl.innerText || '').trim() : '',"
        "       city: cityEl ? (cityEl.innerText || '').trim() : '',"
        "       experience: expEl ? (expEl.innerText || '').replace(/\\s+/g, ' ').trim() : '',"
        "       job_url: link ? (link.getAttribute('href') || '') : ''"
        "     };"
        "   }).filter(function(item) { return !!item.job_title; });"
        " return JSON.stringify({ risk_blocked: false, url: url, title: title, other_jobs: rows });"
        "})()"
    )


def parse_favorites_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """校验收藏页结构并剔除任何 .item-recommend 推荐职位。"""
    if not isinstance(payload, dict):
        raise RuntimeError("BOSS favorites payload invalid")
    if payload.get("risk_blocked"):
        block_kind = payload.get("block_kind") or detect_block(
            url=str(payload.get("url") or ""),
            title=str(payload.get("title") or ""),
            body_text=str(payload.get("body_text") or ""),
        )
        return {"risk_blocked": True, "block_kind": block_kind if block_kind != "none" else "captcha"}
    if not payload.get("favorites_confirmed"):
        raise RuntimeError("BOSS favorites panel could not be confirmed")
    raw_cards = payload.get("cards") or []
    filtered: list[dict[str, Any]] = []
    excluded = int(payload.get("recommendations") or 0)
    for card in raw_cards:
        if not isinstance(card, dict):
            continue
        cls_name = str(card.get("class_name") or "")
        if card.get("is_recommend") or "item-recommend" in cls_name:
            excluded += 1
            continue
        filtered.append(dict(card))
    return {
        "risk_blocked": False,
        "favorites_confirmed": True,
        "cards": filtered,
        "recommendations": excluded,
    }


def group_cards_into_tasks(
    cards: list[dict[str, Any]],
    seen_job_ids: set[str],
    archived_tokens: set[str],
    existing_queue_keys: set[str],
    only_new: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    new_tasks_by_key: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    skipped_expired: list[dict[str, Any]] = []
    skipped_archived: list[dict[str, Any]] = []

    for card in cards:
        if card.get("is_recommend") or "item-recommend" in str(card.get("class_name") or ""):
            continue
        job_id = str(card.get("job_id") or "")
        if not job_id:
            continue
        if only_new and job_id in seen_job_ids:
            continue
        seen_job_ids.add(job_id)

        if card.get("is_closed"):
            skipped_expired.append(
                {
                    "job_id": job_id,
                    "company_short_name": card.get("company_short_name", ""),
                    "job_title": card.get("job_title", ""),
                    "reason": card.get("close_reason", "closed"),
                    "seen_at": _now_iso(),
                }
            )
            continue

        matched = match_archived([str(card.get("company_short_name") or "")], archived_tokens)
        if matched:
            skipped_archived.append(
                {
                    "job_id": job_id,
                    "company_short_name": card.get("company_short_name", ""),
                    "job_title": card.get("job_title", ""),
                    "matched_token": matched,
                    "seen_at": _now_iso(),
                }
            )
            continue

        gkey = company_group_key(card)
        if gkey in existing_queue_keys:
            continue
        if gkey not in new_tasks_by_key:
            new_tasks_by_key[gkey] = {
                "company_key": gkey,
                "brand_id": str(card.get("brand_id") or ""),
                "company_short_name": str(card.get("company_short_name") or ""),
                "company_tags": list(card.get("company_tags") or []),
                "roles": [],
                "enqueued_at": _now_iso(),
            }
            ordered_keys.append(gkey)

        new_tasks_by_key[gkey]["roles"].append(
            {
                "job_id": job_id,
                "job_href": str(card.get("job_href") or ""),
                "job_title": str(card.get("job_title") or ""),
                "location": str(card.get("location") or ""),
                "job_meta": str(card.get("job_meta") or ""),
                "boss_name": str(card.get("boss_name") or ""),
                "boss_title": str(card.get("boss_title") or ""),
            }
        )

    return [new_tasks_by_key[k] for k in ordered_keys], skipped_expired, skipped_archived


def build_enriched_task(
    item: dict[str, Any],
    details: list[dict[str, Any]],
) -> dict[str, Any]:
    """合并收藏卡片与详情页抓取结果，完整保留全部 15 个关键字段。"""
    comp_short = str(item.get("company_short_name") or "")
    company_full_name = str(item.get("company_full_name") or "")
    brand_id = str(item.get("brand_id") or "")
    business_info = str(item.get("business_info") or "")
    sider_company = str(item.get("sider_company") or "")
    work_address = str(item.get("work_address") or "")
    boss_active = str(item.get("boss_active") or "")
    company_tags = list(item.get("company_tags") or [])
    enriched_roles: list[dict[str, Any]] = []

    raw_roles = item.get("roles") or []
    for role, detail in zip(raw_roles, details):
        if detail.get("is_closed"):
            continue
        if not company_full_name and detail.get("company_full_name"):
            company_full_name = str(detail["company_full_name"])
        if not brand_id and detail.get("brand_id"):
            brand_id = str(detail["brand_id"])
        if not business_info and detail.get("business_info"):
            business_info = str(detail["business_info"])
        if not sider_company and detail.get("sider_company"):
            sider_company = str(detail["sider_company"])
        if not work_address and detail.get("work_address"):
            work_address = str(detail["work_address"])
        if not boss_active and detail.get("boss_active"):
            boss_active = str(detail["boss_active"])
        enriched_roles.append(
            {
                "job_id": str(role.get("job_id") or ""),
                "job_href": str(role.get("job_href") or ""),
                "job_url": str(detail.get("url") or (ORIGIN + str(role.get("job_href") or ""))),
                "job_title": str(role.get("job_title") or detail.get("header_name") or ""),
                "location": str(role.get("location") or ""),
                "job_meta": str(role.get("job_meta") or ""),
                "boss_name": str(role.get("boss_name") or ""),
                "boss_title": str(role.get("boss_title") or ""),
                "boss_active": str(detail.get("boss_active") or boss_active),
                "header_name": str(detail.get("header_name") or ""),
                "header_salary": str(detail.get("header_salary") or ""),
                "header_meta": str(detail.get("header_meta") or ""),
                "job_tags": list(detail.get("job_tags") or []),
                "jd_text": str(detail.get("jd_text") or ""),
                "work_address": str(detail.get("work_address") or work_address),
                "page_excerpt": str(detail.get("page_excerpt") or ""),
            }
        )

    return {
        "kind": "investigate",
        "status": "in_progress",
        "company_key": str(
            item.get("company_key")
            or company_group_key({"brand_id": brand_id, "company_short_name": comp_short})
        ),
        "brand_id": brand_id,
        "company_short_name": comp_short,
        "company_full_name": company_full_name,
        "company_tags": company_tags,
        "business_info": business_info,
        "sider_company": sider_company,
        "work_address": work_address,
        "boss_active": boss_active,
        "roles": enriched_roles,
        "created_at": _now_iso(),
    }


class FavoritesManager:
    """自包含 BOSS 收藏列表管理器。"""

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        current_task_path: Path | str | None = None,
        lock_path: Path | str | None = None,
        legacy_state_path: Path | str | None = None,
        archive_dir: Path | str | None = None,
        orca_config: Path | str | None = None,
        browser: Browser | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.state_path = Path(state_path).expanduser() if state_path is not None else DEFAULT_STATE_PATH
        self.current_task_path = (
            Path(current_task_path).expanduser() if current_task_path is not None else DEFAULT_CURRENT_TASK_PATH
        )
        self.lock_path = Path(lock_path).expanduser() if lock_path is not None else DEFAULT_LOCK_PATH
        self.legacy_state_path = (
            Path(legacy_state_path).expanduser() if legacy_state_path is not None else DEFAULT_LEGACY_STATE_PATH
        )
        self.archive_dir = Path(archive_dir).expanduser() if archive_dir is not None else DEFAULT_ARCHIVE_DIR
        self.orca_config = Path(orca_config).expanduser() if orca_config is not None else DEFAULT_ORCA_CONFIG
        self._browser = browser
        self._sleep = sleep_fn

    @property
    def browser(self) -> Browser:
        if self._browser is None:
            if not self.orca_config.is_file():
                raise OrcaUnavailableError("orca-browser.json missing")
            self._browser = Browser(self.orca_config, sleep_fn=self._sleep)
        return self._browser

    def ensure_dirs(self) -> None:
        self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def load_state(self) -> dict[str, Any]:
        base = default_favorites_state()
        if not self.state_path.exists():
            if self.legacy_state_path.is_file():
                legacy = load_json(self.legacy_state_path, {})
                if isinstance(legacy, dict):
                    for key in LEGACY_IMPORT_KEYS:
                        if key in legacy and isinstance(legacy[key], list):
                            base[key] = list(legacy[key])
                    base["initialized"] = bool(base["seen_job_ids"])
                    self.save_state(base)
                    LOG.info("imported legacy BOSS favorites state read-only")
            return base
        stored = load_json(self.state_path, {})
        if isinstance(stored, dict):
            base.update(stored)
        return base

    def save_state(self, state: dict[str, Any]) -> None:
        save_json_atomic(self.state_path, state)

    def load_current_task(self) -> dict[str, Any]:
        data = load_json(self.current_task_path, {})
        return data if isinstance(data, dict) else {}

    def save_current_task(self, task: dict[str, Any]) -> None:
        save_json_atomic(self.current_task_path, task)

    def trigger_risk_pause(self, state: dict[str, Any], reason: str) -> None:
        state["risk_paused"] = True
        state["risk_notified"] = True
        state["risk_reason"] = reason
        self.save_state(state)
        LOG.warning("BOSS collection paused for login or verification")

    def read_favorites_page(self, reload_tab: bool = False) -> dict[str, Any]:
        raw = self.browser.read_favorites(build_favorites_extract_js(), reload_tab=reload_tab)
        parsed = parse_favorites_payload(raw)
        if parsed.get("favorites_confirmed"):
            LOG.info(
                "Orca favorites confirmed cards=%s recommendations_excluded=%s",
                len(parsed["cards"]),
                parsed["recommendations"],
            )
        return parsed

    def fetch_job_detail(self, href: str) -> dict[str, Any]:
        return self.browser.fetch_detail(href, build_detail_extract_js())

    def sync_reload(self, state: dict[str, Any], *, reload_tab: bool = True) -> int:
        page = self.read_favorites_page(reload_tab=reload_tab)
        if page.get("risk_blocked"):
            self.trigger_risk_pause(state, f"favorites blocked: {page.get('block_kind', 'captcha')}")
            return 0
        archived_tokens, _ = scan_archived_companies(self.archive_dir)
        seen_set = set(state.get("seen_job_ids", []))
        existing_keys = {t.get("company_key") for t in state.get("queue", []) if isinstance(t, dict)}
        current = self.load_current_task()
        if current.get("status") == "in_progress":
            if current.get("kind") == "investigate" and current.get("company_key"):
                existing_keys.add(current["company_key"])
            elif current.get("kind") == "investigate_batch":
                for task in current.get("tasks", []):
                    if task.get("status") != "completed" and task.get("company_key"):
                        existing_keys.add(task["company_key"])
        new_tasks, skipped_exp, skipped_arch = group_cards_into_tasks(
            cards=page.get("cards", []),
            seen_job_ids=seen_set,
            archived_tokens=archived_tokens,
            existing_queue_keys=existing_keys,
            only_new=bool(state.get("initialized")),
        )
        state["initialized"] = True
        state["last_list_scan_at"] = _now_iso()
        state["seen_job_ids"] = sorted(seen_set)
        dedupe_append(state.setdefault("skipped_expired", []), skipped_exp)
        dedupe_append(state.setdefault("skipped_archived", []), skipped_arch)
        state.setdefault("queue", []).extend(new_tasks)
        self.save_state(state)
        return len(new_tasks)

    def _enrich_single_item(
        self,
        state: dict[str, Any],
        item: dict[str, Any],
        archived_tokens: set[str],
    ) -> dict[str, Any] | str:
        comp_short = str(item.get("company_short_name") or "")
        matched = match_archived([comp_short], archived_tokens)
        if matched:
            dedupe_append(
                state.setdefault("skipped_archived", []),
                [
                    {
                        "job_id": r.get("job_id", ""),
                        "company_short_name": comp_short,
                        "job_title": r.get("job_title", ""),
                        "matched_token": matched,
                        "seen_at": _now_iso(),
                    }
                    for r in item.get("roles", [])
                ],
            )
            self.save_state(state)
            return "skip"

        details: list[dict[str, Any]] = []
        for idx, role in enumerate(item.get("roles", [])):
            if idx > 0:
                self._sleep(random.uniform(2.0, 3.5))
            detail = self.fetch_job_detail(str(role.get("job_href") or ""))
            if detail.get("risk_blocked"):
                state.setdefault("queue", []).insert(0, item)
                self.trigger_risk_pause(
                    state,
                    f"detail blocked for {comp_short}: {detail.get('block_kind', 'captcha')}",
                )
                return "risk_paused"
            if detail.get("is_closed"):
                dedupe_append(
                    state.setdefault("skipped_expired", []),
                    [
                        {
                            "job_id": role.get("job_id", ""),
                            "company_short_name": comp_short,
                            "job_title": role.get("job_title", ""),
                            "reason": "detail_closed",
                            "seen_at": _now_iso(),
                        }
                    ],
                )
            details.append(detail)

        task = build_enriched_task(item, details)
        if not task["roles"]:
            self.save_state(state)
            return "skip"
        matched_full = match_archived([comp_short, task["company_full_name"]], archived_tokens)
        if matched_full:
            dedupe_append(
                state.setdefault("skipped_archived", []),
                [
                    {
                        "job_id": r.get("job_id", ""),
                        "company_short_name": comp_short,
                        "company_full_name": task["company_full_name"],
                        "job_title": r.get("job_title", ""),
                        "matched_token": matched_full,
                        "seen_at": _now_iso(),
                    }
                    for r in task["roles"]
                ],
            )
            self.save_state(state)
            return "skip"
        return task

    def prepare_batch_tasks(self, state: dict[str, Any], max_batch: int = 5) -> dict[str, Any] | None:
        archived_tokens, _ = scan_archived_companies(self.archive_dir)
        batch: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        current = self.load_current_task()
        if current.get("status") == "in_progress":
            candidates = (
                [current]
                if current.get("kind") == "investigate"
                else list(current.get("tasks", []))
                if current.get("kind") == "investigate_batch"
                else []
            )
            for item in candidates:
                if item.get("status") == "completed":
                    continue
                if match_archived(
                    [str(item.get("company_short_name") or ""), str(item.get("company_full_name") or "")],
                    archived_tokens,
                ):
                    continue
                ckey = str(item.get("company_key") or "")
                if ckey and ckey not in seen_keys:
                    batch.append(dict(item))
                    seen_keys.add(ckey)

        fetched_any = False
        while state.get("queue") and len(batch) < max_batch:
            item = state["queue"].pop(0)
            if item.get("company_key", "") in seen_keys:
                continue
            if fetched_any:
                self._sleep(2.0)
            res = self._enrich_single_item(state, item, archived_tokens)
            if res == "skip":
                continue
            if res == "risk_paused":
                self.save_state(state)
                return self.load_current_task()
            fetched_any = True
            batch.append(res)
            seen_keys.add(str(res.get("company_key") or ""))

        self.save_state(state)
        if not batch:
            return None
        batch_task = {
            "kind": "investigate_batch",
            "status": "in_progress",
            "tasks": batch,
            "remaining_queue_count": len(state.get("queue", [])),
            "created_at": _now_iso(),
            "dispatched_at": time.time(),
        }
        self.save_current_task(batch_task)
        return batch_task

    def mark_current_completed(self, state: dict[str, Any], current: dict[str, Any], saved_file: str = "") -> None:
        current["status"] = "completed"
        current["completed_at"] = _now_iso()
        if saved_file:
            current["saved_file"] = saved_file
        self.save_current_task(current)
        if current.get("kind") == "investigate":
            state.setdefault("completed", []).append(
                {
                    "company_key": current.get("company_key", ""),
                    "company_short_name": current.get("company_short_name", ""),
                    "company_full_name": current.get("company_full_name", ""),
                    "roles": [r.get("job_title", "") for r in current.get("roles", [])],
                    "saved_file": saved_file,
                    "completed_at": current["completed_at"],
                }
            )
        self.save_state(state)

    def mark_batch_item_completed(
        self,
        state: dict[str, Any],
        current: dict[str, Any],
        item: dict[str, Any],
        saved_file: str = "",
    ) -> None:
        item["status"] = "completed"
        item["completed_at"] = _now_iso()
        if saved_file:
            item["saved_file"] = saved_file
        existing = {c.get("company_key") for c in state.setdefault("completed", []) if isinstance(c, dict)}
        if item.get("company_key") not in existing:
            state["completed"].append(
                {
                    "company_key": item.get("company_key", ""),
                    "company_short_name": item.get("company_short_name", ""),
                    "company_full_name": item.get("company_full_name", ""),
                    "roles": [r.get("job_title", "") for r in item.get("roles", [])],
                    "saved_file": saved_file,
                    "completed_at": item["completed_at"],
                }
            )
        if all(t.get("status") == "completed" for t in current.get("tasks", [])):
            current["status"] = "completed"
            current["completed_at"] = item["completed_at"]
        self.save_current_task(current)
        self.save_state(state)

    def poll_lock(self) -> _NonBlockingFileLock:
        self.ensure_dirs()
        return _NonBlockingFileLock(self.lock_path)


class _NonBlockingFileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fp: Any = None
        self.acquired = False

    def __enter__(self) -> _NonBlockingFileLock:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._fp = self.path.open("a", encoding="utf-8")
        try:
            fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except BlockingIOError:
            self.acquired = False
        return self

    def __exit__(self, *args: object) -> None:
        if self._fp is not None:
            if self.acquired:
                try:
                    fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            self._fp.close()


def _normalize_other_jobs(raw_jobs: Any, limit: int = MAX_COMPANY_JOBS) -> list[dict[str, str]]:
    if not isinstance(raw_jobs, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = str(item.get("job_title") or "").strip()
        if not title:
            continue
        salary = str(item.get("salary") or "").strip()
        city = str(item.get("city") or "").strip()
        experience = str(item.get("experience") or "").strip()
        job_url = str(item.get("job_url") or "").strip()
        key = (title, city)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "job_title": title,
                "salary": salary,
                "city": city,
                "experience": experience,
                "job_url": job_url,
            }
        )
        if len(out) >= limit:
            break
    return out


class BossCompanyPlugin(CollectorPlugin):
    """低频抓取 BOSS 同公司页概况与其他在招岗位（最多 20 条），遇风控/无浏览器软降级。"""

    name = "boss"

    def __init__(
        self,
        *,
        browser: Browser | None = None,
        orca_config: Path | str | None = None,
        browser_factory: Callable[[], Browser | None] | None = None,
        max_jobs: int = MAX_COMPANY_JOBS,
        poll_attempts: int = 10,
        poll_interval: float = 0.8,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._browser = browser
        self.orca_config = Path(orca_config).expanduser() if orca_config is not None else DEFAULT_ORCA_CONFIG
        self._browser_factory = browser_factory
        self.max_jobs = max(1, min(int(max_jobs), MAX_COMPANY_JOBS))
        self.poll_attempts = max(1, int(poll_attempts))
        self.poll_interval = float(poll_interval)
        self._sleep = sleep_fn

    def _resolve_browser(self) -> Browser | None:
        if self._browser is not None:
            return self._browser
        if self._browser_factory is not None:
            return self._browser_factory()
        if not self.orca_config.is_file():
            return None
        return Browser(self.orca_config, sleep_fn=self._sleep)

    def _fetch_page_in_temp_tab(
        self,
        browser: Browser,
        url: str,
        js_expression: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """在独立临时后台 tab 中抓取指定 BOSS 页面，返回 (data, block_kind_or_error)。"""
        target = urlsplit(url)
        with browser.temp_tab(url) as page:
            for _ in range(self.poll_attempts):
                tab = browser.tab_optional(page) or {}
                block_kind = browser.detect_tab_block(page, tab)
                if block_kind != "none":
                    return None, block_kind
                actual = str(tab.get("url") or url)
                current = urlsplit(actual)
                if (current.scheme, current.netloc, current.path) == (
                    target.scheme,
                    target.netloc,
                    target.path,
                ):
                    data = browser.evaluate(page, js_expression)
                    if isinstance(data, dict):
                        if data.get("risk_blocked"):
                            detected = detect_block(
                                url=str(data.get("url") or actual),
                                title=str(data.get("title") or ""),
                                body_text=str(data.get("body_text") or ""),
                            )
                            return None, detected if detected != "none" else "captcha"
                        return data, "none"
                self._sleep(self.poll_interval)
        return None, "timeout"

    def collect(self, subject: ResearchSubject) -> SourceResult:
        brand_id = subject.brand_id.strip()
        if not brand_id or not BRAND_ID_RE.fullmatch(brand_id):
            return SourceResult(
                source=self.name,
                status="degraded",
                reason="degraded:missing_brand_id",
                data={"company_short_name": subject.company_short_name},
            )

        try:
            browser = self._resolve_browser()
        except (OSError, ValueError, OrcaBrowserError):
            browser = None
        if browser is None:
            return SourceResult(
                source=self.name,
                status="degraded",
                reason="degraded:browser_unavailable",
                data={"brand_id": brand_id},
            )

        company_url = f"{ORIGIN}/gongsi/{brand_id}.html"
        jobs_url = f"{ORIGIN}/gongsi/job/{brand_id}.html"
        calls_made = 0
        warnings: list[str] = []

        try:
            calls_made += 1
            company_data, block = self._fetch_page_in_temp_tab(
                browser,
                company_url,
                build_company_extract_js(self.max_jobs),
            )
            if company_data is None:
                return SourceResult(
                    source=self.name,
                    status="degraded",
                    reason=f"degraded:{block}",
                    calls_made=calls_made,
                    data={"brand_id": brand_id, "company_url": company_url, "block_kind": block},
                )

            other_jobs = _normalize_other_jobs(company_data.get("other_jobs"), limit=self.max_jobs)

            if len(other_jobs) < self.max_jobs:
                self._sleep(min(self.poll_interval, 1.5))
                calls_made += 1
                jobs_data, jobs_block = self._fetch_page_in_temp_tab(
                    browser,
                    jobs_url,
                    build_company_jobs_extract_js(self.max_jobs),
                )
                if jobs_data is not None:
                    merged = other_jobs + _normalize_other_jobs(jobs_data.get("other_jobs"), limit=self.max_jobs)
                    other_jobs = _normalize_other_jobs(merged, limit=self.max_jobs)
                else:
                    warnings.append(f"jobs_page_degraded:{jobs_block}")

            profile_text = str(company_data.get("company_profile_text") or "").strip()
            tags = [str(t).strip() for t in (company_data.get("company_tags") or []) if str(t).strip()]
            work_address = str(company_data.get("work_address") or "").strip()
            highlights = [
                str(h).strip() for h in (company_data.get("business_highlights") or []) if str(h).strip()
            ]
            return SourceResult(
                source=self.name,
                status="ok",
                calls_made=calls_made,
                warnings=warnings,
                data={
                    "brand_id": brand_id,
                    "company_url": company_url,
                    "jobs_url": jobs_url,
                    "company_name": str(company_data.get("company_name") or subject.company_short_name),
                    "company_profile_text": profile_text,
                    "company_tags": tags,
                    "work_address": work_address,
                    "business_highlights": highlights,
                    "other_jobs": other_jobs,
                },
                items=other_jobs,
            )
        except OrcaUnavailableError:
            return SourceResult(
                source=self.name,
                status="degraded",
                reason="degraded:browser_unavailable",
                calls_made=calls_made,
                data={"brand_id": brand_id},
            )
        except (OrcaCommandError, TimeoutError, OSError, ValueError) as exc:
            return SourceResult(
                source=self.name,
                status="degraded",
                reason=f"degraded:{type(exc).__name__}",
                calls_made=calls_made,
                data={"brand_id": brand_id},
            )
