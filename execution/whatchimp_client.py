import os
import time
import logging
import requests
import json
import re
from dotenv import load_dotenv
from pathlib import Path

# Load env variables
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Use a specific logger that will show up in the main logs
log = logging.getLogger("whatchimp_client")
log.setLevel(logging.INFO)

# Config from .env
WHATCHIMP_API_TOKEN = os.getenv("WHATCHIMP_API_TOKEN", "")

# WhatChimp moved platforms; the old host stops on 2026-11-30. The host is one
# setting, WHATCHIMP_BASE_URL (e.g. https://api.whatchimp.com/api/v1), switched
# together with the new WHATCHIMP_API_TOKEN (a "Key for old platform code").
API_BASE = os.getenv("WHATCHIMP_BASE_URL", "https://app.whatchimp.com/api/v1").rstrip("/") + "/whatsapp"

# The new platform's own REST API. Its drop-in /whatsapp/subscriber/get answers
# in the old shape but leaves out custom_fields, so contact fields (order_id,
# brand_name) are read from GET /v1/contacts/{phone} instead. Same API key.
V1_BASE = os.getenv("WHATCHIMP_V1_BASE_URL", "https://api.whatchimp.com/v1").rstrip("/")

# Per-brand WhatChimp routing. Key = 2-char order_id prefix.
# phone_number_id / template_id / confirm_button_qr come from the WhatChimp dashboard.
# brand_display is rendered into templateVariable-brand-2 (shown inside the message body).
BRAND_CONFIG = {
    "PT": {  # Elara (legacy PrettyByShd number)
        "phone_number_id":   "1031340813395459",
        "template_id":       "340859",
        "confirm_button_qr": "Nop_RZOKKksN72n",
        "brand_display":     "Elara",
        "sender_phone":      "971521179533",
    },
    "Di": {  # Dialo UAE
        "phone_number_id":   "1304894276030064",
        "template_id":       "354662",
        "confirm_button_qr": "6a70a6a5b706d",
        "brand_display":     "Dialo UAE",
        "sender_phone":      "966572141803",
    },
    # ---- New Saudi portfolio (2026-09) -------------------------------------
    # Nine stores moved onto their OWN numbers under one portfolio, all sharing the
    # collective confirmation template 442127 ("all_confirmations"), differentiated by
    # templateVariable-brand-2. NOTE `confirm_first`: this template's buttons are
    # [Process, Reschedule], so the confirm postback goes FIRST in the array — the
    # reverse of the legacy templates. See send_template_message().
    "LU": {  # Lune Collection
        "phone_number_id":   "1234704216403689",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f62d5e92e",
        "brand_display":     "Lune Collection",
        "sender_phone":      "966570990638",
        "confirm_first":     True,
    },
    "O": {  # Orlento — 1-char order-id prefix, resolved via 1-char fallback
        "phone_number_id":   "1327104710486442",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f5c48b736",
        "brand_display":     "Orlento UAE",
        "sender_phone":      "966570060432",
        "confirm_first":     True,
    },
    "VL": {  # Velix
        "phone_number_id":   "1306342719226934",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f6575d552",
        "brand_display":     "Velix UAE",
        "sender_phone":      "966571948638",
        "confirm_first":     True,
    },
    "VX": {  # Virex UAE — NOT migrating, stays on the legacy UAE portfolio
        "phone_number_id":   "1073890042476443",
        "template_id":       "354663",
        "confirm_button_qr": "kZICJ4ZHWVcSDOC",
        "brand_display":     "Virex UAE",
        "sender_phone":      "971521539779",
    },
    "AM": {  # Amara's Room
        "phone_number_id":   "1253320094539905",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7eee012c92",
        "brand_display":     "Amara's Room",
        "sender_phone":      "966570280888",
        "confirm_first":     True,
    },
    # Jewara shares Amara's Watches' WhatsApp number (2026-11-06). Listed BEFORE
    # AW so the reverse lookups (button id / sender phone -> prefix) keep naming
    # AW; a reply on this number is resolved to its order across both brands
    # by phone_number_id, as for the other shared numbers.
    # Layali and Al Dana share Layali's number +966 57 113 6064 ("UAE Shopping",
    # operator 2026-11-30), as Jewara shares Amara's Watches': one confirm postback,
    # and the template's brand variable names the store. The number has no confirm
    # bot in WhatChimp yet - a tap is still recorded via /wc/events.
    "LY": {  # Layali
        "phone_number_id":   "1219755847895209",
        "template_id":       "442127",
        "confirm_button_qr": "LY_CONFIRM_ORDER",
        "brand_display":     "Layali",
        "sender_phone":      "966571136064",
        "confirm_first":     True,
    },
    "AD": {  # Al Dana (shares Layali's number)
        "phone_number_id":   "1219755847895209",
        "template_id":       "442127",
        "confirm_button_qr": "LY_CONFIRM_ORDER",
        "brand_display":     "Al Dana",
        "sender_phone":      "966571136064",
        "confirm_first":     True,
    },
    # Elara UAE (2026-12-14) shares Dalal UAE's number +966 57 098 2335
    # ("UAE Shopping") for both new Shopify orders (EL) and manual orders (E);
    # old shared number 1238071629387272 is no longer connected to this workspace.
    # Listed BEFORE DL so POSTBACK_TO_PREFIX["DL_CONFIRM_ORDER"] keeps naming DL;
    # replies resolve across both brands by phone_number_id.
    "E": {  # Elara UAE (manual orders e.g. "E 14", shares Dalal's number)
        "phone_number_id":   "1298231630040402",
        "template_id":       "442127",
        "confirm_button_qr": "DL_CONFIRM_ORDER",
        "brand_display":     "Elara UAE",
        "sender_phone":      "966570982335",
        "confirm_first":     True,
    },
    "EL": {  # Elara UAE (new store 2026-12-14, shares Dalal's number)
        "phone_number_id":   "1298231630040402",
        "template_id":       "442127",
        "confirm_button_qr": "DL_CONFIRM_ORDER",
        "brand_display":     "Elara UAE",
        "sender_phone":      "966570982335",
        "confirm_first":     True,
    },
    "PS": {  # Pocket Steam (Nexa Commerce platform test, Milestone 3H — borrows Dalal's number)
        "phone_number_id":   "1298231630040402",
        "template_id":       "442127",
        "confirm_button_qr": "DL_CONFIRM_ORDER",
        "brand_display":     "Pocket Steam",
        "sender_phone":      "966570982335",
        "confirm_first":     True,
    },
    "DL": {  # Dalal UAE (2026-11-30), own number +966 57 098 2335 ("UAE Shopping").
        # Same WABA as the portfolio, so the collective template 442127. The number
        # has no confirm bot in WhatChimp yet: a tap on Process is still recorded
        # (rpgrq /wc/events forwards reply.id to order-bridge), the customer just
        # gets no automatic follow-up until a bot listens for this postback.
        "phone_number_id":   "1298231630040402",
        "template_id":       "442127",
        "confirm_button_qr": "DL_CONFIRM_ORDER",
        "brand_display":     "Dalal UAE",
        "sender_phone":      "966570982335",
        "confirm_first":     True,
    },
    "JW": {  # Jewara
        "phone_number_id":   "1199932539879999",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f585b884a",
        "brand_display":     "Jewara",
        "sender_phone":      "966570935924",
        "confirm_first":     True,
    },
    "AW": {  # Amara's Watches (new store)
        "phone_number_id":   "1199932539879999",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f585b884a",
        "brand_display":     "Amara's Watches",
        "sender_phone":      "966570935924",
        "confirm_first":     True,
    },
    "SQ": {  # Saqr (new store)
        "phone_number_id":   "1268960389639645",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f5e5540ae",
        "brand_display":     "SAQR UAE",
        "sender_phone":      "966571749720",
        "confirm_first":     True,
    },
    "WG": {  # Wrist Gallery (new store)
        "phone_number_id":   "1354836361042768",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f67bd515c",
        "brand_display":     "Wrist Gallery UAE",
        "sender_phone":      "966572517079",
        "confirm_first":     True,
    },
    "R": {  # Rimal UAE — 1-char order-id prefix, resolved via 1-char fallback
        "phone_number_id":   "1397321910124444",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f59ad7113",
        "brand_display":     "Rimal UAE",
        "sender_phone":      "966570864539",
        "confirm_first":     True,
    },
    # Diwan(DX) / Pelvini(PV) legacy "Customer Care 2" number (Elara moved to
    # +966 57 098 2335 on 2026-12-14).
    "DX": {  # Diwan
        "phone_number_id":   "1238071629387272",
        "template_id":       "355333",
        "confirm_button_qr": "6a70c6e43a79c",
        "brand_display":     "Diwan",
        "sender_phone":      "966571807079",
    },
    "PV": {  # Pelvini
        "phone_number_id":   "1238071629387272",
        "template_id":       "355333",
        "confirm_button_qr": "6a70c6e43a79c",
        "brand_display":     "Pelvini",
        "sender_phone":      "966571807079",
    },
    # Viresta LEFT the "Customer Care 2" group in the 2026-09 migration and now has
    # its own number under the new portfolio. Elara/Diwan/Pelvini stay behind on it.
    "VS": {  # Viresta
        "phone_number_id":   "1260047933866516",
        "template_id":       "442127",
        "confirm_button_qr": "6aa7f6a810471",
        "brand_display":     "Viresta UAE",
        "sender_phone":      "966572862912",
        "confirm_first":     True,
    },
}

