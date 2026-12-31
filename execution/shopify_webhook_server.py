import os
import sys
import json
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
import httpx
from dotenv import load_dotenv

# Resolve project root and load env
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(PROJECT_ROOT / ".tmp" / "shopify_webhook.log", encoding="utf-8")
    ]
)
log = logging.getLogger("shopify_webhook")

# Centralized error reporting. MUST come AFTER basicConfig — installing a root
# handler first makes basicConfig a no-op and silences all stdout/file logging.
import error_reporter
import order_dedup
import shopify_token
import cutover
import grq_os_ingest
error_reporter.install("shopify-webhook", host="gcp-vm")

# Configurations
NOTION_API_KEY = os.getenv("NOTION_API_KEY", "").strip()
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID", "").strip()
# Default to the ALL ORDERS data source ID we queried
DATA_SOURCE_ID = os.getenv("NOTION_DATA_SOURCE_ID", "2ebc320e-ba59-80b9-b23e-000beb542ac8").strip()
PORT = int(os.getenv("SHOPIFY_WEBHOOK_PORT", "8085"))

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"

HEADERS = {
    "Authorization": f"Bearer {NOTION_API_KEY}",
    "Notion-Version": NOTION_VERSION,
    "Content-Type": "application/json",
}

# Bounded memory cache to prevent rapid concurrent duplicates of the exact same event
_recently_processed_order_ids = set()

# Ensure temp directory exists
(PROJECT_ROOT / ".tmp").mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Notion Database API Queries
# ---------------------------------------------------------------------------

async def find_order_by_id(client: httpx.AsyncClient, order_id: str) -> bool:
    """Query Notion to check if an order with the same ORDER ID already exists."""
    url = f"{NOTION_API_BASE}/data_sources/{DATA_SOURCE_ID}/query"
    payload = {
        "filter": {
            "property": "ORDER ID",
            "title": {"equals": order_id.strip()}
        },
        "page_size": 1
    }
    try:
        resp = await client.post(url, headers=HEADERS, json=payload, timeout=15)
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return len(results) > 0
    except Exception as e:
        log.error(f"Error checking order ID {order_id} in Notion: {e}")
        # Return False to avoid blocking order creation on Notion query errors,
        # but in a critical production system we might want to fail-safe.
        return False

async def find_recent_duplicate(client: httpx.AsyncClient, customer_name: str, ip_address: str) -> bool:
    """
    Check if an order with the same customer name and IP address was created
    in the database within the last 5 minutes.
    """
    if not customer_name or not ip_address:
        return False
        
    # 5 minutes ago in ISO format
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    
    url = f"{NOTION_API_BASE}/data_sources/{DATA_SOURCE_ID}/query"
    payload = {
        "filter": {
            "and": [
                {
                    "property": "CUSTOMER NAME",
                    "rich_text": {"equals": customer_name.strip()}
                },
                {
                    "property": "IP ADDRESS",
                    "rich_text": {"equals": ip_address.strip()}
                },
                {
                    "timestamp": "created_time",
                    "created_time": {"on_or_after": cutoff_iso}
                }
            ]
        },
        "page_size": 1
    }
    try:
        resp = await client.post(url, headers=HEADERS, json=payload, timeout=15)
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return len(results) > 0
    except Exception as e:
        log.error(f"Error checking rapid duplicates for {customer_name} / {ip_address} in Notion: {e}")
        return False

async def create_notion_order(client: httpx.AsyncClient, properties: dict) -> bool:
    """Insert a new page into the Notion data source."""
    url = f"{NOTION_API_BASE}/pages"
    payload = {
        "parent": {
            "type": "data_source_id",
            "data_source_id": DATA_SOURCE_ID
        },
        "properties": properties
    }
    try:
        resp = await client.post(url, headers=HEADERS, json=payload, timeout=20)
        resp.raise_for_status()
        log.info(f"Successfully created order page in Notion: {resp.json().get('id')}")
        return True
    except Exception as e:
        log.error(f"Failed to create order page in Notion: {e}")
        if hasattr(e, 'response') and e.response:
            log.error(f"Notion response error details: {e.response.text}")
        return False

# ---------------------------------------------------------------------------
# Request Parser and Mapper
# ---------------------------------------------------------------------------

