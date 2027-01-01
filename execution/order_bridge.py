"""
order_bridge.py
===============
Main bridge script: connects Notion CRM to Telegram for order management.

Runs two concurrent tasks:
    1. Notion Poller — checks for newly confirmed orders every 30s,
       sends them to the Telegram sourcing group
    2. Telegram Bot — listens for #cost, #note, #reset, #status commands and /print
       in the sourcing group

Uses a local JSON file (.tmp/notified_orders.json) to track which orders
have already been sent — no Notion database modifications required.

Usage:
    python execution/order_bridge.py             # run the bridge
    python execution/order_bridge.py --test      # test connections only
    python execution/order_bridge.py --poll-once  # poll once and exit

Requires in .env:
    NOTION_API_KEY, NOTION_DATABASE_ID,
    TELEGRAM_BOT_TOKEN, TELEGRAM_FULFILLMENT_GROUP_ID
"""

import os
import sys
import json
import asyncio
import time
import argparse
import logging
import signal
from pathlib import Path
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv

# Resolve paths
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "execution"))

# Load .env
load_dotenv(PROJECT_ROOT / ".env")

# Local imports
import notion_client as notion
import telegram_client as tg
import cutover
import grq_os_fulfilment as grq
import grq_os_work as grqw
import discord_client as discord  # the #fulfillment channel, alongside Telegram

# --- TJR Logistics integration (own-driver labels, separate from Filex) ---
# Defensive: if the TJR package isn't deployed yet, the bot still starts and the
# TJR step is simply skipped (guarded by _TJR_AVAILABLE in cmd_print_all).
try:
    sys.path.insert(0, os.environ.get("TJR_PACKAGE_PATH", r"C:\Users\PMLS\Desktop\Personal\tjr-logistics"))
    from tjr_core.run_print import process_private_driver_orders
    from tjr_core.parsing import extract_emirate
    from tjr_core.supabase_repo import SupabaseOrderRepository
    _TJR_AVAILABLE = True
except Exception as _tjr_err:
    _TJR_AVAILABLE = False
    logging.getLogger("order_bridge").warning("TJR integration unavailable: %s", _tjr_err)

# Private-driver orders are SKIPPED in /print all for now (no Filex, no TJR label).
# Set TJR_PRINT_ENABLED=1 to re-enable routing them to TJR own-driver labels.
_TJR_PRINT_ENABLED = os.getenv("TJR_PRINT_ENABLED", "0") == "1"
import error_reporter  # loud, central alerting on TJR failures/skips (never silent)
import whatchimp_client as wc
import filex_status_mapper

# nc alias used by /filex_webhook handler — kept distinct from `notion`
# so future swaps stay localized.
nc = notion

FILEX_WEBHOOK_TOKEN = os.getenv("FILEX_WEBHOOK_TOKEN")

# Filex's eventTime arrives without a tz suffix; empirically it tracks PKT.
# Tagging it as UTC made stored Last Update render 5h ahead in Notion.
FILEX_TZ = timezone(timedelta(hours=5))


def _parse_filex_dt(dt_str: str):
    """Parse Filex's '2026-04-15T00:00:00' format. Naive values are PKT.
    Returns a tz-aware datetime, or None on failure."""
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=FILEX_TZ)
        return dt
    except ValueError:
        return None

from telegram import Bot
from telegram.ext import Application, CommandHandler
from telegram.error import TimedOut, TelegramError

from filex_client import FilexClient, merge_pdfs
import courier_clients  # per-courier API clients: Filex and Expo share one platform
from filex_payload_builder import build_payload, build_merged_payload, ValidationError, merge_store_key


async def _safe_send_message(bot, chat_id: int, text: str) -> None:
    """Send a Telegram message, log timeouts/errors instead of crashing."""
    try:
        await bot.send_message(chat_id, text)
    except (TimedOut, TelegramError) as e:
        log.warning("Telegram send_message failed: %s | text=%s", e, text[:100])


async def _safe_send_document(bot, chat_id: int, document: bytes, filename: str, **kwargs) -> bool:
    """Send a Telegram document, log timeouts/errors instead of crashing. Returns True on success."""
    try:
        await bot.send_document(chat_id, document=document, filename=filename, **kwargs)
        return True
    except (TimedOut, TelegramError) as e:
        log.error("Telegram send_document failed: %s | filename=%s", e, filename)
        return False

# ---------------------------------------------------------------------------
# Multi-Brand Configuration
# ---------------------------------------------------------------------------
BRAND_MAP = {
    "PT": "Elara",
    "AM": "Amara's Room",
    "VX": "Virex UAE",
    "Di": "Dialo UAE",
    "LU": "Lune Collection",
    "LN": "Lune Collection",   # new Lune store (2026-11-20)
    "AD": "Al Dana",
    "DL": "Dalal UAE",
    "R": "Rimal UAE",
    "O": "Orlento",
    "VL": "Velix",
    "E": "Elara",
    "EL": "Elara",             # new Elara store (2026-12-14)
    "DX": "Diwan",
    "PV": "Pelvini",
    "VS": "Viresta",
    # New stores onboarded with the 2026-09 Saudi portfolio.
    "AW": "Amara's Watches",
    "SQ": "Saqr",
    "WG": "Wrist Gallery",
    "JW": "Jewara",
    "PS": "Pocket Steam",      # Nexa Commerce platform test (Milestone 3H)
}

def get_brand_from_order_id(order_id: str) -> str:
    """Extracts the brand name from the order ID prefix (2-char first, then 1-char e.g. Rimal 'R')."""
    if not isinstance(order_id, str):
        return "Elara"
    return BRAND_MAP.get(order_id[:2]) or BRAND_MAP.get(order_id[:1], "Elara")


async def notion_write_with_retry(
    write_fn,
    *args,
    attempts: int = 3,
    base_delay: float = 1.0,
    description: str = "Notion write",
) -> bool:
    """
    Call a synchronous Notion write function with exponential backoff.
    Returns True on success, False if all attempts fail.

    Delays between attempts: base_delay, base_delay*2, base_delay*4
    (so 1s, 2s, 4s by default).
    """
    for attempt in range(1, attempts + 1):
        try:
            ok = write_fn(*args)
            if ok:
                return True
            log.warning(f"  {description}: attempt {attempt} returned False")
        except Exception as e:
            log.warning(f"  {description}: attempt {attempt} raised {e!r}")

        if attempt < attempts:
            delay = base_delay * (2 ** (attempt - 1))
            await asyncio.sleep(delay)

    log.error(f"  {description}: all {attempts} attempts failed")
    return False

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

TMP_DIR = PROJECT_ROOT / ".tmp"
TMP_DIR.mkdir(exist_ok=True)


def setup_logging() -> logging.Logger:
    """Set up logging to console + file."""
    logger = logging.getLogger("order_bridge")
    logger.setLevel(logging.DEBUG)

    # Avoid duplicate handlers on reimport
    if logger.handlers:
        return logger

    # Console — INFO
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%H:%M:%S"))

    # File — DEBUG
    fh = logging.FileHandler(TMP_DIR / "order_bridge.log", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"))

    logger.addHandler(ch)
    logger.addHandler(fh)

    # Also configure sub-loggers
    for name in ["order_bridge.notion", "order_bridge.telegram", "whatchimp_client"]:
        sub = logging.getLogger(name)
        sub.setLevel(logging.DEBUG)

    return logger


log = setup_logging()

# ---------------------------------------------------------------------------
# Tracking happens via ORDER STATUS transitions (Confirmed | Processing -> Processed).
# ALBUMS SENT counter (Notion) gives per-album resume on multi-album orders.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Poll interval
# ---------------------------------------------------------------------------

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))

# Where the bridge looks for work. Notion until this is switched on, GRQ OS
# after. One environment variable so the cutover can be undone in the time it
# takes to restart a service, which matters more than elegance on the day.
FULFIL_FROM_GRQ_OS = os.getenv("FULFIL_FROM_GRQ_OS", "").strip() in ("1", "true", "yes")
# /print all, /print <ID> and /pvt all: where eligibility comes from.
LABELS_FROM_GRQ_OS = os.getenv("LABELS_FROM_GRQ_OS", "").strip() in ("1", "true", "yes")

# In-memory lock: prevents duplicate sends when Notion API is slow to update
_sending_in_progress: set[str] = set()


# ---------------------------------------------------------------------------
# Notion Poller
# ---------------------------------------------------------------------------

async def poll_notion_once(bot: Bot) -> int:
    """
    Poll Notion for orders with status `Confirmed | Processing`, send each directly
    to the fulfillment group as an atomic media album (caption on the last album).
    Resumes from ALBUMS SENT on multi-album orders. Flips status to `Processed`
    only when all albums for the order have landed.

    Returns number of orders fully delivered this cycle.
    """
    fulfillment_group = tg.TELEGRAM_FULFILLMENT_GROUP_ID
    if not fulfillment_group:
        log.error("TELEGRAM_FULFILLMENT_GROUP_ID is not set")
        return 0

    orders = notion.query_confirmed_orders()
    if not orders:
        return 0

    # Filter out orders currently being sent (in-memory lock guards against re-poll race).
    new_orders = [
        o for o in orders
        if o.get("order_id", "") not in _sending_in_progress
    ]
    if not new_orders:
        return 0

    log.info(f"Found {len(new_orders)} order(s) needing fulfillment send")

    processed = 0
    for order in new_orders:
        order_id = order.get("order_id", "?")
        _sending_in_progress.add(order_id)

        try:
            start_album_index = order.get("albums_sent", 0) or 0
            page_id = order["page_id"]

            # Build the per-album checkpoint callback. Writes ALBUMS SENT (always)
            # and FULFILLMENT MESSAGE ID (only when the caption-bearing album lands).
            async def on_album_sent(new_count: int, caption_msg_id):
                await notion_write_with_retry(
                    notion.update_albums_sent,
                    page_id, new_count,
                    description=f"ALBUMS SENT={new_count} for {order_id}",
                )
                if caption_msg_id is not None:
                    await notion_write_with_retry(
                        notion.update_fulfillment_message_id,
                        page_id, caption_msg_id,
                        description=f"FULFILLMENT MESSAGE ID={caption_msg_id} for {order_id}",
                    )

            log.info(f"📤 Sending order {order_id} to fulfillment group (resume from album {start_album_index})...")

            send_result = await tg.send_order_to_group(
                bot, fulfillment_group, order,
                header="✅ NEW ORDER FOR FULFILLMENT",
                start_album_index=start_album_index,
                on_album_sent=on_album_sent,
            )

            if not send_result["success"]:
                log.error(f"  ✗ Send failed for {order_id} — will retry next poll")
                continue

            # Final flip to Processed only when all planned albums are accounted for.
            total_albums = send_result.get("total_albums", 0)
            done_count = start_album_index + send_result.get("albums_sent_this_call", 0)
            if total_albums == 0 or done_count >= total_albums:
                ok = await notion_write_with_retry(
                    notion.mark_order_processed,
                    page_id,
                    description=f"status->Processed for {order_id}",
                )
                if ok:
                    log.info(f"  ✓ Order {order_id} fully delivered, status -> Processed")
                    processed += 1
                else:
                    try:
                        await bot.send_message(
                            chat_id=fulfillment_group,
                            text=f"⚠️ {order_id}: status flip to Processed failed after 3 retries (will retry on next poll)",
                        )
                    except Exception:
                        pass
            else:
                log.warning(f"  Partial send for {order_id}: {done_count}/{total_albums} albums sent — next poll resumes")

            # Image count vs items mismatch warning (only once, when fully done)
            delivered = send_result.get("image_count", 0)
            expected = send_result.get("expected_count", 0)
            if (total_albums == 0 or done_count >= total_albums) and expected > 0 and delivered < expected:
                missing = expected - delivered
                try:
                    await bot.send_message(
                        chat_id=fulfillment_group,
                        text=f"⚠️ {order_id}: {delivered} of {expected} images sent, {missing} missing",
                    )
                except Exception as e:
                    log.error(f"  Failed to post image-count warning: {e}")

        finally:
            _sending_in_progress.discard(order_id)
            # Rate limit between orders to keep well below Telegram per-chat limits.
            if processed < len(new_orders):
                await asyncio.sleep(1.5)

    return processed


