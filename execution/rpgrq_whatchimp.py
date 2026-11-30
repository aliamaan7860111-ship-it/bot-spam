"""
WhatChimp client for the RPGRQ Leads Bot.

Only two endpoints used:
  - POST /subscriber/chat/assign-to-team-member   (round-robin assignment)
  - POST /get/conversation                        (fetch last message to read agent_name)
"""

import os
import json
import logging
from pathlib import Path
from typing import Optional
import httpx
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

log = logging.getLogger("rpgrq.whatchimp")

# Leads look up conversations and assign agents where the agents work. While the
# new workspace is in shadow mode (until the 2026-11-30 switch) that is still the
# old platform, so WHATCHIMP_LEADS_API_TOKEN / WHATCHIMP_LEADS_BASE_URL can point
# these two calls at it while every sender has moved. Remove both at the switch.
WHATCHIMP_API_TOKEN = (os.getenv("WHATCHIMP_LEADS_API_TOKEN") or os.getenv("WHATCHIMP_API_TOKEN", "")).strip()
# WhatChimp moved platforms; the old host stops on 2026-11-30. The host is one
# setting, WHATCHIMP_BASE_URL (e.g. https://api.whatchimp.com/api/v1), switched
# together with the new WHATCHIMP_API_TOKEN (a "Key for old platform code").
API_BASE = (os.getenv("WHATCHIMP_LEADS_BASE_URL")
            or os.getenv("WHATCHIMP_BASE_URL", "https://app.whatchimp.com/api/v1")).rstrip("/") + "/whatsapp"

# ────────────────────────────────────────────────────────────
# Brand / phone_number_id mapping
# ────────────────────────────────────────────────────────────
# Canonical brand names are ALL CAPS to match existing Notion options.
# Webhook payloads send whatsapp_bot_name in TitleCase (e.g. "Virex UAE"),
# so we normalize via this alias map.
# The CRM "Source (Store)" model = exactly 5 labels:
#   Amara / Rimal / Dialo (individual numbers)
#   Customer Care        (shared number — stores: Orlento, Velix, Lune)
#   Shopping Assistance  (shared number — stores: Elara, Diwan, Pelvini, Viresta)
# Every pnid a customer might be on (new + old) resolves to one of these 5.
BRAND_BY_PHONE_ID = {
    # --- 2026-09 Saudi portfolio: nine stores on their OWN numbers -------------
    # Each number serves exactly one store, so leads resolve to that brand.
    "1253320094539905": "Amara",               # Amara's Room
    "1199932539879999": "Amara's Watches",
    "1397321910124444": "Rimal",
    "1327104710486442": "Orlento",
    "1268960389639645": "Saqr",
    "1234704216403689": "Lune",
    "1306342719226934": "Velix",
    "1354836361042768": "Wrist Gallery",
    "1260047933866516": "Viresta",
    # --- 2026-10 campaign numbers --------------------------------------------
    # Direct click-to-WhatsApp ad campaigns, one per store. They resolve to the
    # SAME brand as that store's checkout number on purpose: the store is the
    # store. What separates them is `whatsapp_numbers.lead_source` in GRQ OS,
    # which is keyed on these ids.
    "1381222078405551": "Amara",                # +966 57 258 5689, campaign
    "1307625215775108": "Lune",                 # +966 57 144 2240, campaign
    # 2026-11-12: Layali's own number (WhatChimp "UAE Shopping"), mainly ads.
    "1219755847895209": "Layali",               # +966 57 113 6064, campaign
    # 2026-11-30: Dalal UAE's own number. Also named "UAE Shopping" in WhatChimp,
    # so it must resolve by number (checked before the name alias, which is Layali).
    "1298231630040402": "Dalal",                # +966 57 098 2335
    # --- legacy numbers (kept: customers may still be on them) ----------------
    # A SHARED number cannot identify the store, so these must keep the grouped
    # label. Do not "upgrade" them to a per-brand label.
    "1309764938876096": "Amara",               # Amara, previous number
    "1045332455333591": "Amara",               # Amara, oldest number
    "1223004617567784": "Rimal",               # Rimal, previous number
    "1304894276030064": "Dialo",               # Dialo new
    "1002123586328400": "Dialo",               # Dialo old
    "1148388868368542": "Customer Care",       # shared: Orlento/Velix/Lune — ambiguous
    "1138942462625909": "Customer Care",       # old Lune number folds in
    "1238071629387272": "Shopping Assistance", # shared: Elara/Diwan/Pelvini (+Viresta before it split)
    "1031340813395459": "Shopping Assistance", # old Elara number folds in
}