# Fallback for legacy call paths (Elara is the original sender number).
DEFAULT_PHONE_NUMBER_ID = BRAND_CONFIG["PT"]["phone_number_id"]

# Reverse lookup tables for identifying brand from a webhook payload
POSTBACK_TO_PREFIX    = {cfg["confirm_button_qr"]: prefix for prefix, cfg in BRAND_CONFIG.items()}
SENDER_PHONE_TO_PREFIX = {cfg["sender_phone"]:     prefix for prefix, cfg in BRAND_CONFIG.items()}


# ---------------------------------------------------------------------------
# Out-for-Delivery routing (separate from BRAND_CONFIG on purpose: Pelvini and
# Orlento share another brand's WhatsApp number and have no confirm-button /
# sender-phone of their own, so they must not enter the BRAND_CONFIG comprehensions).
# Key = ORDER ID prefix. brand_display fills the #!brand!# template variable.
# ---------------------------------------------------------------------------
OFD_CONFIG = {
    # --- legacy UAE portfolio (not migrating) ---
    "PT": {"phone_number_id": "1031340813395459", "ofd_template_id": "377952", "brand_display": "Elara UAE"},
    "Di": {"phone_number_id": "1304894276030064", "ofd_template_id": "377954", "brand_display": "Dialo UAE"},
    "PV": {"phone_number_id": "1238071629387272", "ofd_template_id": "377955", "brand_display": "Pelvini"},
    "VX": {"phone_number_id": "1073890042476443", "ofd_template_id": "377956", "brand_display": "Virex UAE"},
    "E":  {"phone_number_id": "1298231630040402", "ofd_template_id": "442131", "brand_display": "Elara UAE"},
    "DX": {"phone_number_id": "1238071629387272", "ofd_template_id": "377955", "brand_display": "Diwan"},
    # --- new Saudi portfolio (2026-09): own numbers, collective OFD template 442131 ---
    # Body is "your order #!id!# from #!brand!#" -> same id-1 / brand-2 variable map as
    # the legacy templates, so build_ofd_payload needs no change.
    "AM": {"phone_number_id": "1253320094539905", "ofd_template_id": "442131", "brand_display": "Amara's Room"},
    "AW": {"phone_number_id": "1199932539879999", "ofd_template_id": "442131", "brand_display": "Amara's Watches"},
    "JW": {"phone_number_id": "1199932539879999", "ofd_template_id": "442131", "brand_display": "Jewara"},
    "DL": {"phone_number_id": "1298231630040402", "ofd_template_id": "442131", "brand_display": "Dalal UAE"},
    "EL": {"phone_number_id": "1298231630040402", "ofd_template_id": "442131", "brand_display": "Elara UAE"},
    "LY": {"phone_number_id": "1219755847895209", "ofd_template_id": "442131", "brand_display": "Layali"},
    "AD": {"phone_number_id": "1219755847895209", "ofd_template_id": "442131", "brand_display": "Al Dana"},
    "R":  {"phone_number_id": "1397321910124444", "ofd_template_id": "442131", "brand_display": "Rimal UAE"},
    "O":  {"phone_number_id": "1327104710486442", "ofd_template_id": "442131", "brand_display": "Orlento UAE"},
    "SQ": {"phone_number_id": "1268960389639645", "ofd_template_id": "442131", "brand_display": "SAQR UAE"},
    "LU": {"phone_number_id": "1234704216403689", "ofd_template_id": "442131", "brand_display": "Lune Collection"},
    "LN": {"phone_number_id": "1234704216403689", "ofd_template_id": "442131", "brand_display": "Lune Collection"},  # new Lune store
    "VL": {"phone_number_id": "1306342719226934", "ofd_template_id": "442131", "brand_display": "Velix UAE"},
    "WG": {"phone_number_id": "1354836361042768", "ofd_template_id": "442131", "brand_display": "Wrist Gallery UAE"},
    "VS": {"phone_number_id": "1260047933866516", "ofd_template_id": "442131", "brand_display": "Viresta UAE"},
}