# Store prefix mappings based on database formats
DOMAIN_TO_PREFIX = {
    "amara": "AM",
    "ghu1xv-x0": "AM",       # Amara
    "virex": "VX",
    "3wawhe-zf": "VX",       # Virex
    "chronova": "VX",        # Chronova (Virex)
    "e01b04-bv": "VX",       # Chronova new store (2026-08)
    "elara": "PT",
    "vner5g-2p": "PT",       # Elara (old store, retired)
    "njya1e-uz": "E",        # Elara (new store, E-prefix)
    "rimal": "R",
    "1jrhmy-ep": "R",        # Rimal
    "orlento": "O",
    "wv0sxe-me": "O",        # Orlento
    "dialo": "Di",
    "tr00cx-kz": "Di",       # Dialo
    "lune": "LU",
    "xe6vwe-4q": "LU",       # Lune
    "viresta": "VS",
    "r0h0yn-ku": "VS",        # Viresta
    "diwan": "DX",
    "wq2usc-du": "DX",        # Diwan
    "velix": "VL",
    "g1ynuh-q0": "VL",        # Velix
    "jagi40-rc": "SQ",        # SAQR
    "9wmkfq-00": "AW",        # Amara's Watches
    "cthip4-0m": "WG",        # Wrist Gallery
    "zft5jj-0u": "JW",        # Jewara
    "kygazx-ra": "LN",        # Lune Collection NEW store (2026-11-20; old xe6vwe-4q stays LU)
    "c5uwpy-u7": "AD",        # Al Dana
    "6mwxki-w1": "DL",        # Dalal UAE (2026-11-30)
    "ujpmdz-sz": "EL"         # Elara UAE NEW store (2026-12-14; old njya1e-uz stays E)
}

def get_store_prefix(path: str, headers: dict) -> str:
    """Determine the store prefix from query params (store=XX) or shop domain headers."""
    # 1. Query Param check
    if "?" in path:
        query = path.split("?", 1)[1]
        for pair in query.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.lower() == "store":
                    return v.upper().strip()
    
    # 2. Domain header check
    domain = headers.get("x-shopify-shop-domain", "").lower()
    if domain:
        for keyword, prefix in DOMAIN_TO_PREFIX.items():
            if keyword in domain:
                return prefix
                
    # Fallback default
    return "PT"

# Formatting rules for each store to strip specific prefix/suffix and map to target CRM format.
BRAND_FORMATTING = {
    "AM": {
        "strip_prefixes": ["AM"],
        "strip_suffixes": ["777"],
        "crm_prefix": "AM"
    },
    "O": {
        "strip_prefixes": ["O"],
        "strip_suffixes": [],
        "crm_prefix": "O"
    },
    "VX": {
        "strip_prefixes": [],
        "strip_suffixes": [],
        "crm_prefix": "C"
    },
    "R": {
        "strip_prefixes": ["RM"],
        "strip_suffixes": ["6"],
        "crm_prefix": "R"
    },
    "PT": {
        "strip_prefixes": ["SHD"],
        "strip_suffixes": ["767"],
        "crm_prefix": "PT"
    },
    "PV": {
        "strip_prefixes": ["PV23"],
        "strip_suffixes": ["232"],
        "crm_prefix": "PV"
    },
    "Di": {
        "strip_prefixes": ["Di"],
        "strip_suffixes": [],
        "crm_prefix": "Di"
    },
    "LU": {
        "strip_prefixes": ["LN7"],
        "strip_suffixes": ["76"],
        "crm_prefix": "LU"
    },
    "VS": {
        "strip_prefixes": ["7"],
        "strip_suffixes": ["76"],
        "crm_prefix": "VS"
    },
    "DX": {
        "strip_prefixes": ["D"],
        "strip_suffixes": ["28"],
        "crm_prefix": "DX"
    },
    "VL": {
        "strip_prefixes": ["V1"],
        "strip_suffixes": [],
        "crm_prefix": "VL"
    },
    "E": {  # Elara new store: "#E12347" -> strip "E" + trailing "7" -> "E1234"
        "strip_prefixes": ["E"],
        "strip_suffixes": ["7"],
        "crm_prefix": "E"
    },
    "SQ": {  # SAQR: "#SQ21002" -> strip "SQ2" prefix -> "1002" -> "SQ1002"
        "strip_prefixes": ["SQ2"],
        "strip_suffixes": [],
        "crm_prefix": "SQ"
    },
    "AW": {  # Amara's Watches: "#AW100334" -> strip "AW" + trailing "34" -> "AW1003"
        "strip_prefixes": ["AW"],
        "strip_suffixes": ["34"],
        "crm_prefix": "AW"
    },
    "WG": {  # Wrist Gallery: "#WG100111" -> strip "WG" + trailing "11" -> "WG1001"
        "strip_prefixes": ["WG"],
        "strip_suffixes": ["11"],
        "crm_prefix": "WG"
    },
    "JW": {  # Jewara: "#JW10018" -> strip "JW" + trailing "8" -> "JW1001"
        "strip_prefixes": ["JW"],
        "strip_suffixes": ["8"],
        "crm_prefix": "JW"
    },
    "LN": {  # Lune Collection new store: "#LN7100176" -> strip "LN7" + trailing "76" -> "LN1001"
        "strip_prefixes": ["LN7"],
        "strip_suffixes": ["76"],
        "crm_prefix": "LN"
    },
    "AD": {  # Al Dana: "#D181001" -> strip "D18" -> "AD1001"
        "strip_prefixes": ["D18"],
        "strip_suffixes": [],
        "crm_prefix": "AD"
    },
    "DL": {  # Dalal UAE: "#DAL10029" -> strip "DAL" + trailing "9" -> "DL1002"
        # (store format is prefix "#DAL", suffix "9"; its first order predates
        # that and is plain "#1001" -> "DL1001", which has neither to strip)
        "strip_prefixes": ["DAL"],
        "strip_suffixes": ["9"],
        "crm_prefix": "DL"
    },
    "EL": {  # Elara UAE new store (2026-12-14): "#E11005237" -> strip "E1" + "237" -> "EL1005"
        # (store format is prefix "#E1", suffix "237" since order 1003)
        "strip_prefixes": ["E1"],
        "strip_suffixes": ["237"],
        "crm_prefix": "EL"
    }
}

