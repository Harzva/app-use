"""Tenant profile persistence and L1 sales-pack loader for zero-FDE onboarding."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .io_utils import atomic_write_json
from .safety import normalize_chat_name

TENANT_PROFILE_SCHEMA = "openbot.tenant-profile/1"
CUSTOMER_BUILD_MARKER = "customer_build.marker"
VALID_MODES = ("legacy", "customer")
DEFAULT_INDUSTRY_PACK = "general_sales"
DEFAULT_ADMIN_CONTACTS: Tuple[str, ...] = ("文件传输助手",)
_DEFAULT_BUNDLE_ROOT = Path(__file__).resolve().parent.parent

BUSINESS_SURVEY_REQUIRED_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("businessName", "企业 / 品牌名称"),
    ("ownerName", "顾问 / 主账号称呼"),
    ("industryCategory", "所属行业"),
    ("productSummary", "一句话主营业务"),
    ("replyTone", "希望 AI 怎么说话（沟通风格）"),
)

BUSINESS_SURVEY_OPTIONAL_FIELDS: Tuple[str, ...] = (
    "ownerAliases",
    "targetCustomers",
    "coreAdvantages",
    "pricePolicy",
    "priceRange",
    "commonFaqs",
    "forbiddenRules",
    "greetingTemplate",
    "leadChannels",
)

BUSINESS_SURVEY_SCHEMA: Dict[str, Any] = {
    "requiredFields": [
        {"key": key, "label": label} for key, label in BUSINESS_SURVEY_REQUIRED_FIELDS
    ],
    "industryOptions": [
        "定制家居/装修",
        "教育培训/课程",
        "企业服务/SaaS",
        "医美健康/个护",
        "美业/生活服务",
        "房产/置业顾问",
        "电商零售/品牌直营",
        "B2B 机械/供应链",
    ],
    "targetCustomerOptions": [
        "新房业主/家庭决策人",
        "企业老板/高管/合伙人",
        "门店商家/代理商",
        "个人零售买家",
        "老客户复购/转介绍",
    ],
    "coreAdvantageOptions": [
        "免费上门/一对一方案评估",
        "环保/正品资质保障",
        "价格透明无隐形增项",
        "当天响应与专属顾问对接",
        "支持试听/小样/试用体验",
        "老客户口碑与真实案例",
    ],
    "pricePolicyOptions": [
        {
            "value": "先了解需求再报价",
            "label": "先了解需求再报价（推荐）",
            "desc": "先问清楚场景、规模与需求，再给对应方案报价，不直接甩低价。",
        },
        {
            "value": "支持区间参考报价",
            "label": "先给参考区间 + 约定细聊",
            "desc": "给出透明起步区间与配置说明，再引导预约详细核算。",
        },
        {
            "value": "统一预约人工顾问报价",
            "label": "统一引导加微信 / 转人工核算",
            "desc": "非标或复杂定制业务，先整理需求，报价统一交给人工确认。",
        },
    ],
    "replyToneOptions": [
        {
            "value": "亲切口语（像微信朋友聊，分短句少用书面腔）",
            "label": "亲切自然口语（推荐）",
            "sample": "「张总你好呀～看到你刚问新房衣柜，大概做多少平米呀？我先帮你粗算个参考」",
        },
        {
            "value": "专业顾问（严谨条理，重资质数据与方案说明）",
            "label": "专业严谨顾问",
            "sample": "「您好，我们主推 ENF 级实木多层板，支持先出 3D 图和清单，方便先看下户型吗？」",
        },
        {
            "value": "简洁干练（直奔重点，少寒暄高效率推进）",
            "label": "简洁高效率",
            "sample": "「收到～主要看什么场景？发下需求或预算，直接帮你配最省心的方案。」",
        },
        {
            "value": "热情服务（多用礼貌回应与陪伴感，适合消费品/美业）",
            "label": "热情贴心客服",
            "sample": "「欢迎欢迎呀！你眼光真好～现在正好有体验名额，我先把适合你的款式发你挑挑～」",
        },
    ],
    "forbiddenRuleOptions": [
        "禁止未确认直接承诺最低价、额外打折或赠品",
        "禁止出现一二三点长篇书面清单或明显AI机器人腔",
        "禁止私自承诺合同条款、退款保底或超范围交付时间",
        "禁止夸大效果或贬低同行竞品",
    ],
    "leadChannelOptions": [
        {"value": "微信直聊", "label": "微信私域直聊", "remark": ""},
        {"value": "抖音引流", "label": "抖音私信引流", "remark": "抖音引流-"},
        {"value": "飞书", "label": "飞书客户对接", "remark": "飞书引流-"},
        {"value": "钉钉", "label": "钉钉客户群/私聊", "remark": "钉钉引流-"},
        {"value": "企业微信", "label": "企业微信协同", "remark": "企微引流-"},
        {"value": "小红书", "label": "小红书私信获客", "remark": "小红书引流-"},
        {"value": "线下转介绍", "label": "门店/老客转介绍", "remark": "转介绍-"},
    ],
}

_FIELD_ALIASES: Dict[str, str] = {
    "mode": "mode",
    "owner_name": "ownerName",
    "ownerName": "ownerName",
    "owner_aliases": "ownerAliases",
    "ownerAliases": "ownerAliases",
    "business_name": "businessName",
    "businessName": "businessName",
    "product_summary": "productSummary",
    "productSummary": "productSummary",
    "industry_pack": "industryPack",
    "industryPack": "industryPack",
    "onboarding_completed": "onboardingCompleted",
    "onboardingCompleted": "onboardingCompleted",
    "admin_contacts": "adminContacts",
    "adminContacts": "adminContacts",
    "test_contacts": "testContacts",
    "testContacts": "testContacts",
    "business_survey": "businessSurvey",
    "businessSurvey": "businessSurvey",
}


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_contact_or_alias(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    norm = normalize_chat_name(raw)
    return norm or raw


def _dedupe_str_list(values: Any) -> List[str]:
    if values is None:
        return []
    if isinstance(values, str):
        items: Iterable[Any] = [part for part in re.split(r"[,，;\n]+", values) if part.strip()]
    elif isinstance(values, Iterable):
        items = values
    else:
        return []
    result: List[str] = []
    seen: set[str] = set()
    for item in items:
        clean = _clean_contact_or_alias(item)
        if not clean:
            continue
        key = clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(clean)
    return result


def _normalize_str_list_raw(values: Any) -> List[str]:
    if values is None:
        return []
    if isinstance(values, str):
        items: Iterable[Any] = [part for part in re.split(r"[,，;\n]+", values) if part.strip()]
    elif isinstance(values, Iterable):
        items = values
    else:
        return []
    result: List[str] = []
    seen: set[str] = set()
    for item in items:
        clean = str(item or "").strip()
        if not clean:
            continue
        key = clean.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(clean)
    return result


def _normalize_business_survey(
    raw: Optional[Dict[str, Any]],
    top_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    top = top_profile if isinstance(top_profile, dict) else {}

    def _pick_str(camel: str, snake: str, fallback: str = "") -> str:
        if camel in src and src[camel] is not None:
            return str(src[camel]).strip()
        if snake in src and src[snake] is not None:
            return str(src[snake]).strip()
        return str(fallback or "").strip()

    def _pick_list(camel: str, snake: str, fallback: Any = (), contact_clean: bool = False) -> List[str]:
        val: Any = None
        if camel in src and src[camel] is not None:
            val = src[camel]
        elif snake in src and src[snake] is not None:
            val = src[snake]
        else:
            val = fallback
        return _dedupe_str_list(val) if contact_clean else _normalize_str_list_raw(val)

    return {
        "businessName": _pick_str("businessName", "business_name", str(top.get("businessName") or "")),
        "ownerName": _pick_str("ownerName", "owner_name", str(top.get("ownerName") or "")),
        "industryCategory": _pick_str("industryCategory", "industry_category", ""),
        "productSummary": _pick_str("productSummary", "product_summary", str(top.get("productSummary") or "")),
        "replyTone": _pick_str("replyTone", "reply_tone", ""),
        "ownerAliases": _pick_list("ownerAliases", "owner_aliases", top.get("ownerAliases") or [], contact_clean=True),
        "targetCustomers": _pick_list("targetCustomers", "target_customers", []),
        "coreAdvantages": _pick_list("coreAdvantages", "core_advantages", []),
        "pricePolicy": _pick_str("pricePolicy", "price_policy", ""),
        "priceRange": _pick_str("priceRange", "price_range", ""),
        "commonFaqs": _pick_str("commonFaqs", "common_faqs", ""),
        "forbiddenRules": _pick_list("forbiddenRules", "forbidden_rules", []),
        "greetingTemplate": _pick_str("greetingTemplate", "greeting_template", ""),
        "leadChannels": _pick_list("leadChannels", "lead_channels", []),
        "defaultRemarkPrefix": _pick_str("defaultRemarkPrefix", "default_remark_prefix", ""),
        "testContacts": _pick_list("testContacts", "test_contacts", top.get("testContacts") or [], contact_clean=True),
        "surveyCompletedAt": _pick_str("surveyCompletedAt", "survey_completed_at", ""),
        "surveyVersion": int(src.get("surveyVersion") or src.get("survey_version") or 1),
    }


def compute_business_survey_completion(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    prof = profile if isinstance(profile, dict) else {}
    survey = _normalize_business_survey(
        prof.get("businessSurvey") if isinstance(prof.get("businessSurvey"), dict) else {},
        prof,
    )
    missing_required: List[Dict[str, str]] = []
    filled_req = 0
    for key, label in BUSINESS_SURVEY_REQUIRED_FIELDS:
        if str(survey.get(key) or "").strip():
            filled_req += 1
        else:
            missing_required.append({"key": key, "label": label})

    filled_opt = 0
    for opt_key in BUSINESS_SURVEY_OPTIONAL_FIELDS:
        val = survey.get(opt_key)
        if isinstance(val, list):
            if len(val) > 0:
                filled_opt += 1
        elif str(val or "").strip():
            filled_opt += 1

    total_req = len(BUSINESS_SURVEY_REQUIRED_FIELDS)
    total_opt = len(BUSINESS_SURVEY_OPTIONAL_FIELDS)
    percent = round(((filled_req * 2 + filled_opt) / float(total_req * 2 + total_opt)) * 100)
    return {
        "completed": filled_req == total_req,
        "filledRequired": filled_req,
        "totalRequired": total_req,
        "filledOptional": filled_opt,
        "totalOptional": total_opt,
        "percent": int(percent),
        "missingRequired": missing_required,
    }


class TenantProfileStore:
    """Thread-safe atomic JSON store for tenant identity, mode, and contact scopes."""

    def __init__(
        self,
        config_path: Path | str,
        *,
        bundle_root: Optional[Path | str] = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.bundle_root = Path(bundle_root) if bundle_root is not None else _DEFAULT_BUNDLE_ROOT
        self._lock = threading.Lock()

    def _has_customer_marker(self) -> bool:
        return (self.bundle_root / CUSTOMER_BUILD_MARKER).exists()

    def _default_mode(self) -> str:
        return "customer" if self._has_customer_marker() else "legacy"

    def _default_profile(self) -> Dict[str, Any]:
        base = {
            "schema": TENANT_PROFILE_SCHEMA,
            "mode": self._default_mode(),
            "ownerName": "",
            "ownerAliases": [],
            "businessName": "",
            "productSummary": "",
            "industryPack": DEFAULT_INDUSTRY_PACK,
            "onboardingCompleted": False,
            "adminContacts": list(DEFAULT_ADMIN_CONTACTS),
            "testContacts": [],
            "updatedAt": "",
        }
        base["businessSurvey"] = _normalize_business_survey({}, base)
        return base

    def _normalize_profile(self, raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        profile = self._default_profile()
        if not isinstance(raw, dict):
            return profile

        raw_mode = raw.get("mode")
        if raw_mode in VALID_MODES:
            profile["mode"] = str(raw_mode)
        if self._has_customer_marker() and raw_mode not in VALID_MODES:
            profile["mode"] = "customer"

        profile["ownerName"] = str(raw.get("ownerName") or "").strip()
        profile["ownerAliases"] = _dedupe_str_list(raw.get("ownerAliases"))
        profile["businessName"] = str(raw.get("businessName") or "").strip()
        profile["productSummary"] = str(raw.get("productSummary") or "").strip()
        pack = str(raw.get("industryPack") or "").strip()
        profile["industryPack"] = pack or DEFAULT_INDUSTRY_PACK
        profile["onboardingCompleted"] = bool(raw.get("onboardingCompleted", False))

        if "adminContacts" in raw and raw["adminContacts"] is not None:
            profile["adminContacts"] = _dedupe_str_list(raw.get("adminContacts"))
        else:
            profile["adminContacts"] = list(DEFAULT_ADMIN_CONTACTS)

        profile["testContacts"] = _dedupe_str_list(raw.get("testContacts"))
        profile["updatedAt"] = str(raw.get("updatedAt") or "").strip()
        raw_survey = raw.get("businessSurvey") if isinstance(raw.get("businessSurvey"), dict) else {}
        profile["businessSurvey"] = _normalize_business_survey(raw_survey, profile)
        return profile

    def _load_unlocked(self) -> Dict[str, Any]:
        if not self.config_path.exists():
            return self._default_profile()
        try:
            doc = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._default_profile()
        return self._normalize_profile(doc if isinstance(doc, dict) else None)

    def _save_unlocked(self, data: Dict[str, Any]) -> Dict[str, Any]:
        normalized = self._normalize_profile(data)
        normalized["schema"] = TENANT_PROFILE_SCHEMA
        normalized["updatedAt"] = _utc_iso_now()
        atomic_write_json(self.config_path, normalized)
        return dict(normalized)

    def load(self) -> Dict[str, Any]:
        """Load and normalize the tenant profile from disk without mutating it."""
        with self._lock:
            return dict(self._load_unlocked())

    def save(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate, normalize, and atomically persist the given profile dictionary."""
        if not isinstance(data, dict):
            raise ValueError("Tenant profile data must be a dictionary.")
        if "mode" in data and data["mode"] is not None and data["mode"] not in VALID_MODES:
            raise ValueError(f"Unsupported tenant mode: {data['mode']!r}")
        with self._lock:
            return self._save_unlocked(data)

    def get_profile(self) -> Dict[str, Any]:
        """Return the current normalized tenant profile."""
        return self.load()

    def update_profile(self, **kwargs: Any) -> Dict[str, Any]:
        """Merge partial profile updates and persist atomically."""
        with self._lock:
            current = self._load_unlocked()
            for key, value in kwargs.items():
                if key in ("schema", "updatedAt"):
                    continue
                canonical = _FIELD_ALIASES.get(key)
                if canonical is None:
                    raise ValueError(f"Unknown tenant profile field: {key!r}")
                if canonical == "mode":
                    if value not in VALID_MODES:
                        raise ValueError(f"Unsupported tenant mode: {value!r}")
                    current["mode"] = str(value)
                elif canonical in ("ownerAliases", "adminContacts", "testContacts"):
                    current[canonical] = _dedupe_str_list(value)
                elif canonical == "onboardingCompleted":
                    current["onboardingCompleted"] = bool(value)
                elif canonical == "industryPack":
                    clean_pack = str(value or "").strip()
                    current["industryPack"] = clean_pack or DEFAULT_INDUSTRY_PACK
                elif canonical == "businessSurvey":
                    if isinstance(value, dict):
                        current["businessSurvey"] = _normalize_business_survey(value, current)
                else:
                    current[canonical] = str(value or "").strip()
            return self._save_unlocked(current)

    def complete_onboarding(
        self,
        owner_name: Optional[str] = None,
        *,
        business_name: Optional[str] = None,
        product_summary: Optional[str] = None,
        industry_pack: Optional[str] = None,
        owner_aliases: Optional[Iterable[str]] = None,
        admin_contacts: Optional[Iterable[str]] = None,
        test_contacts: Optional[Iterable[str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Record onboarding details, mark onboarding completed, and switch mode to customer."""
        updates: Dict[str, Any] = {
            "onboardingCompleted": True,
            "mode": "customer",
        }
        resolved_owner = owner_name if owner_name is not None else kwargs.pop("ownerName", kwargs.pop("owner_name", None))
        if resolved_owner is not None:
            updates["ownerName"] = resolved_owner

        resolved_business = (
            business_name if business_name is not None else kwargs.pop("businessName", kwargs.pop("business_name", None))
        )
        if resolved_business is not None:
            updates["businessName"] = resolved_business

        resolved_summary = (
            product_summary
            if product_summary is not None
            else kwargs.pop("productSummary", kwargs.pop("product_summary", None))
        )
        if resolved_summary is not None:
            updates["productSummary"] = resolved_summary

        resolved_pack = (
            industry_pack if industry_pack is not None else kwargs.pop("industryPack", kwargs.pop("industry_pack", None))
        )
        if resolved_pack is not None:
            updates["industryPack"] = resolved_pack

        resolved_aliases = (
            owner_aliases if owner_aliases is not None else kwargs.pop("ownerAliases", kwargs.pop("owner_aliases", None))
        )
        if resolved_aliases is not None:
            updates["ownerAliases"] = resolved_aliases

        resolved_admins = (
            admin_contacts if admin_contacts is not None else kwargs.pop("adminContacts", kwargs.pop("admin_contacts", None))
        )
        if resolved_admins is not None:
            updates["adminContacts"] = resolved_admins

        resolved_tests = (
            test_contacts if test_contacts is not None else kwargs.pop("testContacts", kwargs.pop("test_contacts", None))
        )
        if resolved_tests is not None:
            updates["testContacts"] = resolved_tests

        if kwargs:
            unknown = ", ".join(sorted(kwargs.keys()))
            raise ValueError(f"Unknown onboarding field(s): {unknown}")

        return self.update_profile(**updates)

    def is_customer_mode(self) -> bool:
        """Return True if customer build marker exists or persisted mode is customer."""
        if self._has_customer_marker():
            return True
        return self.load().get("mode") == "customer"

    def add_test_contact(self, name: str) -> Dict[str, Any]:
        """Add a contact name to testContacts (case-insensitive deduplication)."""
        clean = _clean_contact_or_alias(name)
        if not clean:
            raise ValueError("Test contact name cannot be empty.")
        with self._lock:
            current = self._load_unlocked()
            existing = _dedupe_str_list(current.get("testContacts"))
            if clean.casefold() not in {item.casefold() for item in existing}:
                existing.append(clean)
            current["testContacts"] = existing
            return self._save_unlocked(current)

    def remove_test_contact(self, name: str) -> Dict[str, Any]:
        """Remove a contact name from testContacts if present."""
        clean = _clean_contact_or_alias(name)
        with self._lock:
            current = self._load_unlocked()
            existing = _dedupe_str_list(current.get("testContacts"))
            if not clean:
                return dict(current)
            target_key = clean.casefold()
            filtered = [item for item in existing if item.casefold() != target_key]
            if len(filtered) == len(existing):
                return dict(current)
            current["testContacts"] = filtered
            return self._save_unlocked(current)

    def add_admin_contact(self, name: str) -> Dict[str, Any]:
        """Add a contact name to adminContacts (case-insensitive deduplication)."""
        clean = _clean_contact_or_alias(name)
        if not clean:
            raise ValueError("Admin contact name cannot be empty.")
        with self._lock:
            current = self._load_unlocked()
            existing = _dedupe_str_list(current.get("adminContacts"))
            if clean.casefold() not in {item.casefold() for item in existing}:
                existing.append(clean)
            current["adminContacts"] = existing
            return self._save_unlocked(current)


def list_sales_packs(packs_dir: Path | str) -> List[Dict[str, Any]]:
    """List available L1/L2 sales pack metadata sorted with general_sales first."""
    root = Path(packs_dir)
    if not root.is_dir():
        return []
    summaries: List[Dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        pack_id = str(doc.get("packId") or path.stem).strip()
        if not pack_id:
            continue
        stages = doc.get("stages")
        entries = doc.get("entries")
        summaries.append(
            {
                "packId": pack_id,
                "name": str(doc.get("name") or pack_id).strip(),
                "description": str(doc.get("description") or "").strip(),
                "version": str(doc.get("version") or "1.0").strip(),
                "stageCount": len(stages) if isinstance(stages, (list, dict)) else 0,
                "entryCount": len(entries) if isinstance(entries, list) else 0,
                "path": str(path),
            }
        )
    summaries.sort(key=lambda item: (0 if item["packId"] == DEFAULT_INDUSTRY_PACK else 1, item["packId"]))
    return summaries


def load_sales_pack(pack_id: str, packs_dir: Path | str) -> Dict[str, Any]:
    """Load a full sales pack JSON by packId from packs_dir."""
    clean_id = str(pack_id or "").strip()
    if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
        raise ValueError(f"Invalid sales pack id: {pack_id!r}")
    root = Path(packs_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Sales packs directory not found: {root}")

    direct_path = root / f"{clean_id}.json"
    candidates: List[Path] = []
    if direct_path.is_file():
        candidates.append(direct_path)
    candidates.extend(p for p in sorted(root.glob("*.json")) if p != direct_path)

    for candidate in candidates:
        try:
            doc = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if candidate == direct_path:
                raise ValueError(f"Invalid sales pack JSON in {candidate}: {exc}") from exc
            continue
        if not isinstance(doc, dict):
            if candidate == direct_path:
                raise ValueError(f"Sales pack {candidate} must be a JSON object.")
            continue
        doc_id = str(doc.get("packId") or candidate.stem).strip()
        if candidate == direct_path or doc_id == clean_id:
            return doc

    raise FileNotFoundError(f"Sales pack {clean_id!r} not found in {root}")