# Match longest prefix first so the 1-char "O" (Orlento) never shadows a 2-char prefix.
_OFD_PREFIXES = sorted(OFD_CONFIG.keys(), key=len, reverse=True)


def resolve_ofd_prefix(order_id: str) -> str | None:
    """Return the known OFD prefix an order_id starts with, or None. Case-sensitive."""
    oid = (order_id or "").strip()
    for prefix in _OFD_PREFIXES:
        if oid.startswith(prefix):
            return prefix
    return None


def get_ofd_config(order_id: str) -> dict | None:
    """Resolve the OFD routing config from an order_id, or None for unknown brands."""
    prefix = resolve_ofd_prefix(order_id)
    return OFD_CONFIG[prefix] if prefix is not None else None


def build_ofd_payload(cfg: dict, order_id: str, cleaned_phone: str, api_token: str) -> dict:
    """Build the /send/template POST body for an out-for-delivery message.
    Amara's legacy template (no_vars) carries no body variables; every other
    brand fills #!brand!# (templateVariable-brand-2) and #!id!# (templateVariable-id-3)."""
    payload = {
        "apiToken":        api_token,
        "phone_number_id": cfg["phone_number_id"],
        "template_id":     cfg["ofd_template_id"],
        "phone_number":    cleaned_phone,
    }
    if not cfg.get("no_vars"):
        # OFD template body is "your order {{1}} from {{2}}":
        #   {{1}} = order id (position 1), {{2}} = brand display (position 2).
        # Position MUST match the body, or the unfilled {{N}} renders literally.
        payload["templateVariable-id-1"]    = order_id
        payload["templateVariable-brand-2"] = cfg["brand_display"]
    return payload