async def poll_grq_os_once(bot: Bot) -> int:
    """
    The same job as poll_notion_once, with GRQ OS holding the work list.

    Three differences worth knowing.

    The claim replaces the in-memory `_sending_in_progress` set. That set died
    with the process, so a restart mid-send re-sent whatever it was holding;
    a claim in the database survives a restart and expires on its own if the
    bridge really did die.

    The checkpoint after each album goes to GRQ OS instead of the ALBUMS SENT
    property, and means the same thing: resume from album N rather than
    sending the lot again.

    And the result is written to GRQ OS alone. During the parallel run it went
    to both, because the mirror would otherwise have read `Confirmed |
    Processing` back off Notion sixty seconds later and undone it, and the
    order would have gone out again on the next tick, forever. The mirror is
    stopped now and `_also_mark_notion_processed` returns immediately, so the
    Notion half is there for a rollback and nothing else.

    An order with no product photographs still completes: `total_albums` of
    zero takes the same finish path as a sent album, so it reaches Processed
    on the caption alone rather than sitting claimed until the lock expires.
    """
    fulfillment_group = tg.TELEGRAM_FULFILLMENT_GROUP_ID
    if not fulfillment_group:
        log.error("TELEGRAM_FULFILLMENT_GROUP_ID is not set")
        return 0

    claimed = grq.claim(limit=20, worker="order-bridge")
    if not claimed:
        return 0

    log.info(f"Found {len(claimed)} order(s) needing fulfillment send (GRQ OS)")
    processed = 0

    for raw in claimed:
        order = grq.to_bridge_order(raw)
        order_id = order["order_id"]
        grq_id = order["grq_os_order_id"]
        start_album_index = order.get("albums_sent", 0) or 0

        # An order-form order keeps its photographs on a Notion page behind a
        # link that dies within the hour, and GRQ OS was never given them. Read
        # them while they are alive and let GRQ OS keep a copy; from then on the
        # picture belongs to us and shows on the order and in costing too.
        if not order.get("image_urls") and not order.get("order_source_url"):
            page_id = order.get("notion_page_id")
            if page_id:
                expiring = notion.get_page_image_urls(page_id)
                if expiring:
                    kept = grq.adopt_photos(order_id, expiring)
                    if kept:
                        order["image_urls"] = kept
                        log.info("  %s: kept %d order-form photo(s) from Notion", order_id, len(kept))
                    else:
                        log.warning("  %s: %d photo(s) on Notion, none could be kept", order_id, len(expiring))

        # Orders merged into this one each have their own Shopify page; read
        # them all so the packers get every item, not just the survivor's.
        grq.combine_merged(order, tg.fetch_order_images_graphql, tg._compress_image_url)
        # An item removed or a quantity lowered in GRQ OS must not reach the
        # packers off the unchanged Shopify page (operator, 2026-12-09).
        grq.fit_to_crm(order, raw.get("items") or [], tg.fetch_order_images_graphql, tg._compress_image_url)

        try:
            async def on_album_sent(new_count: int, caption_msg_id):
                if not grq.albums_sent(grq_id, new_count, caption_msg_id):
                    # Losing a checkpoint is how an album gets sent twice, so
                    # it is worth saying out loud rather than only in a log.
                    log.error("  ✗ %s: album checkpoint %s did not save", order_id, new_count)

            log.info(f"📤 Sending order {order_id} to fulfillment group (resume from album {start_album_index})...")

            send_result = await tg.send_order_to_group(
                bot, fulfillment_group, order,
                header="✅ NEW ORDER FOR FULFILLMENT",
                start_album_index=start_album_index,
                on_album_sent=on_album_sent,
            )

            if not send_result["success"]:
                log.error(f"  ✗ Send failed for {order_id} — releasing for the next cycle")
                grq.release(grq_id, "the album did not go out")
                continue

            total_albums = send_result.get("total_albums", 0)
            done_count = start_album_index + send_result.get("albums_sent_this_call", 0)
            if total_albums == 0 or done_count >= total_albums:
                if grq.finish(grq_id, total_albums or None):
                    log.info(f"  ✓ Order {order_id} fully delivered, status -> Processed")
                    processed += 1
                    await _also_mark_notion_processed(order)
                    # Discord #fulfillment too, during the move from Telegram. Its
                    # own failure is logged and never undoes the Telegram send.
                    # Telegram's photos are the variant bought; Discord and GRQ OS
                    # take the same ones (2026-11-03) instead of GRQ OS's stored
                    # photo, which could be the product's featured colour.
                    photos = grq.match_line_photos(raw.get("items") or [], order.get("line_items") or [])
                    if photos:
                        fixed = await asyncio.to_thread(grq.correct_photos, order_id, raw.get("items") or [], photos)
                        if fixed:
                            log.info("  %s: %d item photo(s) corrected from Telegram's", order_id, fixed)
                        for it in raw.get("items") or []:
                            if str(it.get("id")) in photos:
                                it["image_url"] = photos[str(it["id"])]
                    if discord.enabled():
                        try:
                            await asyncio.to_thread(discord.post_order, raw, list(order.get("image_urls") or []))
                        except Exception as e:  # noqa: BLE001
                            log.error("  ✗ %s: Discord post failed: %s", order_id, e)
                else:
                    await _safe_send_message(
                        bot, fulfillment_group,
                        f"⚠️ {order_id}: sent, but GRQ OS would not mark it Processed. "
                        f"It will not be re-sent; check it by hand.",
                    )
            else:
                log.warning(f"  Partial send for {order_id}: {done_count}/{total_albums} albums — next poll resumes")

            delivered = send_result.get("image_count", 0)
            expected = send_result.get("expected_count", 0)
            if (total_albums == 0 or done_count >= total_albums) and expected > 0 and delivered < expected:
                await _safe_send_message(
                    bot, fulfillment_group,
                    f"⚠️ {order_id}: {delivered} of {expected} images sent, {expected - delivered} missing",
                )

        except Exception as e:
            log.error(f"  ✗ {order_id}: {e}", exc_info=True)
            grq.release(grq_id, str(e)[:200])
        finally:
            if processed < len(claimed):
                await asyncio.sleep(1.5)

    return processed


async def _also_mark_notion_processed(order: dict) -> None:
    """
    Keep Notion level while both systems are live.

    Without this the mirror pulls the order back to `Confirmed | Processing`
    on its next pass and the album goes out again. Best effort: Notion falling
    behind is a nuisance, but it must never stop the bridge, which has already
    done the part that matters.
    """
    if not cutover.write_notion():
        return
    page_id = order.get("notion_page_id")
    try:
        if not page_id:
            found = _resolve_order_id(order["order_id"])
            page_id = (found or {}).get("page_id")
        if not page_id:
            log.warning("  %s: no Notion page to update; the mirror may undo this", order["order_id"])
            return
        await notion_write_with_retry(
            nc.mark_order_processed, page_id,
            description=f"status->Processed for {order['order_id']} (mirror parity)",
        )
    except Exception as e:
        log.warning("  %s: could not mark Notion Processed (%s)", order["order_id"], e)


# Set by POST /wake (the database calls it the moment an order becomes
# CONFIRMED | PROCESSING - migration 0173). The poller waits on it instead of
# sleeping blind, so an order goes out in seconds rather than up to
# POLL_INTERVAL_SECONDS later. The timer stays as the safety net: a missed
# wake costs at most one interval, never an order.
_wake: asyncio.Event | None = None
_last_wake = 0.0
WAKE_MIN_GAP = 1.0  # seconds; a burst of wakes is one check


def wake_poller() -> bool:
    """Ask the poller to check now. Returns False if it was asked under a second ago."""
    global _last_wake
    now = time.monotonic()
    if _wake is None or now - _last_wake < WAKE_MIN_GAP:
        return False
    _last_wake = now
    _wake.set()
    return True


async def notion_poller_loop(bot: Bot):
    """Poll for confirmed orders every POLL_INTERVAL_SECONDS, or at once when woken."""
    global _wake
    _wake = asyncio.Event()
    if FULFIL_FROM_GRQ_OS and not grq.configured():
        # Refusing to start is right: falling back to Notion silently would
        # look like the cutover worked.
        log.error("FULFIL_FROM_GRQ_OS is set but GRQ_OS_URL / GRQ_OS_INGEST_SECRET are not")
        return

    if FULFIL_FROM_GRQ_OS:
        log.info("🔄 Fulfilment poller started — reading work from GRQ OS")
    else:
        log.info(f"🔄 Notion poller started (Cutoff: {ORDER_CUTOFF_DATE_STR})")

    while True:
        try:
            count = await (poll_grq_os_once(bot) if FULFIL_FROM_GRQ_OS else poll_notion_once(bot))
            if count > 0:
                log.info(f"  Processed {count} order(s) this cycle")
        except Exception as e:
            log.error(f"Poller error: {e}", exc_info=True)

        try:
            await asyncio.wait_for(_wake.wait(), timeout=POLL_INTERVAL_SECONDS)
            log.info("  ⚡ woken - checking for confirmed orders now")
        except asyncio.TimeoutError:
            pass
        _wake.clear()


# (WhatsApp logic moved to dedicated whatsapp_confirmation_bot.py)


# ---------------------------------------------------------------------------
# Health Check Server (for cloud hosting / uptime monitoring)
# ---------------------------------------------------------------------------

# Only process orders created after this date (from .env)
# Using specific key for Telegram
ORDER_CUTOFF_DATE_STR = os.getenv("TELEGRAM_ORDER_CUTOFF_DATE", os.getenv("ORDER_CUTOFF_DATE", "2026-02-23T17:23:00+05:00"))
ORDER_CUTOFF_DATE = datetime.fromisoformat(ORDER_CUTOFF_DATE_STR)

# What the CRM's Discord /print may ask for. Anything else is "all".
_DISCORD_PRINT_WHATS = ("all", "filex", "expo", "pvt")


async def _start_discord_print(lines: list[str], request_text: str) -> tuple[str, dict]:
    """Verify a /print-all request from the CRM and start the run. (status line, body)."""
    import hmac as _hmac
    import hashlib as _hashlib
    secret = os.getenv("GRQ_OS_INGEST_SECRET", "")
    sig = ""
    for line in lines[1:]:
        if not line:
            break
        if line.lower().startswith("x-grq-signature:"):
            sig = line.split(":", 1)[1].strip()
    body = request_text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in request_text else ""
    want = _hmac.new(secret.encode(), body.encode("utf-8"), _hashlib.sha256).hexdigest() if secret else ""
    if not secret or not sig or not _hmac.compare_digest(sig, want):
        return "401 Unauthorized", {"ok": False, "error": "bad signature"}
    if _PRINT_LOCK.locked():
        return "409 Conflict", {"ok": False, "busy": True}
    try:
        req = json.loads(body or "{}")
    except ValueError:
        req = {}
    by = str(req.get("by") or "someone")[:60]
    what = req.get("what") if req.get("what") in _DISCORD_PRINT_WHATS else "all"
    asyncio.get_running_loop().create_task(discord_print_all(by, what))
    log.info("%s started from Discord by %s", "/pvt all" if what == "pvt" else f"/print {what}", by)
    return "202 Accepted", {"ok": True, "started": True}