def parse_shopify_order(payload: dict, prefix: str) -> dict:
    """Extract and map relevant fields from Shopify order JSON payload and apply store prefix."""
    raw_name = str(payload.get("name") or payload.get("id") or "").strip()
    
    # Format order ID according to CRM requirement: prefix + order_number (e.g. AM1234)
    clean_name = raw_name.lstrip('#').strip()
    
    # Apply store-specific formatting rules (strip prefixes/suffixes and apply target CRM prefix)
    cfg = BRAND_FORMATTING.get(prefix)
    if cfg:
        crm_prefix = cfg["crm_prefix"]
        
        # 1. Strip prefix if present (case-insensitive)
        for pfx in cfg["strip_prefixes"]:
            if clean_name.upper().startswith(pfx.upper()):
                clean_name = clean_name[len(pfx):].strip()
                break
                
        # 2. Strip suffix if present (case-insensitive)
        for sfx in cfg["strip_suffixes"]:
            if clean_name.upper().endswith(sfx.upper()):
                clean_name = clean_name[:-len(sfx)].strip()
                break
                
        order_id = f"{crm_prefix}{clean_name}"
    else:
        # Fallback if prefix is not configured
        if clean_name.upper().startswith(prefix.upper()):
            order_id = clean_name
        else:
            order_id = f"{prefix}{clean_name}"


    
    # Customer Info
    customer = payload.get("customer") or {}
    shipping = payload.get("shipping_address") or {}
    billing = payload.get("billing_address") or {}
    
    customer_name = (
        shipping.get("name") or 
        f"{customer.get('first_name', '')} {customer.get('last_name', '')}".strip() or
        billing.get("name") or 
        "Unknown Customer"
    ).strip()
    
    phone = (
        shipping.get("phone") or 
        customer.get("phone") or 
        billing.get("phone") or 
        ""
    ).strip()
    
    email = (
        customer.get("email") or 
        payload.get("email") or 
        ""
    ).strip()
    
    # Address details
    addr_parts = [
        shipping.get("address1") or billing.get("address1") or "",
        shipping.get("address2") or billing.get("address2") or "",
        shipping.get("city") or billing.get("city") or "",
        shipping.get("province") or billing.get("province") or "",
        shipping.get("country") or billing.get("country") or "",
        shipping.get("zip") or billing.get("zip") or ""
    ]
    full_address = ", ".join(p.strip() for p in addr_parts if p.strip())
    
    # Line Items formatting: "Product A x 2, Product B x 1"
    items = payload.get("line_items") or []
    item_parts = []
    for item in items:
        title = item.get("title") or "Unknown Product"
        qty = item.get("quantity") or 1
        item_parts.append(f"{title} x {qty}")
    item_qty_str = ", ".join(item_parts)
    
    # Totals
    total_price = payload.get("total_price") or "0.00"
    currency = payload.get("currency") or "AED"
    total_str = f"{total_price} {currency}"

    # Payment method (gateway). Used to route "Pay By Link" orders to the
    # Stripe payment-link flow instead of the COD confirmation. Manual methods
    # surface in payment_gateway_names (a list); `gateway` is often empty, so
    # prefer the list and fall back to gateway.
    _pgn = payload.get("payment_gateway_names") or []
    payment_method = (
        (_pgn[0] if isinstance(_pgn, list) and _pgn else payload.get("gateway")) or ""
    ).strip()
    
    # IP & Source
    ip_address = str(payload.get("browser_ip") or "").strip()
    source_url = str(payload.get("order_status_url") or "").strip()
    created_at = payload.get("created_at") or datetime.now(timezone.utc).isoformat()
    
    return {
        "order_id": order_id,
        "customer_name": customer_name,
        "phone": phone,
        "email": email,
        "full_address": full_address,
        "item_qty": item_qty_str,
        "total": total_str,
        "total_price": total_price,
        "ip_address": ip_address,
        "source_url": source_url,
        "created_at": created_at,
        "payment_method": payment_method
    }