def send_out_for_delivery_template(phone_number: str, order_id: str, cfg: dict) -> bool:
    """Send one out-for-delivery WhatsApp template via WhatChimp.

    `cfg` must come from get_ofd_config(order_id). Pre-syncs the subscriber on the
    brand's own phone_number_id (matches the confirmation flow), then posts the
    template. Returns True only on WhatChimp status == "1".
    """
    if not WHATCHIMP_API_TOKEN:
        log.error("Missing WHATCHIMP_API_TOKEN in .env")
        return False

    phone_number_id = cfg["phone_number_id"]
    template_id     = cfg["ofd_template_id"]
    display_brand   = cfg["brand_display"]

    cleaned_phone = clean_phone_number(phone_number)
    if not is_valid_msisdn(cleaned_phone):
        log.error(
            f"Phone '{phone_number}' failed normalization "
            f"(got '{cleaned_phone}') — skipping OFD {order_id}"
        )
        return False

    # Pre-sync custom fields so #!id!# / #!brand!# resolve; harmless for Amara's no-var template.
    create_or_update_subscriber(phone_number, "", order_id, display_brand, phone_number_id)

    payload = build_ofd_payload(cfg, order_id, cleaned_phone, WHATCHIMP_API_TOKEN)
    url = f"{API_BASE}/send/template"
    try:
        log.info(
            f"🚚 OFD template {template_id} → {cleaned_phone} via {phone_number_id} "
            f"({display_brand}, order {order_id})"
        )
        resp = requests.post(url, data=payload, timeout=15)
        data = resp.json()
        if str(data.get("status")) == "1":
            log.info(f"✅ OFD delivered: {order_id}")
            return True
        log.error(f"❌ OFD rejected ({display_brand}): {data.get('message', data)}")
        return False
    except Exception as e:
        log.error(f"OFD request failed: {e}")
        return False


def get_brand_config(order_id_or_prefix: str) -> dict:
    """Look up the brand config from an order_id or its prefix. Tries the 2-char
    prefix first, then the 1-char prefix (for brands like Rimal 'R'). Defaults to PT (Elara)."""
    oid = order_id_or_prefix or ""
    return BRAND_CONFIG.get(oid[:2]) or BRAND_CONFIG.get(oid[:1]) or BRAND_CONFIG["PT"]


def identify_brand_from_webhook(params: dict) -> str:
    """
    Identify which of the 5 brands a webhook postback came from, using the
    payload WhatChimp actually sends for flow-triggered webhooks.

    Primary signal: `postbackid` — unique per template's confirm button.
    Fallback signal: `whatsapp_bot_username` — the sender phone (digits only).

    Returns the 2-char brand prefix (e.g. "Di") or "" if unidentifiable.
    """
    postback = (params.get("postbackid") or "").strip()
    if postback and postback in POSTBACK_TO_PREFIX:
        return POSTBACK_TO_PREFIX[postback]

    bot_username = params.get("whatsapp_bot_username") or ""
    bot_digits = ''.join(c for c in str(bot_username) if c.isdigit())
    if bot_digits and bot_digits in SENDER_PHONE_TO_PREFIX:
        return SENDER_PHONE_TO_PREFIX[bot_digits]

    return ""

def clean_phone_number(phone: str) -> str:
    """
    Normalize any UAE phone input to canonical `971XXXXXXXXX` (12 digits).
    Handles +971…, 00971…, 971…, 05XXXXXXXX, 0XXXXXXXXX, 5XXXXXXXX and any
    spaces/dashes/parens. Returns the raw digits unchanged if the shape is
    unrecognized so the caller can detect and skip.
    """
    if not phone:
        return ""
    digits = ''.join(c for c in str(phone) if c.isdigit())
    if not digits:
        return ""
    # 00971… → 971…
    if digits.startswith("00"):
        digits = digits[2:]
    # Already canonical
    if digits.startswith("971") and len(digits) == 12:
        return digits
    # Local UAE format with leading 0 (e.g. 0521234567 or 0501234567)
    if digits.startswith("0") and len(digits) == 10:
        return "971" + digits[1:]
    # Local UAE format without the leading 0 (e.g. 521234567)
    if len(digits) == 9 and digits.startswith("5"):
        return "971" + digits
    # 971 + local number that still carries its leading 0 (e.g. 971 0547071211)
    if digits.startswith("9710") and len(digits) == 13:
        return "971" + digits[4:]
    # Unknown shape — return raw digits so caller can log & skip
    return digits