async def start_health_server():
    """
    Tiny HTTP server for health checks. UptimeRobot
    pings this to verify the service is alive.
    Handles GET and HEAD requests.
    """
    port = int(os.getenv("PORT", "8080"))
    max_retries = 5
    retry_delay = 5

    async def handle_request(reader, writer):
        try:
            data = await reader.read(4096)
            if not data:
                return
                
            request_text = data.decode('utf-8', errors='ignore')
            lines = request_text.split('\r\n')
            if not lines:
                return
                
            # Parse method and path (e.g. "GET / HTTP/1.1" or "HEAD / HTTP/1.1")
            first_line = lines[0].split()
            if not first_line:
                return
                
            method = first_line[0].upper()
            path = first_line[1] if len(first_line) > 1 else "/"
            
            # --- Wake: an order was just confirmed, check now ---------------
            # Called by the database (pg_net, migration 0173). It carries no
            # data and changes nothing - the worst a stray call can do is an
            # early check - and wake_poller() limits it to one a second.
            # --- /print all from Discord ------------------------------------
            # The CRM's Discord endpoint posts here after the member's role and
            # a confirm click. Signed with the ingest secret (HMAC-SHA256 of the
            # body, the same scheme the CRM's ingest endpoints verify), so only
            # the CRM can start a run that buys labels. Answers at once; the run
            # reports to #fulfillment.
            if path.split("?")[0] == "/print-all" and method == "POST":
                status, out = await _start_discord_print(lines, request_text)
                body = json.dumps(out)
                writer.write((
                    f"HTTP/1.1 {status}\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n" + body).encode())
                await writer.drain()
                return

            if path.split("?")[0] == "/wake":
                woke = wake_poller()
                body = json.dumps({"ok": True, "woke": woke})
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n" + body).encode())
                await writer.drain()
                return

            # --- Webhook Handling ---
            if "/filex_webhook" in path:
                log.info(f"📦 Filex Webhook ({method}): {path}")

                # Filex only sends POST. Reject everything else with a 405-ish
                # 200 (we never want Filex to retry on shape mismatch).
                if method != "POST":
                    body = json.dumps({
                        "code": 200,
                        "isUpdeted": False,
                        "message": f"Method {method} not supported",
                    })
                    status_line = "HTTP/1.1 200 OK\r\n"
                    headers = (
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"Connection: close\r\n"
                        f"\r\n"
                    )
                else:
                    # 1. Read body
                    body_text = ""
                    try:
                        content_len = 0
                        try:
                            header_end_idx = lines.index("")
                        except ValueError:
                            header_end_idx = len(lines)

                        for line in lines[1:header_end_idx]:
                            if line.lower().startswith("content-length:"):
                                content_len = int(line.split(":")[1].strip())

                        body_parts = request_text.split('\r\n\r\n', 1)
                        if len(body_parts) > 1:
                            body_text = body_parts[1]

                        if content_len > 0 and len(body_text.encode()) < content_len:
                            remaining = content_len - len(body_text.encode())
                            try:
                                extra_bytes = await asyncio.wait_for(
                                    reader.readexactly(remaining), timeout=2.0
                                )
                                body_text += extra_bytes.decode()
                            except Exception:
                                pass
                    except Exception as e:
                        log.debug(f"  filex_webhook: error reading body: {e}")

                    # 2. Parse JSON
                    try:
                        payload = json.loads(body_text or "{}")
                        if not isinstance(payload, dict):
                            raise ValueError("payload is not an object")
                    except (ValueError, json.JSONDecodeError) as e:
                        log.warning(f"  filex_webhook: bad JSON — {e}")
                        body = json.dumps({
                            "code": 400,
                            "isUpdeted": False,
                            "message": f"Bad JSON: {e}",
                        })
                        status_line = "HTTP/1.1 400 Bad Request\r\n"
                        headers = (
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            f"Connection: close\r\n"
                            f"\r\n"
                        )
                        response = status_line + headers + body
                        writer.write(response.encode())
                        await writer.drain()
                        return

                    # 3. Verify token
                    if not FILEX_WEBHOOK_TOKEN or payload.get("Token") != FILEX_WEBHOOK_TOKEN:
                        # peer info for log forensics
                        peer = "?"
                        try:
                            peer_info = writer.get_extra_info("peername")
                            if peer_info:
                                peer = f"{peer_info[0]}:{peer_info[1]}"
                        except Exception:
                            pass
                        # X-Forwarded-For header takes priority if present
                        for line in lines[1:]:
                            if line.lower().startswith("x-forwarded-for:"):
                                peer = line.split(":", 1)[1].strip()
                                break
                        log.warning(f"  filex_webhook: token mismatch from {peer}")
                        body = json.dumps({
                            "code": 401,
                            "isUpdeted": False,
                            "message": "Unauthorized",
                        })
                        status_line = "HTTP/1.1 401 Unauthorized\r\n"
                        headers = (
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            f"Connection: close\r\n"
                            f"\r\n"
                        )
                        response = status_line + headers + body
                        writer.write(response.encode())
                        await writer.drain()
                        return

                    shipper_ref = (payload.get("ShipperRef") or "").strip()
                    status_text = (payload.get("Status") or "").strip()
                    notes = (payload.get("Notes") or "").strip()
                    order_date = (payload.get("OrderDate") or "").strip()

                    log.info(
                        f"  ✓ Filex update: ShipperRef={shipper_ref!r} "
                        f"Status={status_text!r} OrderDate={order_date!r}"
                    )

                    # 4a. GRQ OS is told first, and on its own. It does its
                    #     own lookup, its own mapping and its own stale guard,
                    #     so the Notion machinery below is not on its path.
                    _incoming_tn = (payload.get("TrackingNo") or payload.get("Track_id") or "").strip()
                    _reached = _tell_grq_os_about_courier(
                        shipper_ref, status_text, _incoming_tn, order_date
                    )

                    if not cutover.write_notion():
                        log.info(
                            "  filex_webhook: %s -> GRQ OS (%d order(s))",
                            shipper_ref or "?", _reached,
                        )
                        body = json.dumps({
                            "code": 200,
                            "isUpdeted": bool(_reached),
                            "message": "Updated successfully" if _reached
                                       else f"Unknown ShipperRef {shipper_ref}",
                        })
                        status_line = "HTTP/1.1 200 OK\r\n"
                        headers = (
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            f"Connection: close\r\n"
                            f"\r\n"
                        )
                        response = status_line + headers + body
                        writer.write(response.encode())
                        await writer.drain()
                        return

                    # 4. Look up Notion order
                    order = None
                    if shipper_ref:
                        try:
                            order = nc.find_order_by_shipper_ref(shipper_ref)
                        except Exception as e:
                            log.error(f"  filex_webhook: Notion lookup failed for {shipper_ref}: {e}")

                    incoming_tn = (payload.get("TrackingNo") or payload.get("Track_id") or "").strip()

                    # If ShipperRef didn't match, fall back to tracking number lookup.
                    # This handles cases where Notion stores the ORDER ID with formatting that
                    # differs from what we sent to Filex (e.g. "WA 67" in Notion vs "WA67" sent).
                    if not order and incoming_tn:
                        try:
                            linked = nc.query_orders_by_tracking(incoming_tn)
                        except Exception as e:
                            log.error(
                                f"  filex_webhook: fallback tracking lookup failed for {incoming_tn}: {e}"
                            )
                            linked = []
                        if linked:
                            order = linked[0]
                            log.info(
                                "  filex_webhook: ShipperRef %r not found, but tracking %s matched %d Notion row(s)",
                                shipper_ref, incoming_tn, len(linked),
                            )

                    if order is None:
                        log.warning(
                            f"  filex_webhook: unknown ShipperRef {shipper_ref!r} and tracking {incoming_tn!r}"
                        )
                        body = json.dumps({
                            "code": 200,
                            "isUpdeted": False,
                            "message": f"Unknown ShipperRef {shipper_ref}",
                        })
                        status_line = "HTTP/1.1 200 OK\r\n"
                        headers = (
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            f"Connection: close\r\n"
                            f"\r\n"
                        )
                        response = status_line + headers + body
                        writer.write(response.encode())
                        await writer.drain()
                        return

                    # 5. Stale-event guard
                    incoming_dt = _parse_filex_dt(order_date)
                    stored_last_update = order.get("last_update") or ""
                    if incoming_dt and stored_last_update:
                        try:
                            stored_dt = datetime.fromisoformat(
                                stored_last_update.replace("Z", "+00:00")
                            )
                            if stored_dt.tzinfo is None:
                                stored_dt = stored_dt.replace(tzinfo=timezone.utc)
                            if incoming_dt < stored_dt:
                                log.info(
                                    f"  filex_webhook: stale event for {shipper_ref} "
                                    f"({incoming_dt.isoformat()} < {stored_dt.isoformat()})"
                                )
                                body = json.dumps({
                                    "code": 200,
                                    "isUpdeted": True,
                                    "message": "Stale event ignored",
                                })
                                status_line = "HTTP/1.1 200 OK\r\n"
                                headers = (
                                    f"Content-Type: application/json\r\n"
                                    f"Content-Length: {len(body)}\r\n"
                                    f"Connection: close\r\n"
                                    f"\r\n"
                                )
                                response = status_line + headers + body
                                writer.write(response.encode())
                                await writer.drain()
                                return
                        except (ValueError, AttributeError):
                            # malformed stored date — proceed with update
                            pass

                    # 6. Find all linked rows (orders sharing the same tracking number — merged shipments)
                    incoming_tn = (payload.get("TrackingNo") or payload.get("Track_id") or "").strip()
                    all_orders_to_update = [order]
                    if incoming_tn:
                        try:
                            linked = nc.query_orders_by_tracking(incoming_tn)
                        except Exception as e:
                            log.error(
                                f"  filex_webhook: tracking lookup failed for {incoming_tn}: {e}"
                            )
                            linked = []
                        for o in linked:
                            if o["page_id"] != order["page_id"]:
                                all_orders_to_update.append(o)
                        if len(all_orders_to_update) > 1:
                            log.info(
                                f"  ↳ Fanout: {len(all_orders_to_update)} linked rows share "
                                f"tracking {incoming_tn} (refs: "
                                f"{[o.get('order_id') for o in all_orders_to_update]})"
                            )

                    # 7. Map status and update Notion (across all linked rows)
                    current_filex_status = order.get("filex_status")
                    new_status = filex_status_mapper.map_status(status_text, current_filex_status)
                    new_order_status = filex_status_mapper.order_status_from_filex(
                        new_status, order.get("order_status"),
                    )

                    for target in all_orders_to_update:
                        page_id = target["page_id"]
                        target_ref = target.get("order_id") or shipper_ref
                        try:
                            if new_status:
                                nc.set_filex_status(page_id, new_status)
                            nc.set_filex_notes(page_id, notes)
                            if incoming_dt:
                                nc.set_last_update(page_id, incoming_dt.isoformat())
                            if new_order_status:
                                nc.update_order_status(page_id, new_order_status)
                            log.info(
                                f"  ✓ Notion updated for {target_ref}: "
                                f"FILEX STATUS → {new_status!r}"
                                + (f", ORDER STATUS → {new_order_status!r}" if new_order_status else "")
                            )
                        except Exception as e:
                            log.error(
                                f"  filex_webhook: Notion write failed for {target_ref}: {e}"
                            )

                    body = json.dumps({
                        "code": 200,
                        "isUpdeted": True,
                        "message": "Updated successfully",
                    })
                    status_line = "HTTP/1.1 200 OK\r\n"
                    headers = (
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"Connection: close\r\n"
                        f"\r\n"
                    )

            elif "/whatchimp_webhook" in path:
                log.info(f"🔔 Incoming Webhook ({method}): {path}")
                log.info(f"  📦 RAW REQUEST:\n{request_text[:2000]}")
                
                # 1. Capture Query Parameters from URL
                params = {}
                if "?" in path:
                    query = path.split("?", 1)[1]
                    for pair in query.split("&"):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            params[k] = v
                
                # 2. Capture Parameters from POST body (JSON)
                if method == "POST":
                    try:
                        # Extract content after headers
                        content_len = 0
                        # Find the first blank line which separates headers from body
                        header_end_idx = 0
                        try:
                            header_end_idx = lines.index("")
                        except ValueError:
                            header_end_idx = len(lines)
                            
                        for line in lines[1:header_end_idx]:
                            if line.lower().startswith("content-length:"):
                                content_len = int(line.split(":")[1].strip())
                        
                        if content_len > 0:
                            # The body might already be in 'request_text' after the headers
                            # (separated by double \r\n)
                            body_parts = request_text.split('\r\n\r\n', 1)
                            if len(body_parts) > 1:
                                body_text = body_parts[1]
                            else:
                                body_text = ""
                                
                            # If we haven't read enough yet, read the rest
                            if len(body_text.encode()) < content_len:
                                remaining = content_len - len(body_text.encode())
                                try:
                                    extra_bytes = await asyncio.wait_for(reader.readexactly(remaining), timeout=2.0)
                                    body_text += extra_bytes.decode()
                                except:
                                    pass
                                    
                            log.debug(f"  POST Body: {body_text}")
                            
                            # Parse JSON if applicable
                            try:
                                post_data = json.loads(body_text)
                                if isinstance(post_data, dict):
                                    params.update(post_data)
                            except json.JSONDecodeError:
                                # Might be form-data? WhatChimp SKILL says it uses form-data too
                                for pair in body_text.split("&"):
                                    if "=" in pair:
                                        k, v = pair.split("=", 1)
                                        params[k] = v
                    except Exception as e:
                        log.debug(f"  Error reading POST body: {e}")
                
                log.info(f"  🔑 Parsed params: {params}")
                
                order_id = params.get("order_id")
                action = params.get("action")
                chat_id = params.get("chat_id") # Phone number from WhatChimp POST body

                # WhatChimp's `#order_id#` merge tag resolves to empty in flow webhook URLs
                # (the URL query arrives as `order_id=`), so the fallback below is the
                # primary resolution path for every button click. We identify the brand
                # from the payload's `postbackid` (unique per confirm button) or sender
                # phone, then scope the lookup to that brand's subscriber list only.
                brand_prefix = ""
                if not order_id and chat_id:
                    brand_prefix = wc.identify_brand_from_webhook(params)
                    if brand_prefix:
                        cfg = wc.BRAND_CONFIG[brand_prefix]
                        log.info(
                            f"  🔍 order_id missing — identified brand as {cfg['brand_display']} "
                            f"({brand_prefix}) via postbackid/sender. Looking up {chat_id} on "
                            f"phone_number_id {cfg['phone_number_id']}..."
                        )
                        try:
                            custom_fields = wc.get_subscriber_custom_fields(
                                chat_id, phone_number_id=cfg["phone_number_id"]
                            )
                            order_id = custom_fields.get("order_id")
                            # One contact spans every brand now, so its order_id may be
                            # another brand's last order: keep it only for this number's brands.
                            same_number = [p for p, c in wc.BRAND_CONFIG.items()
                                           if c["phone_number_id"] == cfg["phone_number_id"]]
                            if order_id and not wc.order_id_matches_brands(order_id, same_number):
                                log.warning(
                                    f"    ✗ contact's order_id {order_id} is not a {same_number} "
                                    f"order; trying the CRM instead"
                                )
                                order_id = None
                            if order_id:
                                log.info(f"    ✓ Recovered order_id from {brand_prefix} subscriber: {order_id}")
                            else:
                                log.warning(f"    ✗ {brand_prefix} subscriber has no order_id for {chat_id}")
                        except Exception as e:
                            log.error(f"    ✗ {brand_prefix} subscriber lookup failed: {e}")
                    else:
                        # Couldn't identify the brand — sweep all 5 as last resort
                        log.warning(
                            f"  ⚠️ Could not identify brand from webhook payload "
                            f"(postbackid={params.get('postbackid')!r}, "
                            f"bot={params.get('whatsapp_bot_username')!r}). "
                            f"Falling back to cross-brand sweep."
                        )
                        try:
                            custom_fields = wc.get_subscriber_custom_fields(chat_id)
                            order_id = custom_fields.get("order_id")
                            if order_id:
                                log.warning(f"    ⚠️ Cross-brand sweep returned: {order_id} (may be wrong brand!)")
                        except Exception as e:
                            log.error(f"    ✗ Cross-brand lookup failed: {e}")

                # Fallback: the subscriber had no synced order_id (e.g. the send-time
                # pre-sync to WhatChimp timed out). Recover the order straight from the
                # CRM by phone + brand so the confirm note is never silently lost.
                if not order_id and chat_id and brand_prefix:
                    # Shared numbers carry several brands (Customer Care = O/VL/LU),
                    # and identify_brand_from_webhook collapses them to one prefix —
                    # so search ALL brands on this number's phone_number_id.
                    try:
                        pnid = wc.BRAND_CONFIG[brand_prefix]["phone_number_id"]
                        group = [p for p, c in wc.BRAND_CONFIG.items()
                                 if c["phone_number_id"] == pnid]
                        matches = notion.find_orders_by_phone(chat_id, brand_prefixes=group)
                        if matches:
                            order_id = matches[0].get("order_id")
                            log.info(
                                f"  🛟 Recovered order_id via CRM phone fallback: {order_id} "
                                f"({len(matches)} match(es) in {group} for {chat_id})"
                            )
                        else:
                            log.warning(f"  ✗ CRM phone fallback: no {group} order for {chat_id}")
                    except Exception as e:
                        log.error(f"  ✗ CRM phone fallback failed: {e}")

                if order_id and (action in ("confirm", "process") or not action):
                    # Default action to 'process' if missing but we found an order_id
                    current_action = action or "process"
                    log.info(f"  ✓ Processing button click for order {order_id}")
                    
                    # GRQ OS records the press as a timeline event. It does
                    # not overwrite the internal note the way the Notion
                    # version did: in GRQ OS that field is the team's, and a
                    # bot standing on it would delete somebody's typing.
                    grq_ok = grqw.customer_confirmed(order_id, "Customer pressed Confirm on the WhatsApp template")
                    if grq_ok:
                        log.info("    ✓ GRQ OS: customer confirmation recorded for %s", order_id)
                    else:
                        log.error("    ✗ GRQ OS would not record the confirmation for %s", order_id)

                    if cutover.write_notion():
                        body = _note_confirm_in_notion(order_id)
                    else:
                        body = ('{"status": 1, "message": "Recorded"}' if grq_ok
                                else '{"status": 0, "message": "Not recorded"}')
                else:
                    log.warning(f"  ⚠️ Webhook received with insufficient params (Need order_id and action)")
                    body = '{"status": 1, "message": "Insufficient parameters"}'
                
                status_line = "HTTP/1.1 200 OK\r\n"
                headers = (
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n"
                    f"\r\n"
                )
            else:
                body = "OK | Order Bridge is Running"
                status_line = "HTTP/1.1 200 OK\r\n"
                headers = (
                    f"Content-Type: text/plain\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: close\r\n"
                    f"\r\n"
                )
            
            response = status_line + headers
            # HEAD requests should only return status line and headers
            if method != "HEAD":
                response += body
                
            writer.write(response.encode())
            await writer.drain()
        except Exception as e:
            log.debug(f"Health server handler error: {e}")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except:
                pass

    for attempt in range(max_retries):
        try:
            server = await asyncio.start_server(handle_request, "0.0.0.0", port)
            log.info(f"🌐 Health check server active on port {port} (supports GET/HEAD)")
            async with server:
                await server.serve_forever()
            break # Success
        except OSError as e:
            if e.errno in (98, 10048): # Port already in use
                if attempt < max_retries - 1:
                    log.warning(f"⚠️ Health server port {port} is in use (attempt {attempt+1}/{max_retries}). Retrying in {retry_delay}s...")
                    await asyncio.sleep(retry_delay)
                else:
                    log.error(f"❌ Failed to start health server after {max_retries} attempts: Port {port} is still in use.")
            else:
                log.error(f"❌ Failed to start health server: {e}")
                break


