from __future__ import annotations

import copy
import json
import re

from openai import OpenAI

from app.core.config import (
    DEEPSEEK_THINKING,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    LLM_PROVIDER,
    logger,
)
from app.db.database import log_chat_turn, search_properties, search_upcoming_properties
from app.db.seed_data import get_config
from app.services.apartment_types import (
    TYPE_LABELS,
    base_neighborhood_name,
    detect_type,
    neighborhood_type_keys,
    neighborhood_type_map,
)
from app.services.prompts import WELCOME_MESSAGE, get_system_prompt, get_tools

_client_kwargs = {"api_key": LLM_API_KEY}
if LLM_BASE_URL:
    _client_kwargs["base_url"] = LLM_BASE_URL
client = OpenAI(**_client_kwargs)


# DeepSeek is more likely than OpenAI to copy emojis from examples in a long
# system prompt. Keep this as a deterministic output guardrail as well.
_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF"
    r"\u20E3\uFE0E\uFE0F\u200D\uD800-\uDFFF]+"
)


def _strip_emojis(text: str) -> str:
    """Remove emoji characters while preserving normal Arabic/WhatsApp text."""
    cleaned = _EMOJI_RE.sub("", str(text))
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return cleaned.strip()


def _extract_property(tool_result: dict) -> dict | None:
    """Return the property currently shown by a tool result, if any."""
    property_data = tool_result.get("property")
    if isinstance(property_data, dict):
        return property_data

    properties = tool_result.get("properties")
    if isinstance(properties, list):
        for property_data in properties:
            if isinstance(property_data, dict):
                return property_data
    return None


def _reply_mentions_property(reply: str, property_data: dict) -> bool:
    """Avoid adding a property link to a price-only/no-results response."""
    normalised_reply = re.sub(r"\s+", " ", reply).strip()
    for key in ("title", "building_name"):
        value = str(property_data.get(key) or "").strip()
        if len(value) >= 4 and value in normalised_reply:
            return True
    return False


def _prepare_customer_reply(reply: str, property_data: dict | None = None) -> str:
    """Clean customer output and guarantee the current property's website link."""
    if "حياكم الله في ماشي" in reply:
        return reply.strip()
    cleaned = _strip_emojis(reply)
    # Normalize accidental Markdown bold (**text**) to WhatsApp bold (*text*)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"*\1*", cleaned)
    # Unwrap accidental Markdown links [label](https://...) into raw URLs
    cleaned = re.sub(r"\[[^\]]*\]\((https?://[^\s)]+)\)", r"\1", cleaned)
    if not property_data or not _reply_mentions_property(cleaned, property_data):
        return cleaned

    canonical_url = str(property_data.get("canonical_url") or "").strip()
    if not canonical_url or canonical_url in cleaned:
        return cleaned

    link_block = (
        "تقدر تشوف كل تفاصيل الشقة على موقعنا من هنا:\n"
        f"{canonical_url}"
    )
    return f"{cleaned}\n\n{link_block}".strip()


def filter_properties(properties: list[dict], apartment_type: str | None) -> list[dict]:
    if not apartment_type or apartment_type == "any":
        return properties
    return [
        p for p in properties
        if detect_type(p.get("title"), p.get("description"), p.get("rooms_count")) == apartment_type
    ]


# Process-memory sessions: phone -> list of chat messages
SESSIONS: dict[str, list[dict]] = {}

# Separate store for search result state (not mixed into message history)
# phone -> {"results": [...], "index": int}
SEARCH_STATE: dict[str, dict] = {}

# Keep search slots separate from the LLM's free-form conversation history.
CRITERIA: dict[str, dict] = {}

_DIRECTION_AREAS = {
    "شمال": ("العارض", "العقيق", "النرجس"),
    "شرق": ("المونسية",),
    "غرب": ("العريجاء",),
    "وسط": ("الملز", "العليا"),
    "جنوب": ("منفوحة",),
}


def _normalise_arabic(value: str) -> str:
    return re.sub(r"[\u064b-\u0652ـ]", "", value.lower()).translate(
        str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
    )