def clean_template_param(value) -> str:
    """Sanitize a value for a WhatsApp template parameter.

    WhatsApp rejects template params containing newline/tab characters or more
    than 4 consecutive spaces. Collapse all whitespace runs to a single space.
    """
    return re.sub(r"\s+", " ", str(value or "")).strip()


def is_valid_msisdn(digits: str) -> bool:
    """True if `digits` is a plausible E.164 subscriber number (8-15 digits).

    Accepts UAE and international numbers alike, so the caller no longer
    restricts sending to 971 only.
    """
    return bool(digits) and digits.isdigit() and 8 <= len(digits) <= 15

def create_or_update_subscriber(
    phone_number: str,
    name: str,
    order_id: str = "",
    brand: str = "",
    phone_number_id: str = DEFAULT_PHONE_NUMBER_ID,
) -> bool:
    """
    Ensures a subscriber exists in WhatChimp and assigns custom fields so
    flow merge tags like #order_id# resolve when the customer taps a button.

    Subscriber records are scoped per `phone_number_id` — the caller must pass
    the brand's own number so pre-sync lands on the correct subscriber list.
    """
    cleaned_phone = clean_phone_number(phone_number)

    # 1. Ensure subscriber exists (camelCase)
    create_url = f"{API_BASE}/subscriber/create"
    create_payload = {
        "apiToken": WHATCHIMP_API_TOKEN,
        "phoneNumberID": phone_number_id,
        "name": name,
        "phoneNumber": cleaned_phone
    }

    try:
        # 'already exists' returns status 0, so we don't gate on this response
        requests.post(create_url, data=create_payload, timeout=10)

        # 2. Assign custom fields (snake_case; custom_fields is a JSON string).
        # RETRY: this endpoint is slow and a single timeout here silently drops
        # order_id, which breaks the confirm-button → CRM-note flow. Retry a few
        # times with a longer timeout before giving up.
        assign_url = f"{API_BASE}/subscriber/chat/assign-custom-fields"
        custom_fields = {
            "order_id": order_id,
            "brand_name": brand
        }
        assign_payload = {
            "apiToken": WHATCHIMP_API_TOKEN,
            "phone_number_id": phone_number_id,
            "phone_number": cleaned_phone,
            "custom_fields": json.dumps(custom_fields)
        }

        last_err = None
        for attempt in range(3):
            if attempt:
                time.sleep(1.5 * attempt)
            try:
                resp = requests.post(assign_url, data=assign_payload, timeout=20)
                data = resp.json()
                if str(data.get("status")) == "1":
                    log.info(f"  ✓ Subscriber metadata synced on {phone_number_id}: {custom_fields}")
                    return True
                last_err = data.get("message")
                log.warning(f"  ⚠️ Custom field sync attempt {attempt + 1}/3 non-success: {last_err}")
            except Exception as e:
                last_err = str(e)
                log.warning(f"  ⚠️ Custom field sync attempt {attempt + 1}/3 error: {e}")
        log.error(f"  ✗ Subscriber sync failed after 3 attempts: {last_err}")
        return False
    except Exception as e:
        log.error(f"  ✗ Subscriber sync failed: {str(e)}")
        return False

# Rejections that will read exactly the same on the thousandth attempt.
#
# All of them say the number cannot be delivered to, which is a fact about the
# order and not about this moment. Everything NOT on this list is treated as
# worth retrying, because the cost of retrying a permanent failure is noise
# and the cost of abandoning a transient one is a lost sale.
PERMANENT_REJECTIONS = (
    "phone number is malformed",
    "invalid phone number",
    "not a valid phone number",
    "recipient phone number not in allowed list",
)


def is_permanent_rejection(message: str) -> bool:
    """Whether WhatChimp's refusal is about the order rather than the moment."""
    m = (message or "").lower()
    return any(p in m for p in PERMANENT_REJECTIONS)


# Refusals about OUR sender rather than the customer. Equally permanent - no
# amount of retrying brings a deleted WhatsApp account back - but the order
# is fine and the fix is a configuration one, so it is worth saying which.
SENDER_FAULTS = (
    "whatsapp account not found",
    "phone number id is invalid",
)


def is_sender_fault(message: str) -> bool:
    """Whether the refusal is about the number WE send from."""
    m = (message or "").lower()
    return any(p in m for p in SENDER_FAULTS)


def brand_config_for(order_id: str) -> tuple[str, dict | None]:
    """
    The order's brand prefix and its BRAND_CONFIG, or (prefix, None) when the
    store has no WhatsApp number set up.

    Two letters first, then one (Rimal is "R"). An unknown order keeps its two
    letters, so AD1005 reads as "AD" in a log line, not "A" - the old lookup
    fell back to one letter even when nothing matched.
    """
    src = order_id or ""
    for prefix in (src[:2], src[:1]):
        if prefix and prefix in BRAND_CONFIG:
            return prefix, BRAND_CONFIG[prefix]
    return src[:2], None