# ---------------------------------------------------------------------------
# Filex /print all command
# ---------------------------------------------------------------------------

FILEX_USERNAME       = os.getenv("FILEX_USERNAME")
FILEX_PASSWORD       = os.getenv("FILEX_PASSWORD")
FILEX_ACCOUNT_NUMBER = os.getenv("FILEX_ACCOUNT_NUMBER")
FILEX_API_BASE       = os.getenv("FILEX_API_BASE", "https://filex-shipperapi.dispatchex.com")
FILEX_TRACKING_BASE  = os.getenv("FILEX_TRACKING_BASE_URL", "https://www.filexexpress.ae/track?awb=")

# tg.TELEGRAM_FULFILLMENT_GROUP_ID is a string; coerce here for chat-id compares.
try:
    FULFILLMENT_GROUP_ID = int(tg.TELEGRAM_FULFILLMENT_GROUP_ID) if tg.TELEGRAM_FULFILLMENT_GROUP_ID else 0
except (TypeError, ValueError):
    FULFILLMENT_GROUP_ID = 0

# Single shared Filex client (token cached across calls)
_filex_client: FilexClient | None = None


def get_filex_client() -> FilexClient:
    """Lazy-init a singleton FilexClient so its auth token is reused."""
    global _filex_client
    if _filex_client is None:
        _filex_client = FilexClient(
            FILEX_USERNAME, FILEX_PASSWORD, FILEX_ACCOUNT_NUMBER, FILEX_API_BASE,
        )
    return _filex_client


def _eligible_processed() -> list[dict]:
    """
    Every Processed order /print all should look at, from whichever system is
    the book, in one shape.

    The classification below this - labelled already, or place it - reads
    `filex_status`, so the GRQ OS rows are given the same two states: empty
    for the ones to place, the courier's word for the ones already done. That
    keeps one classifier rather than two that can disagree about what
    "already labelled" means, which is the disagreement that buys a second
    label for a parcel that has one.
    """
    global _last_board
    _last_board = {}
    if not LABELS_FROM_GRQ_OS:
        return nc.query_filex_processed()

    board = grqw.labelling_board()
    _last_board = board
    rows = [grqw.to_filex_order(r) for r in (board.get("to_place") or [])]
    for r in (board.get("already_labelled") or []):
        rows.append({
            "order_id":        r.get("order_code"),
            "page_id":         r.get("order_id"),
            "filex_status":    r.get("delivery_status") or "Label Created",
            "tracking_number": r.get("awb"),
            "courier":         r.get("courier"),
        })
    return rows


# The labelling board _eligible_processed last read. run_print_all takes the
# no-courier list from it, so the warning and the run share one snapshot.
_last_board: dict = {}


def _private_driver_waiting() -> list[dict]:
    """Ticked for the private driver and not yet handed over."""
    return grqw.private_board() if LABELS_FROM_GRQ_OS else nc.query_private_driver_processed()


def _lock_pages(page_ids_by_ref: dict[str, list[str]]) -> str | None:
    """
    Claim these orders so a second run cannot take them. Returns the GRQ OS
    run id (None on the Notion path, or when GRQ OS would not open one).

    In Notion the lock is the "Filex Submitted" checkbox. In GRQ OS it is
    `label_run_id`, which `orders_for_labelling` excludes on - same idea, with
    an owner and a timestamp, so a run that dies half way can be seen rather
    than guessed at. While it is held the courier cannot be switched (0235).

    The run id is handed back rather than kept in a module global: /print all
    holds one run per courier at the same time (all locked before the first
    label is bought), and each is ended on its own.
    """
    if LABELS_FROM_GRQ_OS:
        ids = [pid for pids in page_ids_by_ref.values() for pid in pids if pid]
        run_id = grqw.begin_label_run(ids, worker="print-all")
        if not run_id:
            log.error("GRQ OS would not open a label run for %d order(s)", len(ids))
        return run_id
    for page_ids in page_ids_by_ref.values():
        for page_id in page_ids:
            nc.mark_filex_submitted(page_id, True)
    return None


def _unlock_pages(page_ids_by_ref: dict[str, list[str]], run_id: str | None = None) -> None:
    """
    Release the claim: in GRQ OS end `run_id` (and only that run); in Notion untick.

    Called on failure, and again after a successful run: `record_courier_labels`
    clears the lock on every order that came back with a tracking number, and
    this releases whatever the courier quietly did not return. Without it those sit
    locked out of the next /print all with nothing saying why. Ending a run
    twice is harmless: end_label_run only clears rows still holding it.
    """
    if LABELS_FROM_GRQ_OS:
        if run_id:
            grqw.end_label_run(run_id)
        return
    for page_ids in page_ids_by_ref.values():
        for page_id in page_ids:
            nc.mark_filex_submitted(page_id, False)


def _refused_tracking(entries: list[tuple[str, str, list[str]]],
                      orders_by_ref: dict[str, list[dict]] | None,
                      courier: str) -> tuple[list[str], list[str]]:
    """
    (confirmed_refused, unconfirmed) tracking numbers after a short write.

    Found by asking order by order (a read; recording again would raise false
    refusal flags). An order that reads back with another courier or another
    AWB was refused: that label can be cancelled. An order that cannot be read
    (not found, or the lookup fails) is unknown - its label may well be
    recorded, so it is never reported as one to cancel. When nothing can be
    asked, or every order reads back fine although the count was short, every
    number in the batch is unconfirmed: a bought label nobody knows about is
    the expensive mistake, a valid label cancelled by mistake is the other.
    """
    refused: list[str] = []
    unknown: list[str] = []
    if orders_by_ref:
        for ref, tn, _ids in entries:
            verdict = "recorded"
            for order in orders_by_ref.get(ref) or []:
                try:
                    row = grqw.label_one(order.get("order_id"))
                except Exception as e:  # noqa: BLE001
                    log.warning("could not read %s back from GRQ OS: %s", order.get("order_id"), e)
                    verdict = "unknown"
                    continue
                if not row or not row.get("found"):
                    verdict = "unknown"
                    continue
                if row.get("courier") != courier or (row.get("awb") or "") != tn:
                    verdict = "refused"
                    break
            if verdict == "refused":
                refused.append(tn)
            elif verdict == "unknown":
                unknown.append(tn)
    if not refused and not unknown:
        unknown = [tn for _ref, tn, _ids in entries]
    return refused, unknown