def build_notion_properties(data: dict) -> dict:
    """Build Notion API properties object from parsed order data."""
    now_iso = datetime.now(timezone.utc).isoformat()
    
    try:
        total_val = float(data.get("total_price") or "0.00")
    except ValueError:
        total_val = 0.0

    props = {
        "ORDER ID": {
            "title": [{"text": {"content": data["order_id"]}}]
        },
        "CUSTOMER NAME": {
            "rich_text": [{"text": {"content": data["customer_name"]}}]
        },
        "PHONE": {
            "rich_text": [{"text": {"content": data["phone"]}}]
        },
        "EMAIL": {
            "rich_text": [{"text": {"content": data["email"]}}]
        },
        "FULL ADDRESS": {
            "rich_text": [{"text": {"content": data["full_address"]}}]
        },
        "ITEM | QTY": {
            "rich_text": [{"text": {"content": data["item_qty"]}}]
        },
        "TOTAL ": {
            "number": total_val
        },
        "IP ADDRESS": {
            "rich_text": [{"text": {"content": data["ip_address"]}}]
        },
        "ORDER SOURCE URL": {
            "rich_text": [{"text": {"content": data["source_url"]}}]
        },
        "PLATFORM SOURCE": {
            "select": {"name": "Shopify"}
        },
        "ORDER STATUS": {
            "select": {"name": "NEW"}
        },
        "Last Update": {
            "date": {"start": now_iso}
        }
    }
    
    # Note: If the database CREATED property is a system created_time property,
    # we don't write it (Notion sets it automatically). If it's a date property, we could.
    # We will let Notion handle the created_time system CREATED property automatically.
    
    # Record the checkout payment method (e.g. "Cash on Delivery (COD)" or
    # "Pay By Link") so the confirmation bot can branch on it. Only write when
    # present — Notion rejects a select option with an empty name.
    if data.get("payment_method"):
        props["PAYMENT"] = {"select": {"name": data["payment_method"]}}

    return props

# ---------------------------------------------------------------------------
# Server Request Handler
# ---------------------------------------------------------------------------

# Prefix -> the env-var suffix holding that store's Shopify credentials.
# Module scope because both the backfill loop and the GRQ OS mirror
# need to reach a store's Admin API.
STORE_ENV_SUFFIX = {
    "AM": "AMARA",
    # Elara old store (njya1e-uz) RETIRED 2026-12-08 (402 Payment Required).
    # Replaced 2026-12-14 by ujpmdz-sz (elara.boutique), whose orders are EL.
    # Keeping E retired prevents double-importing under the old prefix.
    "EL": "ELARA",
    # Dialo RETIRED 2026-09-15. Its Shopify store returns 402 Payment Required
    # (unpaid/frozen), so every backfill cycle burned 4 retries and logged 2
    # errors — 2,262 of them, all alerting through the error-logging bot for a
    # store that cannot return data. Re-add only if the store is reactivated.
    # "Di": "DIALO",
    # LU RETIRED from the backfill 2026-11-20: SHOPIFY_*_LUNE now point at the NEW Lune
    # store, whose orders are LN. Keeping LU here too would import every new order twice.
    "LN": "LUNE",
    # Virex/Chronova RETIRED 2026-12-09: the store (e01b04-bv) was shut down and answers
    # 402 Payment Required, so every backfill cycle raised an error alert. Re-add only if
    # the store is reactivated.
    # "VX": "VIREX",
    "R": "RIMAL",
    # Orlento (wv0sxe-me) and Diwan (wq2usc-du) RETIRED 2026-12-09: both stores shut down
    # and answer 402 Payment Required, raising an error alert every backfill cycle.
    # Re-add only if a store is reactivated.
    # "O": "ORLENTO",
    "VS": "VIRESTA",
    # "DX": "DIWAN",
    "VL": "VELIX",
    # Saqr (jagi40-rc) RETIRED 2026-12-31: the store answers 402 Payment Required since
    # 2026-12-24 (972 error alerts in a week). Re-add only if the store is reactivated.
    # "SQ": "SAQR",
    "AW": "AMARAWATCHES",
    "WG": "WRISTGALLERY",
    # Jewara (zft5jj-0u) RETIRED 2026-12-31: the store answers 401 Unauthorized since
    # 2026-12-24 (972 error alerts in a week). Re-add with a fresh token if it comes back.
    # "JW": "JEWARA",
    "AD": "ALDANA",
    "DL": "DALAL"
}