def send_template_message(
    phone_number: str,
    customer_name: str,
    order_id: str,
    total: str = "",
    brand_name: str = "",
    brand_prefix: str = "",
    on_permanent_failure=None,
) -> bool:
    """
    Sends the WhatsApp confirmation template. Routes sender number, template ID,
    and confirm-button QR per brand via BRAND_CONFIG (keyed by order_id prefix).

    Always pre-syncs the subscriber's custom fields against the brand's own
    phone_number_id so the flow's `#order_id#` merge tag resolves on click.

    `on_permanent_failure(reason)` is called when WhatChimp refuses for a
    reason that will not change - a number Meta cannot resolve. The caller
    uses it to stop the order being offered again. It is not called for a
    timeout or an unrecognised refusal: those are retried.

    Returns True when WhatChimp ACCEPTED the message, which is not the same
    as the customer receiving it. Meta decides delivery afterwards and this
    stack never learns the outcome: there is no delivery-receipt webhook and
    no status poll. A red tick in the WhatChimp inbox is a message this
    function already returned True for.
    """
    if not WHATCHIMP_API_TOKEN:
        log.error("Missing WHATCHIMP_API_TOKEN in .env")
        return False

    # Pick brand from explicit prefix arg, else infer from order_id.
    prefix, cfg = brand_config_for(brand_prefix or order_id or "")
    if not cfg:
        log.error(f"No BRAND_CONFIG entry for prefix '{prefix}' (order_id={order_id}) — skipping")
        return False

    phone_number_id   = cfg["phone_number_id"]
    template_id       = cfg["template_id"]
    confirm_button_qr = cfg["confirm_button_qr"]
    display_brand     = brand_name or cfg["brand_display"]

    # Normalize phone and validate as an E.164 number (UAE or international)
    cleaned_phone = clean_phone_number(phone_number)
    if not is_valid_msisdn(cleaned_phone):
        log.error(
            f"Phone '{phone_number}' failed normalization "
            f"(got '{cleaned_phone}') — skipping {order_id}"
        )
        return False

    # Pre-sync so flow webhook can resolve #order_id#
    create_or_update_subscriber(
        phone_number, customer_name, order_id, display_brand, phone_number_id
    )

    url = f"{API_BASE}/send/template"
    payload = {
        "apiToken":        WHATCHIMP_API_TOKEN,
        "phone_number_id": phone_number_id,
        "template_id":     template_id,
        "phone_number":    cleaned_phone,

        # Template body variables (safe to pass even if a template doesn't use name-1)
        "templateVariable-brand-2": clean_template_param(display_brand),
        "templateVariable-id-3":    clean_template_param(order_id),
        "templateVariable-name-1":  clean_template_param(customer_name),

        # Button values — order MUST match the template's button order, or the confirm
        # tap fires the chat-with-human flow (and vice versa). No spaces after comma
        # per WhatChimp API.
        #   legacy templates : [Chat with human, Confirm]
        #   new 442127       : [Process(confirm), Reschedule(chat with human)]  -> confirm_first
        "template_quick_reply_button_values": json.dumps(
            [confirm_button_qr, "YES_START_CHAT_WITH_HUMAN"]
            if cfg.get("confirm_first")
            else ["YES_START_CHAT_WITH_HUMAN", confirm_button_qr],
            separators=(',', ':'),
        ),
    }

    try:
        log.info(
            f"🚀 Send template {template_id} → {cleaned_phone} via {phone_number_id} "
            f"({display_brand}, order {order_id})"
        )
        resp = requests.post(url, data=payload, timeout=15)
        data = resp.json()

        if str(data.get("status")) == "1":
            # Accepted and queued for Meta. NOT delivered - that is decided
            # later and nothing here ever hears the answer, so saying
            # "delivered" would be a claim we cannot support. A red tick in
            # the WhatChimp inbox is Meta refusing it after this point.
            log.info(f"✅ ACCEPTED by WhatChimp: {order_id} queued for sending")
            return True
        else:
            reason = str(data.get("message", data))
            log.error(f"❌ API Rejected ({display_brand}): {reason}")
            if on_permanent_failure:
                # Reported once, here, so the retry loop ends on the first
                # refusal rather than after a day of identical alerts.
                if is_sender_fault(reason):
                    on_permanent_failure(
                        f"Our WhatsApp sender for {display_brand} is not reachable "
                        f"({reason.strip()} - phone_number_id {phone_number_id}). "
                        f"The order is fine; the number needs fixing, then release this."
                    )
                elif is_permanent_rejection(reason):
                    on_permanent_failure(f"{reason} ({cleaned_phone})")
            return False
    except Exception as e:
        log.error(f"Request failed: {e}")
        return False