def _record_tracking(
    page_ids_by_ref: dict[str, list[str]],
    tracking_pairs: list[dict],
    orders_by_ref: dict[str, list[dict]] | None = None,
    courier: str = "filex",
    run_id: str | None = None,
    warnings: list[str] | None = None,
) -> list[str]:
    """
    Write the tracking back, to whichever system is the book.

    GRQ OS takes the whole batch in one call, by id, because Filex merges a
    customer's orders onto one shipment and `record_courier_labels` already
    knows how to spread one tracking number across several orders. It also
    refuses to relabel an order that already has a courier, which is the
    guard that matters if this is ever run twice. `courier` is who bought
    the labels (filex / expo); `run_id` is the GRQ OS lock to end afterwards.

    A refusal is not a success: the labels are bought either way. When GRQ OS
    writes fewer orders than were sent (or the call never lands), the message
    for the channel is appended to `warnings`, with the numbers to cancel; the
    caller posts it.

    The Notion path is Filex history only: Notion never held an Expo order.
    """
    if LABELS_FROM_GRQ_OS:
        name = courier_clients.label(courier)
        batch, written, entries = [], [], []
        for entry in tracking_pairs:
            ref, tn = entry.get("barcode"), entry.get("tracking_no")
            ids = [i for i in page_ids_by_ref.get(ref, []) if i]
            if not ids:
                log.warning("Returned ref %s is not in our locked set", ref)
                continue
            if not tn:
                continue
            batch.append({"tracking_no": tn, "order_ids": ids})
            entries.append((ref, tn, ids))
            written.append(tn)
            if len(ids) > 1:
                log.info(f"  ↳ Tracking {tn} covers {len(ids)} merged order(s) ({ref})")
        if batch:
            sent = sum(len(ids) for _ref, _tn, ids in entries)
            got = grqw.record_labels(batch, courier=courier)
            if got is None:
                # The labels are bought. Saying so loudly beats a silent gap
                # between what the courier thinks and what the team can see.
                log.error("%s labels placed but GRQ OS would not record %d shipment(s)", name, len(batch))
                if warnings is not None:
                    warnings.append(
                        f"⚠️ {len(batch)} {name} label(s) bought but GRQ OS could not record them. "
                        f"Do not re-run /print for these orders. Tracking: {', '.join(written)}")
            elif got < sent:
                refused, unknown = _refused_tracking(entries, orders_by_ref, courier)
                log.error("%s: GRQ OS wrote %d of %d order(s); refused %s, unconfirmed %s",
                          name, got, sent, refused, unknown)
                if warnings is not None and refused:
                    warnings.append(
                        f"⚠️ {len(refused)} {name} label(s) bought but GRQ OS refused them (courier changed?). "
                        f"Cancel them in the {name} portal: {', '.join(refused)}")
                if warnings is not None and unknown:
                    warnings.append(
                        f"⚠️ {len(unknown)} {name} label(s) may not have been recorded — check these in the "
                        f"{name} portal and the CRM before cancelling anything: {', '.join(unknown)}")
        _unlock_pages(page_ids_by_ref, run_id)   # release anything the courier did not return
        return written

    return _write_tracking_to_notion(page_ids_by_ref, tracking_pairs, orders_by_ref)


def _write_tracking_to_notion(
    page_ids_by_ref: dict[str, list[str]],
    tracking_pairs: list[dict],
    orders_by_ref: dict[str, list[dict]] | None = None,
) -> list[str]:
    """Write tracking + status + timestamps to every Notion row that placed.
    Returns the list of tracking numbers that were written (in placebulk order)."""
    now_iso = datetime.now(timezone.utc).isoformat()
    written = []
    for entry in tracking_pairs:
        ref = entry.get("barcode")
        tn = entry.get("tracking_no")
        page_ids = page_ids_by_ref.get(ref, [])
        if not page_ids:
            log.warning("Returned ref %s not in our locked set", ref)
            continue
        for page_id in page_ids:
            nc.set_tracking_info(page_id, tn, FILEX_TRACKING_BASE + tn)
            nc.set_filex_status(page_id, "Label Created")
            nc.set_dispatched_at(page_id, now_iso)
            nc.set_last_update(page_id, now_iso)
        if len(page_ids) > 1:
            log.info(f"  ↳ Wrote tracking {tn} to {len(page_ids)} merged Notion rows ({ref})")
        if tn:
            written.append(tn)
        _tell_grq_os_about_label(ref, tn, orders_by_ref)
    return written


def _tell_grq_os_about_label(ref: str, tracking_no: str, orders_by_ref: dict[str, list[dict]] | None) -> None:
    """
    Tell GRQ OS a Filex label exists, by order code.

    Eligibility for /print all still comes from Notion, because Notion is the
    source of truth while both run. But the label has to be recorded in GRQ OS
    the moment it is bought, or GRQ OS keeps showing the order as unlabelled -
    its Filex queue would be wrong, and worse, `order_for_label` would answer
    `place` for an order that already has a label and somebody would buy a
    second one.

    Matched on order code rather than id: the bridge is holding Notion rows
    here, and the code is what both systems agree on.
    """
    if not grqw.configured() or not tracking_no:
        return
    for order in (orders_by_ref or {}).get(ref, []):
        code = order.get("order_id")
        if not code:
            continue
        try:
            found = grqw.label_one(code)
            if not found.get("found"):
                log.warning("  GRQ OS has no order %s to record the label against", code)
                continue
            if found.get("action") == "refetch":
                continue          # already recorded; nothing to do
            grqw.record_labels([{"tracking_no": tracking_no, "order_ids": [found["order_id"]]}])
        except Exception as e:
            log.warning("  could not record the label in GRQ OS for %s: %s", code, e)


def _note_confirm_in_notion(order_id: str) -> str:
    """
    The old home of a Confirm press: overwrite the Notion internal note.

    Kept whole and unchanged so turning Notion back on restores exactly the
    behaviour that was there. Returns the WhatChimp response body.
    """
    try:
        target_order = notion.find_order_by_id(order_id)
        if not target_order:
            log.warning("    ⚠️ Order %s not found in Notion", order_id)
            return '{"status": 1, "message": "Order not found but acknowledged"}'
        if notion.update_internal_note(target_order["page_id"], "Bot log: Confirmed"):
            log.info("    ✓ Notion updated: Note -> Bot log: Confirmed")
            return '{"status": 1, "message": "Updated Notion"}'
        log.error("    ✗ Failed to update Notion note")
        return '{"status": 0, "message": "Notion update failed"}'
    except Exception as e:
        log.error("    ✗ Notion search/update failed: %s", e)
        return '{"status": 0, "message": "Notion error"}'


def _codes_in_ref(shipper_ref: str) -> list[str]:
    """
    The order codes behind one Filex shipment.

    Filex merges a customer's orders from one store onto a single label, and
    the ShipperRef is those codes joined with '+' ("AM3013+Di1665"). A status
    event for the shipment is a status event for every order on it.
    """
    return [c.strip() for c in (shipper_ref or "").split("+") if c.strip()]


def _tell_grq_os_about_courier(shipper_ref: str, status_text: str,
                               tracking_no: str, event_iso: str | None) -> int:
    """
    Forward a Filex webhook event to GRQ OS, by order code.

    Deliberately independent of the Notion lookup below it: none of that
    machinery is on this path, so it keeps working after Notion is gone.

    The mapping is not repeated here. `ingest_courier` maps the courier's word
    through `status_options`, drags the order status along for the three that
    mean something to the team, and refuses to walk back a decision a person
    made by hand. Two copies of that table would drift.

    Returns how many orders it reached, so the caller can tell "nothing
    matched" apart from "GRQ OS is down".
    """
    if not grq_os_ingest.configured():
        return 0
    reached = 0
    for code in _codes_in_ref(shipper_ref):
        try:
            if grq_os_ingest.courier({
                "order_code": code,
                "courier": "filex",
                "status": status_text,
                "awb": tracking_no or None,
                "at": event_iso or None,
            }):
                reached += 1
        except Exception as e:
            log.warning("  filex_webhook: GRQ OS update failed for %s: %s", code, e)
    return reached


# Validation reason categories — must match prefixes in build_payload's ValidationError messages.
_SKIP_CATEGORIES: list[tuple[str, str]] = [
    ("missing city in address", "Missing city in address"),
    ("invalid total",            "Invalid total"),
    ("missing phone",            "Missing phone"),
    ("missing customer name",    "Missing customer name"),
    ("missing address",          "Missing address"),
]


def _categorize_validation_error(msg: str) -> str:
    """Map a ValidationError message to one of the fixed category headers."""
    for prefix, header in _SKIP_CATEGORIES:
        if msg.startswith(prefix):
            return header
    return "Other"


def _format_validation_skip_message(
    skips_by_category: dict[str, list[tuple[str, str]]],
) -> str:
    """Build the single Telegram message body for validation skips.

    skips_by_category maps the category header to a list of (order_id, reason_detail).
    """
    total = sum(len(v) for v in skips_by_category.values())
    lines = [
        f"⚠️ Skipped {total} order(s) — fix and re-run /print or use /print <ID>:",
        "",
    ]
    for _, header in _SKIP_CATEGORIES:
        items = skips_by_category.get(header, [])
        if not items:
            continue
        lines.append(f"{header} ({len(items)}):")
        for oid, detail in items:
            short = (detail[:60] + "…") if len(detail) > 60 else detail
            lines.append(f"  • {oid} — {short}")
        lines.append("")
    other = skips_by_category.get("Other", [])
    if other:
        lines.append(f"Other ({len(other)}):")
        for oid, detail in other:
            short = (detail[:60] + "…") if len(detail) > 60 else detail
            lines.append(f"  • {oid} — {short}")
    return "\n".join(lines).rstrip()


def _format_already_labeled_message(rows: list[dict], reprinted: dict[str, list[dict]] | None = None) -> str:
    """
    Build the single Telegram message body for 'already has a label' skips.

    All Filex (and the Notion path, which has no courier): the message it has
    always been. Any other courier in the list: named, per line when mixed.
    `reprinted`: the rows whose label is printed again at the end of tonight's PDF
    (_reprints_by_courier); the header and each of their lines say so.
    """
    again = {id(r) for rs in (reprinted or {}).values() for r in rs}
    couriers = {(r.get("courier") or "filex") for r in rows}
    who = courier_clients.label(next(iter(couriers))) if len(couriers) == 1 else "courier"
    if again and len(again) == len(rows):
        lines = [f"ℹ️ {len(rows)} order(s) already have a {who} label from an earlier run (not shipped yet) — "
                 f"printed again at the end of tonight's {who} PDF:"]
    elif again:
        lines = [f"ℹ️ {len(rows)} order(s) already have a {who} label from an earlier run; "
                 f"{len(again)} printed again at the end of tonight's PDF:"]
    elif couriers == {"filex"}:
        lines = [
            f"ℹ️ {len(rows)} order(s) already have a Filex label — verify and tick \"Filex Submitted\":",
        ]
    else:
        lines = [f"ℹ️ {len(rows)} order(s) already have a {who} label:"]
    for r in rows:
        oid = r.get("order_id", "?")
        status = r.get("filex_status", "?") or "?"
        tn = r.get("tracking_number", "") or "(no tracking)"
        via = f" ({courier_clients.label(r.get('courier') or 'filex')})" if len(couriers) > 1 else ""
        mark = " 🔁 in the PDF" if id(r) in again else ""
        lines.append(f"  • {oid}{via} — status: {status}, tracking: {tn}{mark}")
    return "\n".join(lines)


def _reprints_by_courier(rows: list[dict]) -> dict[str, list[dict]]:
    """
    Already-labelled rows whose label can be fetched again, by courier: a tracking number and a courier set up on
    this bot. The rest stay in the message only.
    """
    out: dict[str, list[dict]] = {}
    for r in rows:
        courier = r.get("courier") or "filex"
        if (r.get("tracking_number") or "").strip() and courier_clients.configured(courier):
            out.setdefault(courier, []).append(r)
    return out


def _reprint_tns(rows: list[dict], skip: set[str] | frozenset = frozenset()) -> list[str]:
    """The rows' tracking numbers once each (merged orders share one), in board order, minus `skip`."""
    seen: list[str] = []
    for r in rows:
        tn = (r.get("tracking_number") or "").strip()
        if tn and tn not in seen and tn not in skip:
            seen.append(tn)
    return seen