# A product's photograph, remembered for the life of the process.
#
# GRQ OS costs an order by showing the fulfilment team what was actually
# bought, and the Shopify order webhook carries a product id but no picture.
# One Admin API call per order resolves every product in it at once, and the
# answers are kept: a store sells the same forty products all week, so after
# the first few orders this stops making calls at all.
#
# The photo is the VARIANT's (2026-11-03): a product's featured image is one
# colour, and the customer may have bought another - VS1398 ordered the Taupe
# Polene Cyme and GRQ OS (and so Discord) showed the Cognac one, while the
# Telegram album, which reads each line's own image, was right. Each product
# is kept as its featured photo plus every variant's own photo.
_PRODUCT_IMAGES: dict[str, dict] = {}


def _product_photos(prod: dict) -> dict:
    """One Admin API product as {"main": featured src, "variants": {variant id: its own src}}."""
    images = prod.get("images") or []
    by_id = {img.get("id"): (img.get("src") or "").strip() for img in images}
    variants: dict[str, str] = {}
    for v in prod.get("variants") or []:
        src = by_id.get(v.get("image_id")) or ""
        if src:
            variants[str(v.get("id"))] = src
    for img in images:  # older themes link the photo to the variant from the image side
        for vid in img.get("variant_ids") or []:
            src = (img.get("src") or "").strip()
            if src:
                variants.setdefault(str(vid), src)
    return {"main": ((prod.get("image") or {}).get("src") or "").strip(), "variants": variants}


def pick_line_image(photos: dict | None, variant_id) -> str | None:
    """The variant's own photo when the store has one, else the product's featured photo."""
    photos = photos or {}
    return (photos.get("variants") or {}).get(str(variant_id or "")) or photos.get("main") or None


def line_images(prefix: str, line_items: list[dict]) -> list[str | None]:
    """
    The photo for each line item, in order: its variant's picture, else the
    product's featured one, else None.

    Best effort throughout. A store with no credentials, a slow shop, a
    product with no photo: all of them return nothing and the order still
    reaches GRQ OS, just without a picture. Nothing here is allowed to matter
    enough to delay a webhook, so the timeout is short and every failure is
    swallowed.
    """
    product_ids = [str(it.get("product_id") or "") for it in line_items]
    want = [pid for pid in dict.fromkeys(product_ids) if pid and f"{prefix}:{pid}" not in _PRODUCT_IMAGES]

    suffix = STORE_ENV_SUFFIX.get(prefix)
    if want and suffix:
        domain = os.getenv(f"SHOPIFY_DOMAIN_{suffix}", "").strip()
        token = shopify_token.get_token(suffix)
        if domain and token:
            try:
                r = httpx.get(
                    f"https://{domain}/admin/api/2024-10/products.json",
                    params={"ids": ",".join(want[:50]), "fields": "id,image,images,variants"},
                    headers={"X-Shopify-Access-Token": token},
                    timeout=6.0,
                )
                if r.status_code in (401, 403) and os.getenv(f"SHOPIFY_REFRESH_TOKEN_{suffix}", "").strip():
                    token = shopify_token.get_token(suffix, force_refresh=True)
                    r = httpx.get(
                        f"https://{domain}/admin/api/2024-10/products.json",
                        params={"ids": ",".join(want[:50]), "fields": "id,image,images,variants"},
                        headers={"X-Shopify-Access-Token": token},
                        timeout=6.0,
                    )
                if r.status_code == 200:
                    for prod in (r.json().get("products") or []):
                        _PRODUCT_IMAGES[f"{prefix}:{prod.get('id')}"] = _product_photos(prod)
                    # A product Shopify answered about but gave no photo for is
                    # remembered as having none, so it is not asked again on
                    # every order for the rest of the week.
                    for pid in want:
                        _PRODUCT_IMAGES.setdefault(f"{prefix}:{pid}", {"main": "", "variants": {}})
                else:
                    log.warning(f"Product images for {prefix}: HTTP {r.status_code}")
            except Exception as e:
                log.warning(f"Product images for {prefix} unavailable: {e}")

    return [pick_line_image(_PRODUCT_IMAGES.get(f"{prefix}:{pid}"), it.get("variant_id"))
            for pid, it in zip(product_ids, line_items)]