def _contact_fields_v1(cleaned_phone: str) -> dict:
    """A contact's custom fields from the new platform, {} when unknown."""
    if not cleaned_phone or not WHATCHIMP_API_TOKEN:
        return {}
    try:
        resp = requests.get(
            f"{V1_BASE}/contacts/+{cleaned_phone}",
            headers={"Authorization": f"Bearer {WHATCHIMP_API_TOKEN}"},
            timeout=10,
        )
        if resp.status_code == 200:
            fields = resp.json().get("fields") or {}
            return {k: str(v).strip() for k, v in fields.items() if v not in (None, "")}
        if resp.status_code != 404:
            log.warning(f"  WhatChimp contact lookup {resp.status_code} for {cleaned_phone}")
    except Exception as e:
        log.warning(f"  WhatChimp contact lookup error for {cleaned_phone}: {e}")
    return {}


def order_id_prefix(order_id: str) -> str:
    """'AM5925' -> 'AM', 'VL 525' -> 'VL', 'AM EX 12' -> 'AM'."""
    m = re.match(r"\s*([A-Za-z]+)", order_id or "")
    return m.group(1).upper() if m else ""


def order_id_matches_brands(order_id: str, prefixes) -> bool:
    """True when the order belongs to one of these brands. A contact's order_id
    is shared across brands now, so it can hold another brand's last order."""
    return order_id_prefix(order_id) in {p.upper() for p in prefixes}


def get_subscriber_custom_fields(
    phone_number: str,
    phone_number_id: str = None,
) -> dict:
    """
    Retrieves a subscriber's custom fields from WhatChimp.

    Subscribers are scoped per phone_number_id. If no id is passed, we sweep
    all 5 brand numbers and return the first hit — useful for the webhook
    fallback when we don't yet know which brand the chat_id belongs to.
    Response custom_fields format: "brand_name:Elara,order_id:PT1793"

    On the new platform a contact is one person across every number, so its
    fields come from GET /v1/contacts first and phone_number_id is not needed.
    The old subscriber/get sweep below stays for the old platform.
    """
    cleaned_phone = clean_phone_number(phone_number)
    fields = _contact_fields_v1(cleaned_phone)
    if fields:
        return fields
    url = f"{API_BASE}/subscriber/get"

    # If caller knows the brand, use that single number; otherwise try all 5
    ids_to_try = (
        [phone_number_id]
        if phone_number_id
        else [cfg["phone_number_id"] for cfg in BRAND_CONFIG.values()]
    )

    for pnid in ids_to_try:
        payload = {
            "apiToken":        WHATCHIMP_API_TOKEN,
            "phone_number_id": pnid,
            "phone_number":    cleaned_phone,
            "phoneNumberID":   pnid,
            "phoneNumber":     cleaned_phone,
        }
        try:
            resp = requests.post(url, data=payload, timeout=10)
            data = resp.json()
            if str(data.get("status")) == "1" and data.get("message"):
                subscribers = data["message"]
                if isinstance(subscribers, list) and len(subscribers) > 0:
                    custom_fields_str = subscribers[0].get("custom_fields", "") or ""
                    result = {}
                    for item in custom_fields_str.split(","):
                        if ":" in item:
                            k, v = item.split(":", 1)
                            result[k.strip()] = v.strip()
                    if result:
                        return result
        except Exception as e:
            log.warning(f"  WhatChimp subscriber lookup error on {pnid}: {e}")
    return {}

# ---------------------------------------------------------------------------
# "Pay By Link" payment template (Stripe checkout link). A SEPARATE Meta template
# from the COD confirmation, sent when a customer picks the "Pay By Link" payment
# method at checkout instead of Cash on Delivery.
#
# Template variables are filled at SEND time (same mechanism as the
# abandoned-checkout recovery template): tags fill positionally in body order.
#
# 442126 "payment_link_all" is the COLLECTIVE template that replaced the
# Amara-only 428721 "payment_link_amara". The old one was created under the
# retired portfolio, so the new sender numbers cannot see it at all -- it fails
# as `template name (payment_link_amara) does not exist in en_US`.
#
# The new body inserts a brand line, which pushed every later tag down one:
#
#   Hi #User-Name#,                         -> {{1}}, filled by WhatChimp from
#                                              the subscriber, not passed here
#   Thank you for shopping with #!brand!#.  -> templateVariable-brand-2
#   Amount: AED #!amount!#                  -> templateVariable-amount-3
#   Pay securely here: #!url!#              -> templateVariable-url-4
#
# Only the POSITION binds to {{N}}; the label between the dashes is cosmetic.
# template_id is WhatChimp's INTERNAL id; phone_number_id reuses the brand's
# confirmation sender number (BRAND_CONFIG).
#
# Every brand in the portfolio is listed because the template is collective and
# carries the brand as a variable. What actually gates sending is PAY_LINK_BRANDS
# in .env (Amara today) together with the store having the "Pay By Link" payment
# method enabled in Shopify -- so listing a brand here turns nothing on by
# itself, it only means the routing exists when that gate opens.
# ---------------------------------------------------------------------------
_PAY_LINK_TEMPLATE_ALL = os.getenv("WHATCHIMP_PAYLINK_TEMPLATE_ALL", "442126")