def _reprint_line(rows: list[dict], name: str) -> str:
    """The caption line for earlier labels printed again: how many and which orders (at most 40 named)."""
    codes = [r.get("order_id", "?") for r in rows]
    shown = ", ".join(codes[:40]) + (f" (+{len(codes) - 40} more)" if len(codes) > 40 else "")
    return f"🔁 + {len(codes)} {name} label(s) from an earlier run, not shipped yet, at the end: {shown}"


async def _send_reprint_pdf(bot, chat_id: int, courier: str, rows: list[dict]) -> None:
    """Earlier labels on their own PDF: a courier with nothing new tonight, or a batch that could not include them."""
    name = courier_clients.label(courier)
    tns = _reprint_tns(rows)
    if not tns:
        return
    try:
        pdf = courier_clients.get_client(courier).get_label_pdf(tns)
    except Exception as e:  # noqa: BLE001 - tell the team and carry on with the rest of the run
        log.error("%s reprint fetch failed", courier, exc_info=True)
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ Could not fetch {len(tns)} earlier {name} label(s): {e}\nUse /print <ID> for each order.")
        return
    today = datetime.now().strftime("%Y-%m-%d")
    await _safe_send_document(
        bot, chat_id, document=pdf, filename=f"{courier}_labels_again_{today}_{len(tns)}.pdf",
        caption=_reprint_line(rows, name)[:1024])
    log.info("/print %s: %d earlier label(s) printed again on their own PDF", courier, len(tns))


async def _send_long_message(bot, chat_id: int, body: str, fallback_filename: str) -> None:
    """Send a single Telegram message; fall back to .txt attachment if too long."""
    LIMIT = 3800  # defensive margin under Telegram's 4096 char cap
    if len(body) <= LIMIT:
        await _safe_send_message(bot, chat_id, body)
        return
    await _safe_send_document(
        bot,
        chat_id,
        document=body.encode("utf-8"),
        filename=fallback_filename,
    )


def _grq_private_driver_orders() -> list[tuple[str, dict]]:
    """
    The private driver's orders, as TJR payloads.

    `source` is "api" rather than a new value: TJR's own database has a check
    constraint on that column, and inventing a value there to describe which
    of our systems asked is a second migration on a second database for no
    operational difference. It did arrive over an API, which is what the word
    means.

    A total that is not known is passed through as None so TJR's validation
    refuses it and the order lands in the skipped list with a reason. A label
    that collects nothing at the door is worse than a label nobody printed.
    """
    out: list[tuple[str, dict]] = []
    for r in grqw.private_board():
        address = (r.get("address") or "").strip()
        city = (r.get("city") or "").strip()
        if city and city.lower() not in address.lower():
            address = f"{address}, {city}" if address else city
        out.append((r.get("order_code") or "?", {
            "source":                "api",
            "grq_os_order_id":       r.get("order_id"),
            "order_ref":             r.get("order_code"),
            "customer_name":         r.get("customer") or "",
            "customer_phone":        r.get("phone") or "",
            "emirate":               extract_emirate(address),
            "address_details":       address,
            "cod_amount":            r.get("total") if r.get("total_known") else None,
            "product_details":       r.get("item_qty") or "",
            "delivery_instructions": r.get("internal_note") or "",
        }))
    return out


def _mark_private_driver_labelled(ref: str, payload: dict, order: dict) -> None:
    """
    The parcel has changed hands, so the courier changes with it.

    In Notion this was a checkbox and a tracking number. In GRQ OS it is a
    supersession: the order leaves Filex, TJR's status takes over, and the
    old Filex status is filed in the timeline as history. One courier at a
    time, one way - which is what stops the same parcel being counted in both
    sections.
    """
    if not grqw.supersede(payload.get("grq_os_order_id"), "tjr",
                          tracking=order.get("tracking_id"), status="created"):
        log.error("  TJR labelled %s but GRQ OS would not move it off Filex", ref)


async def _run_private_driver_labels(bot, chat_id):
    """Create Private-Driver orders in TJR (assigned to Subhan) and send their
    upgraded dashboard labels. Only orders with Private Driver checked that are NOT
    yet labeled (Private Label Created=False) are pulled — and they're marked after,
    so the SAME orders are never pulled again. Returns the result dict, or None on a
    hard failure. Shared by /print all (batch) and /pvt all (standalone)."""
    try:
        if LABELS_FROM_GRQ_OS:
            _tjr = process_private_driver_orders(
                SupabaseOrderRepository(), os.environ["TJR_TENANT_ID"],
                orders=_grq_private_driver_orders(),
                on_created=_mark_private_driver_labelled,
            )
        else:
            _tjr = process_private_driver_orders(SupabaseOrderRepository(), os.environ["TJR_TENANT_ID"])
    except Exception as e:
        await _safe_send_message(bot, chat_id, f"⚠️ TJR label step FAILED — private-driver orders not printed: {e}")
        log.error("TJR label step failed", exc_info=True)
        error_reporter.report("TJR private-driver label step failed", error_type="tjr_print_failed", exc=e)
        return None
    if _tjr["pdf"]:
        await _safe_send_document(
            bot, chat_id,
            document=_tjr["pdf"],
            filename=f"TJR_labels_{datetime.now().strftime('%Y-%m-%d')}_{len(_tjr['created'])}.pdf",
            caption=f"✅ TJR Logistics: {len(_tjr['created'])} private-driver label(s), assigned to driver.",
        )
    if _tjr["skipped"]:
        _lines = "\n".join(f"• {s['ref']}: {s['reason']}" for s in _tjr["skipped"])
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ TJR could NOT label {len(_tjr['skipped'])} private-driver order(s) — handle manually:\n{_lines}",
        )
        error_reporter.report(
            f"TJR skipped {len(_tjr['skipped'])} private-driver order(s) — no label generated",
            error_type="tjr_skipped",
            context={"refs": [s["ref"] for s in _tjr["skipped"]]},
        )
    if _tjr.get("label_error"):
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {len(_tjr['created'])} order(s) created in TJR (assigned to Subhan) but the LABEL "
            f"render failed — pull them from the dashboard. Error: {_tjr['label_error']}",
        )
        error_reporter.report(
            "TJR dashboard label render failed",
            error_type="tjr_label_fetch_failed",
            context={"created": len(_tjr["created"]), "error": _tjr["label_error"]},
        )
    return _tjr


async def cmd_pvt(update, context):
    """Dispatch /pvt:
       - /pvt all → label ALL Private-Driver orders (assigned to the private driver),
         with NO Filex step. Only un-labeled ones are pulled; never re-pulls labeled ones.
       - /pvt     → usage hint
    """
    args = context.args or []
    chat_id = update.effective_chat.id
    if len(args) == 1 and args[0].lower() == "all":
        await cmd_pvt_all(update, context)
        return
    await _safe_send_message(
        context.bot, chat_id,
        "Usage:\n  /pvt all — label every Private Driver order (assigned to the private driver). No Filex.",
    )


async def cmd_pvt_all(update, context):
    """/pvt all — generate TJR labels for Private-Driver orders ONLY (no Filex)."""
    chat_id = update.effective_chat.id
    bot = context.bot
    if FULFILLMENT_GROUP_ID and chat_id != FULFILLMENT_GROUP_ID:
        await _safe_send_message(bot, chat_id, "/pvt is only available in the fulfillment group.")
        return
    if not _TJR_AVAILABLE:
        await _safe_send_message(bot, chat_id, "⚠️ TJR integration is not available.")
        return
    user_id = update.effective_user.id if update.effective_user else "?"
    log.info("/pvt all triggered by %s in chat %s", user_id, chat_id)
    if _PRINT_LOCK.locked():
        await _safe_send_message(bot, chat_id, "⏳ A label run is already going - wait for its labels.")
        return
    async with _PRINT_LOCK:
        await run_pvt_all(bot, chat_id)


async def cmd_print(update, context):
    """Dispatch /print:
       - /print all           → bulk placement, every courier
       - /print filex|expo    → bulk placement, that courier's orders only
       - /print <ORDER_ID>    → single placement / label re-fetch
       - /print               → usage hint
       - /print AM 3030       → joined as 'AM 3030' for the Notion lookup
    """
    args = context.args or []
    if not args:
        chat_id = update.effective_chat.id
        await _safe_send_message(
            context.bot, chat_id,
            "Usage:\n  /print all          — print every Processed order\n"
            "  /print filex        — print only the Filex orders\n"
            "  /print expo         — print only the Expo orders\n"
            "  /print <ORDER_ID>   — print one order (e.g. /print AM3030)",
        )
        return
    if len(args) == 1 and args[0].lower() == "all":
        await cmd_print_all(update, context)
        return
    if len(args) == 1 and args[0].lower() in ("filex", "expo"):
        await cmd_print_all(update, context, what=args[0].lower())
        return
    order_id = " ".join(args)
    # One label run at a time: a single order bought while /print all is
    # placing could be the same order, or have its courier switched under it.
    if _PRINT_LOCK.locked():
        await _safe_send_message(context.bot, update.effective_chat.id,
                                 "⏳ A label run is going - try again when its labels are posted.")
        return
    async with _PRINT_LOCK:
        await cmd_print_one(update, context, order_id)


# One label run at a time, whoever starts it (Telegram or Discord): two runs
# at once would race for the same orders. begin_label_run locks orders in the
# database as well; this stops the second run before it buys anything.
_PRINT_LOCK = asyncio.Lock()


async def cmd_print_all(update, context, what: str = "all"):
    """
    /print all  — place every eligible order with its courier, write back
    tracking info, send each courier's airway-bill PDF to the fulfillment group.
    /print filex | /print expo — the same for that courier's orders only.
    """
    chat_id = update.effective_chat.id
    bot = context.bot

    # Restrict to fulfillment group only
    if FULFILLMENT_GROUP_ID and chat_id != FULFILLMENT_GROUP_ID:
        await _safe_send_message(bot, chat_id, "/print is only available in the fulfillment group.")
        return

    user_id = update.effective_user.id if update.effective_user else "?"
    log.info("/print %s triggered by %s in chat %s", what, user_id, chat_id)
    if _PRINT_LOCK.locked():
        await _safe_send_message(bot, chat_id, "⏳ A /print all is already running - wait for its labels.")
        return
    async with _PRINT_LOCK:
        await run_print_all(bot, chat_id, what=what)


async def discord_print_all(by: str, what: str = "all") -> None:
    """
    A label run started from Discord, reporting to #fulfillment.
      all    /print all   - every courier's labels (and the private-driver step when on)
      filex  /print filex - Filex orders only
      expo   /print expo  - Expo orders only
      pvt    /pvt all     - TJR labels for private-driver orders only, no courier
    """
    sink = discord.ChannelSink()
    name = "/pvt all" if what == "pvt" else ("/print all" if what == "all" else f"/print {what}")
    if _PRINT_LOCK.locked():
        await sink.send_message(None, "⏳ A label run is already going - wait for its labels.")
        return
    async with _PRINT_LOCK:
        await sink.send_message(None, f"🖨️ **{name}** started by {by}. Labels will be posted here.")
        try:
            if what == "pvt":
                await run_pvt_all(sink, 0)
            else:
                await run_print_all(sink, 0, what=what)
        except Exception as e:  # noqa: BLE001 - say so in the channel, then alert
            log.error("Discord %s failed", name, exc_info=True)
            await sink.send_message(None, f"⚠️ {name} stopped with an error: {e}")
            try:
                error_reporter.report(f"Discord {name} failed: {e}", severity="error")
            except Exception:  # noqa: BLE001
                pass


async def run_pvt_all(bot, chat_id) -> None:
    """The /pvt all run itself (TJR labels for private-driver orders). Telegram bot or ChannelSink."""
    if not _TJR_AVAILABLE:
        await _safe_send_message(bot, chat_id, "⚠️ TJR integration is not available.")
        return
    _tjr = await _run_private_driver_labels(bot, chat_id)
    if _tjr is not None and not _tjr["pdf"] and not _tjr["skipped"] and not _tjr.get("label_error"):
        await _safe_send_message(bot, chat_id, "No new private-driver orders to label.")


def split_by_courier(rows: list[dict], what: str = "all") -> dict[str, list[dict]]:
    """
    Orders to place, grouped by the courier the team picked (0235). Order kept.

    A row with no courier is Filex: the Notion path and anything written
    before couriers existed only ever meant Filex. `what` is "all" or one
    courier code; other couriers' rows are left out.
    """
    out: dict[str, list[dict]] = {}
    for r in rows:
        c = r.get("courier") or "filex"
        if what in ("all", c):
            out.setdefault(c, []).append(r)
    return out