# The new platform's events name the number (`channel.phone`), not its Meta
# phone_number_id. Every number we resolve a brand from, so a new-format event
# lands on the same brand as the old webhooks did. Digits only, no "+".
NUMBER_TO_PHONE_ID = {
    "966570280888": "1253320094539905",   # Amara's Room
    "966570935924": "1199932539879999",   # Amara's Watches (Jewara shares it)
    "966570864539": "1397321910124444",   # Rimal
    "966570060432": "1327104710486442",   # Orlento
    "966571749720": "1268960389639645",   # Saqr
    "966570990638": "1234704216403689",   # Lune (old and new store)
    "966571948638": "1306342719226934",   # Velix
    "966572517079": "1354836361042768",   # Wrist Gallery
    "966572862912": "1260047933866516",   # Viresta
    "966572585689": "1381222078405551",   # Amara, campaign
    "966571442240": "1307625215775108",   # Lune, campaign
    "966571136064": "1219755847895209",   # Layali
    "966570982335": "1298231630040402",   # Dalal UAE
    "966572141803": "1304894276030064",   # Dialo
    "966571807079": "1238071629387272",   # Shopping Assistance (Elara/Diwan/Pelvini)
    "971521179533": "1031340813395459",   # old Elara number
}


def phone_id_for_number(number: str) -> str:
    """Meta's phone_number_id for one of our numbers, or "" when we don't know it."""
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    return NUMBER_TO_PHONE_ID.get(digits, "")


BRAND_ALIASES = {
    "amara": "Amara", "amaras room": "Amara", "amara's room": "Amara",
    "amaras room dubai": "Amara", "amara's room dubai": "Amara",
    # The campaign bot is named "Amara Room" - no apostrophe, no "s". That one
    # spelling was missing, and it is the one the live bot sends.
    "amara room": "Amara",
    "rimal": "Rimal", "rimal uae": "Rimal",
    "dialo": "Dialo", "dialo uae": "Dialo",
    # Stores that now have their OWN number resolve to their own label. bot_id is
    # checked BEFORE bot_name, so a lead arriving on an old shared bot still lands
    # on the grouped label via WHATCHIMP_BOT_ID_TO_BRAND below.
    "lune": "Lune", "lune collection": "Lune",
    "orlento": "Orlento", "orlento uae": "Orlento",
    "velix": "Velix", "velix uae": "Velix",
    "viresta": "Viresta", "viresta uae": "Viresta",
    "amaras watches": "Amara's Watches", "amara's watches": "Amara's Watches",
    "saqr": "Saqr", "saqr uae": "Saqr",
    # Layali (2026-11-12). Its WhatChimp bot is named "UAE Shopping"; its bot_id
    # goes in WHATCHIMP_BOT_ID_TO_BRAND once the first inbound reports it.
    "layali": "Layali", "layali uae": "Layali", "uae shopping": "Layali",
    "dalal": "Dalal", "dalal uae": "Dalal",
    "wrist gallery": "Wrist Gallery", "wrist gallery uae": "Wrist Gallery",
    # The live bot is misspelled "Wirst Gallery Dubai" — matched here so the label
    # stays correct even if that bot's id changes. Fix the name in WhatChimp too.
    "wirst gallery dubai": "Wrist Gallery", "wirst gallery": "Wrist Gallery",
    "wrist gallery dubai": "Wrist Gallery",
    # Grouped labels — still correct for the shared numbers behind them.
    "customer care": "Customer Care",
    # Shopping Assistance group (Elara / Diwan / Pelvini still share one number)
    "shopping assistance": "Shopping Assistance",
    "elara": "Shopping Assistance", "elara uae": "Shopping Assistance",
    "diwan": "Shopping Assistance", "pelvini": "Shopping Assistance",
}