PAY_LINK_CONFIG = {
    prefix: {"template_id": _PAY_LINK_TEMPLATE_ALL}
    # The nine on template 442127 — i.e. the live portfolio. Note VS is Viresta;
    # VX is Virex, which is retired, and must not be here.
    for prefix in ("AM", "AW", "SQ", "WG", "LU", "LN", "O", "VL", "VS", "R", "EL")
}


# New Lune Collection store (2026-11-20) names its orders LN; same Lune number and
# templates as LU, so confirmations and pay-links route exactly as before (OFD: see OFD_CONFIG).
BRAND_CONFIG["LN"] = BRAND_CONFIG["LU"]


def paylink_phone_or_none(phone_number: str) -> str | None:
    """The number normalised for a paylink send, or None if it is not a number.

    Any country, exactly like the COD confirmation path: a Stripe link is a URL
    and the card behind it needs no particular passport, so where the customer's
    phone happens to be registered was never a reason to withhold one. AM4996
    was a South African customer on a UAE-only check; the order was fine, the
    check was wrong.

    Only a genuinely unusable number (empty, or not a plausible E.164 subscriber
    number) returns None. Callers check this BEFORE minting a payment link so a
    dud number costs nothing rather than a link per poll.
    """
    cleaned = clean_phone_number(phone_number)
    return cleaned if is_valid_msisdn(cleaned) else None


def get_pay_link_config(order_id_or_prefix: str) -> dict | None:
    """Resolve pay-by-link routing (pnid + payment template_id) or None.

    Two-char prefix first, then one-char, the same fallback get_brand_config
    uses -- Orlento is "O" and Rimal is "R", so a [:2] lookup alone reads them
    as "O1"/"R1" and finds nothing.
    """
    oid = order_id_or_prefix or ""
    prefix = oid[:2] if oid[:2] in PAY_LINK_CONFIG else oid[:1]
    cfg = PAY_LINK_CONFIG.get(prefix)
    brand = BRAND_CONFIG.get(prefix)
    if not cfg or not brand:
        return None
    return {
        "phone_number_id": brand["phone_number_id"],
        "template_id": cfg["template_id"],
        "brand_display": brand["brand_display"],
    }


def send_payment_link_template(
    phone_number: str,
    customer_name: str,
    order_id: str,
    amount: str,
    pay_url: str,
    brand_prefix: str = "",
) -> bool:
    """Send the 'Pay By Link' template carrying a Stripe checkout link.

    Ensures the subscriber exists (name set) so #User-Name# resolves, then sends
    template PAY_LINK_CONFIG[prefix] with brand + amount + url variables.
    Returns True only on WhatChimp status == "1".
    """
    if not WHATCHIMP_API_TOKEN:
        log.error("Missing WHATCHIMP_API_TOKEN in .env")
        return False

    prefix = (brand_prefix or order_id or "")[:2]
    cfg = get_pay_link_config(prefix)
    if not cfg:
        log.error(f"No PAY_LINK_CONFIG for prefix '{prefix}' (order {order_id}) - skipping paylink")
        return False

    phone_number_id = cfg["phone_number_id"]
    template_id = cfg["template_id"]
    display_brand = cfg["brand_display"]

    cleaned_phone = paylink_phone_or_none(phone_number)
    if not cleaned_phone:
        log.error(
            f"Phone '{phone_number}' failed normalization "
            f"(got '{clean_phone_number(phone_number)}') - skipping paylink {order_id}"
        )
        return False

    # Ensure subscriber exists + name set so #User-Name# resolves. Also syncs
    # order_id/brand custom fields (harmless; matches the confirmation flow).
    create_or_update_subscriber(phone_number, customer_name, order_id, display_brand, phone_number_id)

    url = f"{API_BASE}/send/template"
    payload = {
        "apiToken":        WHATCHIMP_API_TOKEN,
        "phone_number_id": phone_number_id,
        "template_id":     template_id,
        "phone_number":    cleaned_phone,
        # Positions, not labels, bind to {{N}}. {{1}} is #User-Name#, which
        # WhatChimp fills from the subscriber synced just above; it is passed
        # anyway so the greeting still renders if that lookup ever comes back
        # empty, exactly as the confirmation sender does.
        "templateVariable-name-1":   clean_template_param(customer_name),
        "templateVariable-brand-2":  clean_template_param(display_brand),
        "templateVariable-amount-3": clean_template_param(amount),
        "templateVariable-url-4":    clean_template_param(pay_url),
    }
    try:
        log.info(
            f"Paylink template {template_id} -> {cleaned_phone} via {phone_number_id} "
            f"({display_brand}, order {order_id})"
        )
        resp = requests.post(url, data=payload, timeout=15)
        data = resp.json()
        if str(data.get("status")) == "1":
            log.info(f"Paylink delivered: {order_id}")
            return True
        log.error(f"Paylink rejected ({display_brand}): {data.get('message', data)}")
        return False
    except Exception as e:
        log.error(f"Paylink request failed: {e}")
        return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("WhatChimp DEFINITIVE Client Ready.")