def mirror_to_grq_os(data: dict, prefix: str, payload: dict) -> bool:
    """
    Send the order on to GRQ OS, the CRM being built to replace this Notion
    database. Every store, not just one: the point of the parallel run is to
    see the whole book, and an order missing from it looks like a bug in GRQ
    OS rather than a gate here.

    Each line carries its product photo, because GRQ OS costs an order by
    showing the fulfilment team what was actually bought. The webhook does not
    include one, so it is looked up once per order and cached.

    This used to be a mirror and is now the write. While Notion was the book
    a failure here was worth a warning and nothing more; now a failure here
    is a lost order, so it returns whether it worked and the caller decides.
    The caller releases the dedup claim on False, which is what lets Shopify
    retry the webhook and the backfill pick it up on the next pass.
    """
    try:
        shipping = payload.get("shipping_address") or {}
        billing = payload.get("billing_address") or {}
        addr = shipping or billing
        lines = payload.get("line_items") or []
        images = line_images(prefix, lines)
        return grq_os_ingest.order({
            "order_code":     data["order_id"],
            "brand_code":     (BRAND_FORMATTING.get(prefix) or {}).get("crm_prefix") or prefix,
            "channel":        "shopify",
            "order_type":     "website",
            "customer_name":  data.get("customer_name"),
            "phone":          data.get("phone"),
            "email":          data.get("email"),
            "placed_at":      data.get("created_at"),
            "currency":       payload.get("currency") or "AED",
            "total":          float(data.get("total_price") or 0) or 0,
            "payment_method": data.get("payment_method"),
            "source_ip":      data.get("ip_address"),
            "items": [
                {
                    "sku": (it.get("sku") or None),
                    "product_title": it.get("title") or "Unknown Product",
                    "variant": it.get("variant_title") or None,
                    "quantity": it.get("quantity") or 1,
                    "unit_price": float(it.get("price") or 0) or None,
                    # The photograph fulfilment prices the order against, and
                    # the store's product id so the last price paid for the
                    # same thing can be offered next time.
                    "image_url": img,
                    "product_ref": str(it.get("product_id") or "") or None,
                }
                for it, img in zip(lines, images)
            ],
            "address": {
                "line1": data.get("full_address") or None,
                "city": addr.get("city") or None,
                "emirate_or_region": addr.get("province") or None,
                "country": addr.get("country_code") or "AE",
                "phone": data.get("phone") or None,
            },
            "external_ids": {
                "shopify_order_id": str(payload.get("id") or ""),
                "order_source_url": data.get("source_url") or "",
            },
            "raw":    payload,
            "source": "shopify-webhook",
        })
    except Exception as e:
        # The client already swallows its own failures, so reaching here means
        # something above it went wrong - a missing field, a bad image lookup.
        log.error(f"GRQ OS write failed for {data.get('order_id')}: {e}", exc_info=True)
        return False


async def process_shopify_webhook(http_client: httpx.AsyncClient, payload: dict, prefix: str) -> tuple[int, str]:
    """Process Shopify webhook data: parse, deduplicate, and insert to Notion."""
    try:
        data = parse_shopify_order(payload, prefix)
    except Exception as e:
        log.error(f"Failed to parse Shopify order payload: {e}")
        return 400, "Bad Request: Failed to parse order data"

    order_id = data["order_id"]
    customer_name = data["customer_name"]
    ip_address = data["ip_address"]
    
    log.info(f"Processing webhook for Order ID: {order_id} (Customer: {customer_name}, IP: {ip_address})")

    # 1. Atomic claim — the durable guard. Only ONE caller (this webhook or any
    #    backfill loop) can claim a given order_id; concurrent claims lose and skip.
    if not order_dedup.claim(order_id):
        log.info(f"Order {order_id} already claimed — skipping (duplicate).")
        return 200, "Duplicate Order (already claimed)"

    # 2. With Notion retired, GRQ OS is the whole of step 2 and 3. It upserts
    #    on the order code, so it is its own duplicate guard - no second read
    #    is needed and the local claim above already stops the concurrent case.
    if not cutover.write_notion():
        if mirror_to_grq_os(data, prefix, payload):
            return 200, "Order processed and sent to GRQ OS successfully"
        order_dedup.release(order_id)   # let Shopify retry, and the backfill catch it
        return 500, "Internal Server Error: Failed to write to GRQ OS"

    # 2b. Guard against re-adding orders that predate the dedup DB (already in Notion).
    try:
        id_exists = await find_order_by_id(http_client, order_id)
    except Exception:
        order_dedup.release(order_id)  # couldn't verify — release so it can retry
        raise
    if id_exists:
        log.info(f"Order {order_id} already in Notion (pre-existing). Skipping insert.")
        return 200, "Duplicate Order (Notion ID check)"

    # 3. Insert to Notion database
    properties = build_notion_properties(data)
    success = await create_notion_order(http_client, properties)

    if success:
        mirror_to_grq_os(data, prefix, payload)
        return 200, "Order processed and sent to Notion successfully"
    else:
        order_dedup.release(order_id)  # failed insert -> allow a later retry
        return 500, "Internal Server Error: Failed to write to Notion"