# Primary source of truth: whatsapp_bot_id (stable, unique per WhatChimp bot).
# bot_id wins over bot_name — important for the old Elara bot, which is literally
# NAMED "Customer Care" in WhatChimp but belongs to the Shopping Assistance group.
# New-number bot_ids are TBD (capture from first inbound and add here).
WHATCHIMP_BOT_ID_TO_BRAND = {
    # --- 2026-09 Saudi portfolio -------------------------------------------
    # These nine MUST be resolved by bot_id: their inbound payloads carry no
    # phone_number_id, and WhatChimp reuses display names across brands — four
    # bots are called "Customer Care" and three "Shopping Care". Resolving by
    # name collapsed all nine onto one source, which (via the one-ticket-per
    # phone+source rule) merged a customer's nine messages into a single ticket.
    # bot_id is checked first, so it overrides the ambiguous names.
    # Mapped from the 2026-09-14 23:24-23:37 walk-through, anchored on the two
    # self-identifying bots: 460585 "Amara's Room" (1st) and 460575
    # "Wirst Gallery Dubai" (3rd) both matched their expected position.
    "460585": "Amara",            # Amara's Room      (bot named "Amara's Room")
    # --- 2026-10 campaign numbers -------------------------------------------
    # Click-to-WhatsApp ad campaigns. Same brand as the store's checkout
    # number on purpose; whatsapp_numbers.lead_source in GRQ OS is what tells
    # the two kinds of conversation apart.
    "475155": "Amara",            # +966 57 258 5689, campaign (bot "Amara Room")
    "460576": "Amara's Watches",  #                   (bot named "Customer Care")
    "460575": "Wrist Gallery",    #                   (bot named "Wirst Gallery Dubai" [sic])
    "460584": "Viresta",          #                   (bot named "Shopping Care")
    "460580": "Velix",            #                   (bot named "Shopping Care")
    "460586": "Lune",             #                   (bot named "Shopping Care")
    "460583": "Saqr",             #                   (bot named "Customer Care")
    "460579": "Orlento",          #                   (bot named "Customer Care")
    "460577": "Rimal",            #                   (bot named "Customer Care")
    # --- legacy bots --------------------------------------------------------
    "382073": "Dialo",               # old Dialo
    "382036": "Amara",               # old Amara
    "352261": "Shopping Assistance", # old Elara bot (named "Customer Care" in WC)
    "382778": "Customer Care",       # old Lune bot (Customer Care group)
}


# Canonical source labels the CRM expects. Anything outside this set that shows
# up as a resolved source means a new bot name/id we haven't mapped yet.
CANONICAL_SOURCES = {
    # Per-brand (own number since the 2026-09 Saudi portfolio migration)
    "Amara", "Amara's Watches", "Rimal", "Orlento", "Saqr",
    "Lune", "Velix", "Wrist Gallery", "Viresta", "Dialo", "Layali", "Dalal",
    # Still grouped: Elara / Diwan / Pelvini share one number, and legacy shared
    # numbers can't be resolved to a single store.
    "Customer Care", "Shopping Assistance",
}

# Deliberately NOT tracked (Virex is not a store). Leads matching these are
# acknowledged (200) and dropped — no ticket, no assignment, no error alert.
IGNORED_BOT_IDS = {"381990"}                # old Virex WhatChimp bot
IGNORED_PHONE_IDS = {"1073890042476443"}    # Virex number
IGNORED_NAME_SUBSTRINGS = ("virex",)


def is_ignored(bot_id: str, bot_name: str, phone_id: str = "") -> bool:
    """True for sources we intentionally don't track (e.g. Virex)."""
    if bot_id and str(bot_id).strip() in IGNORED_BOT_IDS:
        return True
    if phone_id and str(phone_id).strip() in IGNORED_PHONE_IDS:
        return True
    name = (bot_name or "").strip().lower()
    return any(s in name for s in IGNORED_NAME_SUBSTRINGS)


def bot_id_to_brand(bot_id: str) -> Optional[str]:
    if not bot_id:
        return None
    return WHATCHIMP_BOT_ID_TO_BRAND.get(str(bot_id).strip())


def resolve_source(bot_id: str, bot_name: str, phone_id: str = "") -> str:
    """
    Best-effort CRM 'Source (Store)' label. NEVER returns None — a lead must
    never be dropped for want of a clean brand. Resolution order:
      1. whatsapp_bot_id  -> brand           (stable, unique per bot)
      2. phone_number_id  -> brand           (authoritative: 1:1 per store)
      3. whatsapp_bot_name -> alias          (clean label, but names can be stale)
      4. bot_id treated as phone_id          (legacy payload shape)
      5. raw bot_name                        (preserved so we can map it later)
      6. "Unknown"                           (last resort — still captured)

    pnid is checked BEFORE bot_name as of the 2026-09 migration: every new store
    has its own number, so BRAND_BY_PHONE_ID identifies the store exactly, whereas
    a bot's display name may be generic or reused. For legacy SHARED numbers the
    pnid returns the same grouped label the alias would, so nothing regresses.
    """
    return (
        bot_id_to_brand(bot_id)
        or (phone_id_to_brand(phone_id) if phone_id else None)
        or normalize_brand(bot_name)
        or phone_id_to_brand(bot_id)
        or (bot_name.strip() if bot_name and bot_name.strip() else None)
        or "Unknown"
    )


def normalize_brand(raw: str) -> Optional[str]:
    """Map a webhook whatsapp_bot_name to a canonical brand, or None if unknown."""
    if not raw:
        return None
    key = raw.strip().lower()
    return BRAND_ALIASES.get(key)