def _update_criteria(phone: str, message: str) -> dict:
    """Extract deterministic slots so requests work in any word order."""
    criteria = CRITERIA.setdefault(phone, {})
    text = _normalise_arabic(message.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
    config = get_config()
    areas = config["neighborhood_groups"]
    normalised_areas = {_normalise_arabic(area): area for area in areas}

    generic_any = any(x in text for x in ("اي شيء", "اي شئ", "اي شي", "اي نوع", "ما يفرق النوع", "مايفرق النوع"))
    if generic_any and not criteria.get("apartment_type"):
        criteria["apartment_type"] = "any"
    elif "غرفتين" in text or re.search(r"(?<!\d)2\s*غرف", text):
        criteria["apartment_type"] = "two_bedroom"
    elif any(x in text for x in ("استوديو", "استديو", "ستوديو", "ستديو", "studio")):
        criteria["apartment_type"] = "studio"
    elif ("غرفه" in text or "اوضه" in text or re.search(r"(?<!\d)1\s*غرف", text)) and "صاله" in text:
        criteria["apartment_type"] = "one_bedroom"

    requested_type = criteria.get("apartment_type")
    if requested_type in ("studio", "one_bedroom", "two_bedroom"):
        available_areas = config["neighborhood_groups_by_type"].get(requested_type, [])
    else:
        available_areas = areas

    if criteria.get("area_scope", "").startswith("all"):
        previous = [n.strip() for n in criteria.get("neighborhood", "").split(",") if n.strip()]
        criteria["neighborhood"] = ",".join(n for n in previous if n in available_areas)

    direction_areas: list[str] = []
    for direction, candidates in _DIRECTION_AREAS.items():
        if re.search(rf"(?<!\w){direction}(?!\w)", text):
            expected = {_normalise_arabic(x) for x in candidates}
            direction_areas = [
                area for area in available_areas
                if _normalise_arabic(area) in expected
            ]
            break

    unrestricted_area = any(x in text for x in (
        "اي حي", "اي مكان", "كل الاحياء", "كل حي", "وين ما كان", "كل الرياض", "الرياض كلها",
    ))
    if unrestricted_area:
        selected = direction_areas or available_areas
        criteria["neighborhood"] = ",".join(selected)
        criteria["area_scope"] = "all neighborhoods in the requested direction" if direction_areas else "all available neighborhoods"
    elif "جرير" in text:
        criteria["neighborhood"], criteria["area_scope"] = "الملز", "الملز (جرير)"
    else:
        selected = [area for key, area in normalised_areas.items() if key in text]
        if not selected:
            selected = direction_areas
        if selected:
            criteria["neighborhood"] = ",".join(dict.fromkeys(selected))
            criteria["area_scope"] = "customer location preference"

    if any(x in text for x in ("اغلي", "اعلي سعر", "بسعر اعلي")):
        criteria["sort_order"] = "desc"
        criteria["min_budget"], criteria["max_budget"] = 0, 999999
        criteria["budget_source"] = "open"
        SEARCH_STATE.pop(phone, None)
    elif any(x in text for x in ("ارخص", "اوفرا", "اوفر", "اقل سعر")):
        criteria["sort_order"] = "asc"
        SEARCH_STATE.pop(phone, None)

    excluded = [
        area for key, area in normalised_areas.items()
        if re.search(rf"(?:ما\s*ابي|مو|مش|غير|بدون)\s*(?:في\s*)?.{{0,12}}{re.escape(key)}", text)
    ]
    if excluded:
        criteria["excluded_neighborhoods"] = list(dict.fromkeys(excluded))
        chosen = [n.strip() for n in criteria.get("neighborhood", "").split(",") if n.strip()]
        remaining = [n for n in chosen if n not in criteria["excluded_neighborhoods"]]
        if remaining:
            criteria["neighborhood"] = ",".join(remaining)

    # Never mistake "2 غرف" / "غرفة 1", phone numbers, or building sub-numbers for a monthly budget.
    budget_text = re.sub(r"(?<=\d)[,٬](?=\d{3}\b)", "", text)
    budget_text = re.sub(r"(?:\+?966|00966|05)\d{7,9}", "", budget_text)
    budget_text = re.sub(r"(?<!\d)[1-9]\s*(?:غرف\w*|حمام\w*|دور|طابق|اشخاص|ايام|يوم|شهور|شهر)|(?:غرف\w*|شقه|عماره|مبني|دور)\s*[1-9](?!\d)", "", budget_text)
    for area_key in normalised_areas:
        budget_text = re.sub(rf"{re.escape(area_key)}\s+\d+(?!\d)", area_key, budget_text)
    numbers = [int(n) for n in re.findall(r"\d+", budget_text) if 100 <= int(n) <= 500000]
    explicit_budget = bool(numbers)
    if len(numbers) >= 2 and ("بين" in budget_text or re.search(r"من\s*\d+\s*(?:الى|الي|ل)\s*\d+", budget_text)):
        criteria["min_budget"], criteria["max_budget"] = min(numbers[:2]), max(numbers[:2])
        criteria["budget_source"] = "explicit"
    elif explicit_budget:
        amount = numbers[-1]
        criteria["min_budget"], criteria["max_budget"] = (
            (amount, 999999)
            if any(x in text for x in ("فوق", "اكثر", "اعلي", "اعلى"))
            else (0, amount)
        )
        criteria["budget_source"] = "explicit"
    return criteria


def _split_neighborhoods(value: str | list[str]) -> list[str]:
    """Convert the comma-separated neighborhood slot/tool argument to a list."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def _live_type_validation(criteria: dict) -> dict | None:
    """Read exact type availability for the current area before the LLM replies."""
    apartment_type = criteria.get("apartment_type")
    neighborhood = criteria.get("neighborhood")
    if apartment_type not in TYPE_LABELS or not neighborhood:
        return None

    neighborhoods = _split_neighborhoods(neighborhood)
    sql_rooms = 2 if apartment_type == "two_bedroom" else 1
    room_results = search_properties(
        neighborhoods,
        max_budget=999999,
        min_budget=0,
        rooms_count=sql_rooms,
        limit=None,
        sort_order="asc",
    )
    exact_results = filter_properties(room_results, apartment_type)
    prices = [r["monthly_price"] for r in exact_results]
    other_types = list(dict.fromkeys(
        detect_type(r.get("title"), r.get("description"), r.get("rooms_count"))
        for r in room_results
        if detect_type(r.get("title"), r.get("description"), r.get("rooms_count")) != apartment_type
    ))

    return {
        "requested_type": TYPE_LABELS[apartment_type],
        "neighborhoods": neighborhoods,
        "exact_count": len(exact_results),
        "price_min": int(min(prices)) if prices else None,
        "price_max": int(max(prices)) if prices else None,
        "other_types_in_same_room_bucket": [TYPE_LABELS.get(kind, kind) for kind in other_types],
    }


def _criteria_context(criteria: dict) -> str:
    config = get_config()
    fields = {key: criteria.get(key, "MISSING") for key in (
        "neighborhood",
        "area_scope",
        "excluded_neighborhoods",
        "apartment_type",
        "min_budget",
        "max_budget",
        "budget_source",
        "sort_order",
    )}
    apartment_type = criteria.get("apartment_type")
    if apartment_type in ("studio", "one_bedroom", "two_bedroom"):
        live_areas = config["neighborhood_groups_by_type"].get(apartment_type, [])
    else:
        live_areas = config["neighborhood_groups"]
    live_areas_text = "، ".join(live_areas) or "لا توجد أحياء فيها وحدات مطابقة حاليًا"
    area_type_keys = neighborhood_type_keys(config, criteria.get("neighborhood"))
    area_type_text = "، ".join(TYPE_LABELS[key] for key in area_type_keys) or "لا يوجد نوع شقة متاح في الحي المحدد حاليًا"
    area_type_map = neighborhood_type_map(config, criteria.get("neighborhood"))
    area_type_details = "؛ ".join(
        f"{area}: {', '.join(TYPE_LABELS[key] for key in types) or 'لا يوجد نوع متاح'}"
        for area, types in area_type_map.items()
    ) or area_type_text
    validation = _live_type_validation(criteria)
    validation_text = ""
    if validation:
        validation_json = json.dumps(validation, ensure_ascii=False)
        if validation["exact_count"]:
            validation_text = (
                f" AUTHORITATIVE LIVE TYPE VALIDATION from the database: {validation_json}. "
                "Use only this exact count and price range for the requested type and area; "
                "never replace it with a remembered or guessed range."
            )
        else:
            validation_text = (
                f" AUTHORITATIVE LIVE TYPE VALIDATION from the database: {validation_json}. "
                "The exact requested type has zero units in the requested area(s). "
                "This is not an above-budget case: do not say units exist at a higher price, "
                "do not quote a price, and do not show a property for that type."
            )
    requested_type_text = TYPE_LABELS.get(
        apartment_type,
        "أي نوع شقة" if apartment_type == "any" else "MISSING",
    )
    return (
        "INTERNAL CONFIRMED SEARCH STATE (never expose it): " + json.dumps(fields, ensure_ascii=False)
        + ". Values other than MISSING were already supplied by the customer. Interpret the latest customer message and the conversation naturally. If the customer asks to see what is available, says they do not know/care, or does not answer a preference, use the known values and broad live defaults instead of asking another question: all live areas when the area is missing, any available type when the type is missing, and max_budget=999999 when the budget is missing. Retain an explicit budget already supplied. Call search_properties as soon as a useful real result can be shown; never make the customer complete every slot. For an availability request, never answer with only a type list or ask the customer to choose a type. If the exact requested type has zero real units in a known area, search that same area again with apartment_type=any and show the first real alternative. If sort_order is desc or asc from the latest message, this is a NEW search; do not use next_property or any old result."
        + f" LIVE INVENTORY AREAS for the requested type right now: {live_areas_text}. If a specific apartment type is known, list and search only these live areas when offering broad locations; never claim that another building-only area has that type."
        + f" LIVE TYPES FOR EACH REQUESTED NEIGHBORHOOD from the database: {area_type_details}. The list is per area, not a global union; if multiple neighborhoods are selected, never imply that every type exists in every neighborhood."
        + f" REQUESTED TYPE LABEL: {requested_type_text}. Use this exact customer-facing type; never call غرفة وصالة غرفتين وصالة or vice versa."
        + validation_text
    )


def reset_session(phone: str) -> None:
    """Clear conversation history, search results, and criteria for a phone number."""
    SESSIONS.pop(phone, None)
    SEARCH_STATE.pop(phone, None)
    CRITERIA.pop(phone, None)


def get_session(
    phone: str,
    apartment_type: str | None = None,
    neighborhood: str | None = None,
) -> list[dict]:
    if phone not in SESSIONS:
        SESSIONS[phone] = [{
            "role": "system",
            "content": get_system_prompt(apartment_type, neighborhood),
        }]
    else:
        SESSIONS[phone] = [
            msg for msg in SESSIONS[phone]
            if not (
                msg.get("role") == "system"
                and str(msg.get("content", "")).startswith("INTERNAL CONFIRMED SEARCH STATE")
            )
        ]
        for msg in SESSIONS[phone]:
            if msg["role"] == "system":
                msg["content"] = get_system_prompt(apartment_type, neighborhood)
                break
        # Keep conversation window bounded so long WhatsApp threads stay fast
        if len(SESSIONS[phone]) > 25:
            SESSIONS[phone] = [SESSIONS[phone][0]] + SESSIONS[phone][-20:]
    return SESSIONS[phone]


_GREETING_WORDS = {
    "سلام", "السلام", "عليكم", "ورحمه", "الله", "وبركاته", "وعليكم",
    "مرحبا", "مرحبتين", "مراحب", "اهلا", "اهلين", "وسهلا", "هلا", "والله", "يا",
    "صباح", "مساء", "الخير", "النور", "الفل", "الورد",
    "هاي", "هلو", "الو", "hello", "hi", "hey", "start", "ابدا", "ابدأ",
    "اخوي", "اختي", "ياغالي", "غالي", "كابتن", "باشا",
}

_GREETING_PHRASES = {
    _normalise_arabic(phrase)
    for phrase in (
        "اود الاستفسار عن شقق ماشي",
        "اود الاستفسار عن عقارات ماشي",
        "اود الاستفسار عن شركة ماشي",
        "اود الاستفسار عن ماشي للتسويق العقاري",
        "استفسار عن شقق ماشي",
        "استفسار عن عقارات ماشي",
        "استفسار عن شركة ماشي",
        "استفسار عن ماشي",
        "معلومات عن الشركة",
        "معلومات عن ماشي",
        "ماشي للتسويق العقاري",
        "شركة ماشي",
        "موقع ماشي",
        "من انتم",
        "مين انتم",
        "من انت",
        "مين انت",
        "وش خدماتكم",
        "شنو خدماتكم",
        "ايش خدماتكم",
    )
}


def is_greeting(message: str) -> bool:
    """Return True if message is purely a greeting, pleasantry, or company introduction request."""
    raw = (message or "").strip()
    if not raw:
        return True
    norm = _normalise_arabic(raw)
    norm = re.sub(r"[^\w\s]", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return True
    if norm in _GREETING_PHRASES:
        return True
    words = norm.split()
    return bool(words and all(w in _GREETING_WORDS for w in words))


def process_message(phone: str, message: str) -> tuple[str, list[str]]:
    """Reply to every incoming message with WELCOME_MESSAGE only."""
    log_chat_turn(phone, message, WELCOME_MESSAGE)
    return (WELCOME_MESSAGE, [])