async def handle_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, http_client: httpx.AsyncClient):
    """Low-level socket connection handler for incoming HTTP requests."""
    try:
        header_bytes = bytearray()
        while True:
            chunk = await reader.read(1024)
            if not chunk:
                break
            header_bytes.extend(chunk)
            if b"\r\n\r\n" in header_bytes or len(header_bytes) > 65536:
                break

        if b"\r\n\r\n" not in header_bytes:
            writer.close()
            return

        head, _, rest = header_bytes.partition(b"\r\n\r\n")
        head_text = head.decode("iso-8859-1", errors="replace")
        lines = head_text.split("\r\n")
        first_line = lines[0].split()
        if len(first_line) < 2:
            writer.close()
            return
            
        method = first_line[0].upper()
        path = first_line[1]

        # Parse headers
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        # Handle health check
        if method in ("GET", "HEAD") and path in ("/", "/health"):
            body = b"Shopify Webhook Receiver is UP"
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n"
            )
            writer.write(resp + (b"" if method == "HEAD" else body))
            await writer.drain()
            writer.close()
            return

        if method != "POST" or path.split("?", 1)[0] not in ("/shopify/orders", "/shopify/orders/create"):
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\nConnection: close\r\n\r\nNot Found")
            await writer.drain()
            writer.close()
            return

        # Read full request body
        content_length = int(headers.get("content-length", "0"))
        body_bytes = bytes(rest)
        while len(body_bytes) < content_length:
            chunk = await reader.read(min(65536, content_length - len(body_bytes)))
            if not chunk:
                break
            body_bytes += chunk

        # Parse JSON
        try:
            payload = json.loads(body_bytes[:content_length].decode("utf-8"))
        except Exception as e:
            log.warning(f"Invalid JSON request body: {e}")
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 12\r\nConnection: close\r\n\r\nInvalid JSON")
            await writer.drain()
            writer.close()
            return

        # Process order webhook
        prefix = get_store_prefix(path, headers)
        status_code, msg = await process_shopify_webhook(http_client, payload, prefix)
        
        status_line = f"HTTP/1.1 {status_code} "
        status_line += "OK\r\n" if status_code == 200 else "Error\r\n"
        
        body_resp = msg.encode("utf-8")
        resp = (
            status_line.encode() +
            b"Content-Type: text/plain\r\n" +
            b"Content-Length: " + str(len(body_resp)).encode() + b"\r\n" +
            b"Connection: close\r\n\r\n" +
            body_resp
        )
        writer.write(resp)
        await writer.drain()
        writer.close()

    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, asyncio.IncompleteReadError) as e:
        log.debug(f"Connection dropped by peer: {e}")
        try:
            writer.close()
        except Exception:
            pass
    except Exception as e:
        log.error(f"Error handling connection: {e}", exc_info=True)
        try:
            writer.close()
        except Exception:
            pass