def _no_courier_codes() -> list[str]:
    """
    Processed orders with no courier picked yet (orders_for_labelling.no_courier).

    Read from the board _eligible_processed just fetched, so the list and the
    rows it printed come from one snapshot. The Notion path has no such list.
    """
    return list(_last_board.get("no_courier") or []) if LABELS_FROM_GRQ_OS else []


async def run_print_all(bot, chat_id, what: str = "all") -> None:
    """
    The print run itself. `bot` is a Telegram bot or discord.ChannelSink.

    `what`: "all" (every courier, plus the private-driver step), or one courier
    code ("filex" / "expo") to book only that courier's orders. Each courier's
    orders are merged, placed and recorded on their own, into their own PDF.
    """
    # 0. Private-driver orders -> TJR own-driver labels (assigned to Subhan), a
    #    SEPARATE PDF from the courier flow below (couriers exclude these orders). The
    #    same step is runnable on its own via /pvt all. Failures are never swallowed.
    #    Only for /print all: /print filex|expo is that courier and nothing else.
    if what == "all":
        if _TJR_AVAILABLE and _TJR_PRINT_ENABLED:
            await _run_private_driver_labels(bot, chat_id)
        else:
            # TJR auto-step off here — just tell the team how many wait (use /pvt all).
            try:
                _pd = _private_driver_waiting()
                if _pd:
                    await _safe_send_message(bot, chat_id, f"ℹ️ {len(_pd)} private-driver order(s) not printed here — use /pvt all.")
            except Exception as e:
                log.warning("private-driver skip count failed: %s", e)

    # 1. Query every Processed order — no checkbox gates.
    eligible = _eligible_processed()

    # Processed with no courier picked: never guessed, listed once so somebody picks one.
    no_courier = _no_courier_codes()
    if no_courier:
        shown = ", ".join(no_courier[:60]) + (f" (+{len(no_courier) - 60} more)" if len(no_courier) > 60 else "")
        await _safe_send_message(
            bot, chat_id,
            "⚠️ No courier picked, not printed (tap Filex/Expo/Private on the order's "
            "#fulfillment post or set it on the CRM Processed board): " + shown,
        )

    if not eligible:
        if not no_courier:
            await _safe_send_message(bot, chat_id, "No orders with status Processed.")
        return

    # 2. Classify each row.
    already_labeled: list[dict] = []
    to_place: list[dict] = []

    for order in eligible:
        if (order.get("filex_status") or "").strip():
            already_labeled.append(order)
            continue
        to_place.append(order)

    # The already-labelled message goes once per run, not once per courier.
    # For /print <courier> only that courier's labels are listed.
    if what != "all":
        already_labeled = [o for o in already_labeled if (o.get("courier") or "filex") == what]
    # Labels made in an earlier run and not handed over yet are printed again at the end of that courier's PDF
    # (operator, 2027-01-01), so the packing team prints the whole night from one file.
    reprints = _reprints_by_courier(already_labeled)
    if already_labeled:
        body = _format_already_labeled_message(already_labeled, reprinted=reprints)
        await _send_long_message(bot, chat_id, body, "already_labeled.txt")

    groups = split_by_courier(to_place, what)
    if not groups:
        if reprints:
            for courier, rows in reprints.items():
                await _send_reprint_pdf(bot, chat_id, courier, rows)
            return
        if what == "all":
            await _safe_send_message(bot, chat_id, "No labels generated — all eligible orders were skipped.")
        else:
            await _safe_send_message(bot, chat_id, f"No {courier_clients.label(what)} orders to label.")
        return

    ready: dict[str, list[dict]] = {}
    for courier, orders in groups.items():
        if not courier_clients.configured(courier):
            await _safe_send_message(
                bot, chat_id,
                f"⚠️ {courier_clients.label(courier)} is not set up on the label bot yet - "
                f"{len(orders)} order(s) not printed.",
            )
            continue
        ready[courier] = orders

    # Lock EVERY courier's orders before the first label is bought. Locked
    # orders cannot have their courier switched (0235), so nobody can move an
    # Expo order to Filex while the Filex batch is at the courier and end up
    # with two labels. One run per courier, each ended on its own - and all of
    # them in the finally, whatever happens to the batches.
    run_ids: dict[str, str | None] = {}
    try:
        if LABELS_FROM_GRQ_OS:
            for courier, orders in ready.items():
                run_ids[courier] = _lock_pages({courier: [o.get("page_id") for o in orders]})

        # 3-7, once per courier: merge, build, place, record, PDF.
        for courier, orders in ready.items():
            state: dict = {}
            try:
                await _place_courier_batch(bot, chat_id, courier, orders,
                                           run_id=run_ids.get(courier), state=state,
                                           reprint=reprints.get(courier))
            except Exception as e:  # noqa: BLE001 - one courier's crash must not cost the other its labels
                log.error("/print %s failed (labels bought: %s)", courier, bool(state.get("placed")), exc_info=True)
                name = courier_clients.label(courier)
                if state.get("placed"):
                    # Bought and paid for, but not (all) recorded: the lock is
                    # released below, so a blind re-run would buy them again.
                    await _safe_send_message(
                        bot, chat_id,
                        f"⚠️ {name} labels stopped after the labels were bought — check the {name} portal "
                        f"before re-running /print.\nError: {e}")
                else:
                    await _safe_send_message(bot, chat_id, f"⚠️ {name} labels stopped with an error: {e}")
                error_reporter.report(f"/print {courier} failed: {e}", error_type="print_courier_failed", exc=e)
            # Earlier labels that did not make it into that PDF (the batch stopped early, or their fetch failed)
            # still go out, on their own.
            if reprints.get(courier) and not state.get("reprinted"):
                await _send_reprint_pdf(bot, chat_id, courier, reprints[courier])
        # A courier with earlier labels but nothing new tonight: their own PDF.
        for courier, rows in reprints.items():
            if courier not in ready:
                await _send_reprint_pdf(bot, chat_id, courier, rows)
    finally:
        for courier, run_id in run_ids.items():
            if not run_id:
                continue
            try:
                grqw.end_label_run(run_id)
            except Exception:  # noqa: BLE001 - the lock goes stale after 15 minutes anyway
                log.error("could not end the %s label run %s", courier, run_id, exc_info=True)


async def _place_courier_batch(bot, chat_id, courier: str, to_place: list[dict],
                               run_id: str | None = None, state: dict | None = None,
                               reprint: list[dict] | None = None) -> None:
    """
    Steps 3-7 of a print run for one courier: merge by (phone, store), build
    the payloads, place, record the tracking, post the PDF.

    `reprint`: this courier's orders labelled in an earlier run and not shipped
    yet; their labels are fetched on their own and added at the END of the PDF,
    named in the caption, and `state["reprinted"]` turns True. If that fetch
    fails the new labels still go out and the caller sends the earlier ones apart.

    GRQ OS: run_print_all has already locked this courier's orders under
    `run_id`; this never opens another run, and ends only its own. Notion
    (legacy): the "Filex Submitted" checkbox is ticked here, as it always was.

    `state["placed"]` turns True the moment the courier has accepted the
    batch, so a crash after that point is reported as "labels were bought".

    Filex and Expo are the same platform, so the payload builder and the
    client calls are the same; only the client (credentials, base URL), the
    name the team sees and the PDF filename change.
    """
    name = courier_clients.label(courier)
    skips_by_category: dict[str, list[tuple[str, str]]] = {}

    # 3. Group placeable orders by phone for auto-merge.
    from collections import defaultdict
    from whatchimp_client import clean_phone_number
    # Key by (phone, store): the same customer's orders merge onto one label, but orders
    # from different stores (different order-id prefixes) never merge — separate labels.
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    orphans: list[dict] = []
    for order in to_place:
        raw_phone = order.get("phone", "") or ""
        if not raw_phone:
            orphans.append(order)
            continue
        normalized = clean_phone_number(raw_phone)
        if not normalized:
            orphans.append(order)
            continue
        grouped[(normalized, merge_store_key(order.get("order_id")))].append(order)

    # 4. Build payloads — validation errors collected, not sent per-order.
    payloads: list[dict] = []
    page_ids_by_ref: dict[str, list[str]] = {}
    # Parallel mapping: ref -> list of original order dicts. For merged
    # shipments this gives us per-merged-order access to fulfillment_message_id
    # so we can post the same label PDF as a reply in EACH order's thread.
    orders_by_ref: dict[str, list[dict]] = {}

    def _record_skip(order_id: str, err_msg: str) -> None:
        category = _categorize_validation_error(err_msg)
        skips_by_category.setdefault(category, []).append((order_id, err_msg))

    for (phone, _store), group in grouped.items():
        if len(group) == 1:
            order = group[0]
            try:
                payload = build_payload(order)
            except ValidationError as e:
                _record_skip(order.get("order_id", "?"), str(e))
                continue
            payloads.append(payload)
            page_ids_by_ref[payload["ShipperRef"]] = [order["page_id"]]
            orders_by_ref[payload["ShipperRef"]] = [order]
        else:
            try:
                merged_payload = build_merged_payload(group)
            except ValidationError as e:
                # Merged group fails on the FIRST order's validation; report all members.
                for o in group:
                    _record_skip(o.get("order_id", "?"), str(e))
                continue
            payloads.append(merged_payload)
            page_ids_by_ref[merged_payload["ShipperRef"]] = [o["page_id"] for o in group]
            orders_by_ref[merged_payload["ShipperRef"]] = list(group)
            log.info(
                f"  ↳ Merging {len(group)} orders for phone {phone}: "
                f"{[o.get('order_id') for o in group]}"
            )

    for order in orphans:
        try:
            payload = build_payload(order)
        except ValidationError as e:
            _record_skip(order.get("order_id", "?"), str(e))
            continue
        payloads.append(payload)
        page_ids_by_ref[payload["ShipperRef"]] = [order["page_id"]]
        orders_by_ref[payload["ShipperRef"]] = [order]

    # 5. Send the skip message (single API call). The already-labelled one
    #    went once, before the per-courier loop.
    if skips_by_category:
        body = _format_validation_skip_message(skips_by_category)
        await _send_long_message(bot, chat_id, body, "validation_skips.txt")

    if not payloads:
        await _safe_send_message(bot, chat_id, f"No {name} labels generated — all eligible orders were skipped.")
        return

    # 6. Lock (Notion only - GRQ OS was locked up front), place, update.
    if not LABELS_FROM_GRQ_OS:
        _lock_pages(page_ids_by_ref)
    client = courier_clients.get_client(courier)
    try:
        result = client.place_orders(payloads)
    except Exception as e:
        _unlock_pages(page_ids_by_ref, run_id)
        await _safe_send_message(bot, chat_id, f"⚠️ {name} submission failed: {e}")
        log.error("%s placebulk failed", courier, exc_info=True)
        return
    if state is not None:
        state["placed"] = True

    tracking_pairs = result.get("trackingnos", [])
    notes: list[str] = []
    tracking_numbers = _record_tracking(page_ids_by_ref, tracking_pairs, orders_by_ref,
                                        courier=courier, run_id=run_id, warnings=notes)
    for note in notes:
        await _safe_send_message(bot, chat_id, note)

    # 7. Fetch a single combined PDF for all placed shipments and post it
    # with a summary caption (totals + merged groups).
    if not tracking_numbers:
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {name} returned 'success' but no tracking numbers — verify in {name} portal.",
        )
        return

    # Count orders vs shipments. Mergers collapse N orders into 1 shipment.
    total_orders = 0
    merge_groups: list[str] = []
    for entry in tracking_pairs:
        if not entry.get("tracking_no"):
            continue
        ref = entry.get("barcode")
        merged = orders_by_ref.get(ref) or []
        total_orders += len(merged) if merged else 1
        if len(merged) > 1:
            merge_groups.append(" + ".join(o.get("order_id", "?") for o in merged))
    total_shipments = len(tracking_numbers)

    try:
        pdf_bytes = client.get_label_pdf(tracking_numbers)
    except Exception as e:
        await _safe_send_message(
            bot, chat_id,
            f"✅ Placed {total_orders} order(s) into {total_shipments} {name} shipment(s), "
            f"but label PDF fetch failed: {e}\n"
            f"Use /print <ID> for each order to retrieve the label.",
        )
        log.error("%s label pdf fetch failed", courier, exc_info=True)
        return

    summary = f"✅ Placed {total_orders} order(s) into {total_shipments} shipment(s). {name} labels attached."

    # Earlier labels (made in a previous run, not shipped yet) go at the END of the same PDF, fetched on their own
    # so a bad old tracking number can never cost tonight's new labels.
    extra = 0
    if reprint:
        tns = _reprint_tns(reprint, skip=set(tracking_numbers))
        try:
            if tns:
                pdf_bytes = merge_pdfs(pdf_bytes, client.get_label_pdf(tns))
                extra = len(tns)
                summary = f"{summary}\n{_reprint_line(reprint, name)}"
            if state is not None:
                state["reprinted"] = True
        except Exception:  # noqa: BLE001 - the caller sends them on their own instead
            log.warning("%s: could not add %d earlier label(s) to the PDF", courier, len(tns), exc_info=True)

    if merge_groups:
        merge_block = "\n".join(f"• {g}" for g in merge_groups)
        caption_full = f"{summary}\n\nMerged shipments:\n{merge_block}"
    else:
        caption_full = summary

    # Telegram caption hard cap is 1024 chars. If we overflow, send a short
    # caption and post the merged-groups list as a separate follow-up message.
    follow_up: str | None = None
    if len(caption_full) > 1024:
        caption_to_send = summary[:1024]
        follow_up = "Merged shipments:\n" + "\n".join(f"• {g}" for g in merge_groups) if merge_groups else None
    else:
        caption_to_send = caption_full

    today = datetime.now().strftime("%Y-%m-%d")
    filename = f"{courier}_labels_{today}_{total_shipments + extra}.pdf"
    await _safe_send_document(
        bot, chat_id,
        document=pdf_bytes,
        filename=filename,
        caption=caption_to_send,
    )
    if follow_up:
        await _safe_send_message(bot, chat_id, follow_up)
    log.info(
        "/print %s completed: %d orders, %d shipments, PDF %d bytes, %d merged groups",
        courier, total_orders, total_shipments, len(pdf_bytes), len(merge_groups),
    )