def phone_id_to_brand(phone_id: str) -> Optional[str]:
    return BRAND_BY_PHONE_ID.get(phone_id)


def brand_to_phone_id(brand: str) -> Optional[str]:
    for pid, b in BRAND_BY_PHONE_ID.items():
        if b == brand:
            return pid
    return None


def brand_to_phone_ids(brand: str) -> list:
    """
    ALL phone_number_ids for a brand (new listed first, then old). During the
    number migration a brand has two live numbers; a given customer sits on
    exactly one. Callers try each until the subscriber/conversation is found,
    so assignment + reply-tracking work regardless of which number they use.
    """
    return [pid for pid, b in BRAND_BY_PHONE_ID.items() if b == brand]


def phone_id_candidates(brand: str, payload_phone_id: str = "") -> list:
    """Ordered, de-duped pnid candidates: the payload's own pnid first (most
    accurate), then every pnid mapped to the brand."""
    out = []
    for pid in ([payload_phone_id] if payload_phone_id else []) + brand_to_phone_ids(brand):
        if pid and pid not in out:
            out.append(pid)
    return out


# ────────────────────────────────────────────────────────────
# API calls
# ────────────────────────────────────────────────────────────

async def assign_to_team_member(
    client: httpx.AsyncClient,
    phone_number_id: str,
    phone_number: str,
    team_member_id: int,
) -> bool:
    """Assign a chat to a team member. Returns True on success."""
    url = f"{API_BASE}/subscriber/chat/assign-to-team-member"
    payload = {
        "apiToken": WHATCHIMP_API_TOKEN,
        "phone_number_id": phone_number_id,
        "phone_number": phone_number,
        "team_member_id": team_member_id,
    }
    try:
        resp = await client.post(url, data=payload, timeout=15)
        data = resp.json()
        if str(data.get("status")) == "1":
            return True
        # Non-fatal: the Notion round-robin assignment already happened; this is
        # only the WhatChimp-side chat routing. Common during migration when a
        # customer is on an old number whose pnid we don't have. Warn, don't alert.
        log.warning(f"assign-to-team-member non-success (non-fatal): {data}")
        return False
    except Exception as e:
        log.warning(f"assign-to-team-member({phone_number}, {team_member_id}) failed (non-fatal): {e}")
        return False


async def get_latest_message(
    client: httpx.AsyncClient,
    phone_number_id: str,
    phone_number: str,
) -> Optional[dict]:
    """
    Fetch the most recent message from /get/conversation.
    Returns the message dict (with sender, agent_name, conversation_time)
    or None on failure/empty.
    """
    url = f"{API_BASE}/get/conversation"
    payload = {
        "apiToken": WHATCHIMP_API_TOKEN,
        "phone_number_id": phone_number_id,
        "phone_number": phone_number,
        "limit": 5,
        "offset": 0,
    }
    try:
        resp = await client.post(url, data=payload, timeout=20)
        data = resp.json()
    except Exception as e:
        log.error(f"get/conversation({phone_number}) failed: {e}")
        return None

    if str(data.get("status")) != "1":
        return None

    msg_data = data.get("message")
    if msg_data is None:
        return None

    # WhatChimp's PHP API returns this in several shapes; normalize.
    if isinstance(msg_data, str):
        try:
            msg_data = json.loads(msg_data)
        except Exception:
            return None

    if isinstance(msg_data, dict):
        if all(isinstance(k, str) and k.isdigit() for k in msg_data.keys()):
            msgs = list(msg_data.values())
        else:
            msgs = [msg_data]
    elif isinstance(msg_data, list):
        msgs = msg_data
    else:
        return None

    valid = [m for m in msgs if isinstance(m, dict)]
    if not valid:
        return None

    # Sort newest first
    valid.sort(key=lambda m: m.get("conversation_time", ""), reverse=True)
    return valid[0]


async def get_latest_message_any(
    client: httpx.AsyncClient,
    phone_ids: list,
    phone_number: str,
):
    """Try each candidate pnid; return (pnid, latest_message) for the first that
    has any conversation history. Handles a customer sitting on the old number
    of a brand that also has a new number. Returns (None, None) if none match."""
    for pid in phone_ids:
        msg = await get_latest_message(client, pid, phone_number)
        if msg:
            return pid, msg
    return None, None


async def assign_to_team_member_any(
    client: httpx.AsyncClient,
    phone_ids: list,
    phone_number: str,
    team_member_id: int,
) -> Optional[str]:
    """Try to assign on each candidate pnid; return the pnid that succeeded (the
    number the subscriber actually lives on), or None if every attempt failed."""
    for pid in phone_ids:
        if await assign_to_team_member(client, pid, phone_number, team_member_id):
            return pid
    return None