async def run_backfill_loop(http_client: httpx.AsyncClient):
    """Periodically backfill orders for all stores in the background to prevent missed webhooks."""
    interval = int(os.getenv("SHOPIFY_BACKFILL_INTERVAL_SECONDS", "600"))
    log.info(f"⏰ Background backfill loop started (every {interval}s)")
    
    brands_info = STORE_ENV_SUFFIX

    while True:
        try:
            await asyncio.sleep(interval)
            log.info("⏰ Starting background backfill cycle for all stores...")
            
            for prefix, env_suffix in brands_info.items():
                shopify_domain = os.getenv(f"SHOPIFY_DOMAIN_{env_suffix}", "").strip()
                shopify_token_val = shopify_token.get_token(env_suffix)
                
                if not shopify_domain or not shopify_token_val:
                    continue
                    
                # Get limit for this store
                limit_val = os.getenv(f"SHOPIFY_BACKFILL_LIMIT_{env_suffix}")
                if not limit_val:
                    limit_val = os.getenv("SHOPIFY_BACKFILL_LIMIT", "5")
                try:
                    limit = int(limit_val.strip())
                except ValueError:
                    limit = 5
                    
                shopify_url = f"https://{shopify_domain}/admin/api/2024-10/orders.json"
                shopify_headers = {
                    "X-Shopify-Access-Token": shopify_token_val,
                    "Content-Type": "application/json",
                }
                params = {
                    "limit": limit,
                    "status": "any"
                }

                # Shopify's orders endpoint intermittently 500s on the heavy status=any
                # fetch; retry with backoff so a transient failure doesn't skip the whole
                # store for the cycle (was the root cause of "consistent" AMARA errors).
                orders = None
                for attempt in range(4):
                    try:
                        resp = await http_client.get(shopify_url, headers=shopify_headers, params=params, timeout=30)
                        if resp.status_code in (401, 403) and os.getenv(f"SHOPIFY_REFRESH_TOKEN_{env_suffix}", "").strip():
                            shopify_token_val = shopify_token.get_token(env_suffix, force_refresh=True)
                            shopify_headers["X-Shopify-Access-Token"] = shopify_token_val
                            resp = await http_client.get(shopify_url, headers=shopify_headers, params=params, timeout=30)
                        resp.raise_for_status()
                        orders = resp.json().get("orders", [])
                        break
                    except Exception as e:
                        if attempt == 3:
                            log.error(f"⏰ Error fetching backfill orders for {env_suffix} after 4 tries: {e}")
                        else:
                            await asyncio.sleep(1.5 * (attempt + 1))
                if orders is None:
                    continue
                    
                for order in orders:
                    # Check if order is cancelled or voided
                    if order.get("cancelled_at") or order.get("financial_status") == "voided":
                        continue
                        
                    try:
                        data = parse_shopify_order(order, prefix)
                    except Exception as pe:
                        log.error(f"⏰ Error parsing backfill order for {env_suffix}: {pe}")
                        continue
                        
                    order_id = data["order_id"]

                    # Atomic claim first — stops two backfill cycles (or a webhook
                    # + backfill) from both inserting the same order.
                    if not order_dedup.claim(order_id):
                        continue

                    if not cutover.write_notion():
                        log.info(f"⏰ Found missing order {order_id} in backfill for {env_suffix}. Pushing to GRQ OS...")
                        if not mirror_to_grq_os(data, prefix, order):
                            order_dedup.release(order_id)
                        continue

                    # Already in Notion (predates the dedup DB)? keep claim, skip.
                    try:
                        id_exists = await find_order_by_id(http_client, order_id)
                    except Exception:
                        order_dedup.release(order_id)
                        continue
                    if id_exists:
                        continue

                    log.info(f"⏰ Found missing order {order_id} in backfill for {env_suffix}. Pushing to Notion...")
                    properties = build_notion_properties(data)
                    ok = await create_notion_order(http_client, properties)
                    if not ok:
                        order_dedup.release(order_id)
                        continue

                    # GRQ OS gets it too. The webhook path has always done this
                    # and the backfill never did, so any store whose Shopify
                    # webhook is not firing had its orders land in Notion and
                    # nowhere else. That was 16% of the last nine days - 47 of
                    # Viresta's 72, 11 of Amara Watches' 19 - invisible in GRQ
                    # OS with nothing in any log to say so, because the backfill
                    # is the quiet path that is supposed to catch what the
                    # webhook missed.
                    mirror_to_grq_os(data, prefix, order)
                    
            log.info("⏰ Background backfill cycle complete.")
        except Exception as loop_err:
            log.error(f"⏰ Error in background backfill loop: {loop_err}", exc_info=True)

async def main():
    log.info("=" * 60)
    log.info("  Shopify Webhook Receiver to Notion CRM")
    log.info(f"  Port: {PORT}")
    log.info(f"  Target Data Source ID: {DATA_SOURCE_ID}")
    log.info("=" * 60)

    if not NOTION_API_KEY:
        log.error("NOTION_API_KEY is not set. Exiting.")
        return

    http_client = httpx.AsyncClient(timeout=30.0)

    # Start the periodic background backfill loop
    asyncio.create_task(run_backfill_loop(http_client))

    async def on_conn(reader, writer):
        await handle_connection(reader, writer, http_client)

    server = await asyncio.start_server(on_conn, "0.0.0.0", PORT)
    log.info(f"🌐 listening on 0.0.0.0:{PORT}")

    async with server:
        await server.serve_forever()

    await http_client.aclose()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted. Shutting down.")