def _resolve_order_id(raw: str) -> dict | None:
    """Look up an order in Notion, tolerating WA127/WA 127 spelling variants.

    Returns the parsed order dict on first match, or None if no variant matches.
    """
    candidates = [raw]
    if " " not in raw and len(raw) >= 3 and raw[:2].isalpha() and raw[2:3].isdigit():
        candidates.append(f"{raw[:2]} {raw[2:]}")
    if " " in raw:
        candidates.append(raw.replace(" ", ""))
    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        order = nc.find_order_by_shipper_ref(cand)
        if order:
            return order
    return None


def _resolve_one_for_label(order_id: str) -> dict | None:
    """
    One order from GRQ OS, in the shape /print <ID> has always worked with.

    `order_for_label` answers the whole question in one call - is it
    printable, has it already got a label, is it the private driver's - and
    carries the payload fields with it, so nothing here has to go looking
    twice and get two different answers.
    """
    row = grqw.label_one(order_id)
    if not row.get("found"):
        return None
    out = grqw.to_filex_order(row)
    out.update({
        "order_status":    "Processed" if row.get("printable") else (row.get("status") or ""),
        "printable":       bool(row.get("printable")),
        "action":          row.get("action"),
        # `refetch` is the only state that means "a label already exists".
        "filex_status":    row.get("delivery_status") or ("Label Created" if row.get("action") == "refetch" else ""),
        "tracking_number": row.get("awb") or "",
        # The order's courier (labelled, else planned; 0236). Places and refetches go to it.
        "courier":         row.get("courier") or row.get("planned_courier") or out.get("courier"),
    })
    return out


async def cmd_print_one(update, context, order_id: str) -> None:
    """
    /print <ORDER_ID> — single-order placement OR label re-fetch.

    cmd_print holds _PRINT_LOCK around this. Must not be called while holding
    _PRINT_LOCK (asyncio.Lock is not re-entrant).
    """
    chat_id = update.effective_chat.id
    bot = context.bot

    if FULFILLMENT_GROUP_ID and chat_id != FULFILLMENT_GROUP_ID:
        await _safe_send_message(bot, chat_id, "/print is only available in the fulfillment group.")
        return

    user_id = update.effective_user.id if update.effective_user else "?"
    log.info("/print %r triggered by %s in chat %s", order_id, user_id, chat_id)

    # 1. Lookup with spelling-variant tolerance.
    order = _resolve_one_for_label(order_id) if LABELS_FROM_GRQ_OS else _resolve_order_id(order_id)
    if not order:
        await _safe_send_message(bot, chat_id, f"⚠️ Order {order_id} not found in CRM.")
        return

    canonical_id = order.get("order_id") or order_id

    # 2. Status gate. GRQ OS answers this as a boolean rather than a word, so
    #    renaming a status cannot quietly turn the gate off.
    status = (order.get("order_status") or "").strip()
    printable = order["printable"] if "printable" in order else (status == "Processed")
    if not printable:
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {canonical_id} status is \"{status or '(blank)'}\" — only \"Processed\" orders can be printed.",
        )
        return

    # A parcel going to the private driver must not be given a courier label.
    if order.get("action") == "private_driver":
        await _safe_send_message(
            bot, chat_id,
            f"ℹ️ {canonical_id} is ticked for the private driver — use /pvt all, not /print.",
        )
        return

    # Processed with no courier picked: never guessed.
    if order.get("action") == "no_courier":
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {canonical_id} has no courier picked. Tap Filex or Expo on its #fulfillment post "
            f"or set it on the CRM Processed board, then /print it.",
        )
        return

    # The order's courier: Filex and Expo are the same platform, different
    # accounts. The Notion path has no courier field and only ever meant Filex.
    courier = order.get("courier") or "filex"
    name = courier_clients.label(courier)
    if courier not in courier_clients.codes():
        await _safe_send_message(
            bot, chat_id,
            f"ℹ️ {canonical_id} is with {name}, not a label courier - nothing to print here.",
        )
        return
    if not courier_clients.configured(courier):
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {name} is not set up on the label bot yet - {canonical_id} not printed.",
        )
        return
    client = courier_clients.get_client(courier)

    # 3. Already-labeled branch: re-fetch existing label, no placement.
    filex_status = (order.get("filex_status") or "").strip()
    if filex_status:
        tn = (order.get("tracking_number") or "").strip()
        if not tn:
            await _safe_send_message(
                bot, chat_id,
                f"⚠️ {canonical_id} has {name.upper()} STATUS but no tracking number. Manual investigation needed.",
            )
            return
        try:
            pdf_bytes = client.get_label_pdf([tn])
        except Exception as e:
            await _safe_send_message(
                bot, chat_id,
                f"⚠️ {canonical_id} label fetch failed: {e}",
            )
            log.error("/print %s label fetch failed", canonical_id, exc_info=True)
            return
        today = datetime.now().strftime("%Y-%m-%d")
        await _safe_send_document(
            bot, chat_id,
            document=pdf_bytes,
            filename=f"{canonical_id.replace(' ', '_')}_{today}.pdf",
            caption=f"ℹ️ {canonical_id} already has a {name} label. Status: {filex_status}. Tracking: {tn}.",
        )
        return

    # 4. Fresh placement branch.
    try:
        payload = build_payload(order)
    except ValidationError as e:
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {canonical_id} cannot be placed: {e}. Fix the order in CRM and retry.",
        )
        return

    page_ids_by_ref = {payload["ShipperRef"]: [order["page_id"]]}
    orders_by_ref = {payload["ShipperRef"]: [order]}
    run_id = _lock_pages(page_ids_by_ref)
    try:
        try:
            result = client.place_orders([payload])
        except Exception as e:
            _unlock_pages(page_ids_by_ref, run_id)
            await _safe_send_message(bot, chat_id, f"⚠️ {canonical_id} {name} submission failed: {e}")
            log.error("/print %s placebulk failed", canonical_id, exc_info=True)
            return

        tracking_pairs = result.get("trackingnos", [])
        notes: list[str] = []
        written = _record_tracking(page_ids_by_ref, tracking_pairs, orders_by_ref,
                                   courier=courier, run_id=run_id, warnings=notes)
    finally:
        if run_id:          # GRQ OS only; harmless if _record_tracking already ended it
            grqw.end_label_run(run_id)
    for note in notes:
        await _safe_send_message(bot, chat_id, note)
    if not written:
        await _safe_send_message(
            bot, chat_id,
            f"⚠️ {canonical_id} placed but {name} returned no tracking number — verify in {name} portal.",
        )
        return

    tn = written[0]
    try:
        pdf_bytes = client.get_label_pdf([tn])
    except Exception as e:
        await _safe_send_message(
            bot, chat_id,
            f"✅ {canonical_id} placed (tracking: {tn}), but label fetch failed: {e}",
        )
        log.error("/print %s label fetch failed after placement", canonical_id, exc_info=True)
        return

    today = datetime.now().strftime("%Y-%m-%d")
    await _safe_send_document(
        bot, chat_id,
        document=pdf_bytes,
        filename=f"{canonical_id.replace(' ', '_')}_{today}.pdf",
        caption=f"✅ {canonical_id} placed. Tracking: {tn}.",
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def run_bridge():
    """Run both the Notion poller and Telegram bot concurrently."""
    log.info("=" * 60)
    log.info("  Notion ↔ Telegram Order Bridge")
    log.info(f"  Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log.info("=" * 60)
    log.info("")

    # Build the Telegram application
    app = Application.builder().token(tg.TELEGRAM_BOT_TOKEN).build()

    # Register command handlers (pass notion_client module)
    handlers = tg.create_command_handlers(notion)
    for handler in handlers:
        app.add_handler(handler)

    # Filex /print command (fulfillment group only — guarded inside the handler)
    app.add_handler(CommandHandler("print", cmd_print))
    app.add_handler(CommandHandler("pvt", cmd_pvt))

    # Initialize the application and get bot
    await app.initialize()
    bot = app.bot

    # Test connections
    me = await bot.get_me()
    log.info(f"✓ Telegram bot: @{me.username}")

    notion_ok = notion.test_connection()
    if not notion_ok:
        log.error("❌ Notion connection failed. Check your NOTION_API_KEY and NOTION_DATABASE_ID.")
        return

    # Show tracking info message
    log.info("  Native Notion Checkbox tracking is ENABLED (replaces local JSON)")

    log.info("")
    log.info("🚀 Bridge is running! Listening for orders...")
    log.info(f"   Polling Notion every {POLL_INTERVAL_SECONDS}s for Confirmed orders")
    log.info("   Listening for #cost, #note, #reset, #status commands and /print in Telegram")
    log.info("   Press Ctrl+C to stop")
    log.info("")

    # Start the bot's updater (for receiving messages)
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)

    # Run the Notion poller as a concurrent task
    poller_task = asyncio.create_task(notion_poller_loop(bot))

    # Start health check server (for uptime monitoring)
    health_task = asyncio.create_task(start_health_server())

    try:
        # Keep running until interrupted
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        log.info("Shutting down...")
    finally:
        poller_task.cancel()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        log.info("Bridge stopped.")


async def run_test():
    """Test connections only."""
    log.info("Testing connections...")
    log.info("")

    # Test Notion
    notion_ok = notion.test_connection()
    log.info("")

    # Test Telegram
    telegram_ok = await tg.test_connection()
    log.info("")

    if notion_ok and telegram_ok:
        log.info("✅ All connections OK — ready to run!")
    else:
        log.error("❌ Some connections failed. Check your .env settings.")


async def run_poll_once():
    """Poll once and exit (useful for testing)."""
    log.info("Polling Notion once...")

    bot = Bot(token=tg.TELEGRAM_BOT_TOKEN)

    count = await poll_notion_once(bot)
    log.info(f"Done. Processed {count} order(s).")


def main():
    # Handle Ctrl+C gracefully
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    parser = argparse.ArgumentParser(
        description="Notion ↔ Telegram Order Bridge",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python execution/order_bridge.py             # run the bridge
  python execution/order_bridge.py --test      # test connections
  python execution/order_bridge.py --poll-once # poll once and exit
        """,
    )
    parser.add_argument("--test", action="store_true", help="Test connections only")
    parser.add_argument("--poll-once", action="store_true", help="Poll Notion once and exit")
    args = parser.parse_args()

    try:
        if args.test:
            asyncio.run(run_test())
        elif args.poll_once:
            asyncio.run(run_poll_once())
        else:
            asyncio.run(run_bridge())
    except KeyboardInterrupt:
        log.info("Bridge stopped by user (Ctrl+C).")


if __name__ == "__main__":
    import error_reporter
    error_reporter.install("order-bridge", host="gcp-vm")
    main()
