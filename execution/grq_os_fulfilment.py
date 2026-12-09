"""
grq_os_fulfilment.py
====================
The fulfilment bridge's client for GRQ OS.

order_bridge.py has always found its work by asking Notion which orders are
`CONFIRMED | PROCESSING`. This asks GRQ OS instead, through the same signed
ingest endpoint every other automation here uses.

Four calls, matching the four things the bridge has to say:

    claim(n)                  give me up to n orders, and tick them so a
                              second poller cannot take the same ones
    albums_sent(id, k, msg)   album k landed
    finish(id, total)         all of them landed; the order is Processed
    release(id, why)          the send failed; untick it for the next cycle

Unlike grq_os_ingest, a failure here is NOT silent. That client is
fire-and-forget because a GRQ OS problem must never become a Notion capture
outage. This one is the other way round: if the claim fails the bridge simply
has no work, and if a checkpoint fails the bridge must know, because the
alternative is sending the same album twice.

Inert unless GRQ_OS_URL and GRQ_OS_INGEST_SECRET are both set.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time

import httpx

import grq_os_db as db
import grq_os_work as work

log = logging.getLogger("order_bridge.grq_os")

# Config is read at call time, not at import. Reading it at import makes the
# module silently inert whenever it is imported before load_dotenv runs - and
# inert looks exactly like "nothing to do". That is the same shape as the
# grq-ac bug where empty config quietly turned a signature check off.


def _url() -> str:
    return os.getenv("GRQ_OS_URL", "").strip().rstrip("/")


def _secret() -> str:
    return os.getenv("GRQ_OS_INGEST_SECRET", "").strip()


def _bypass() -> str:
    return os.getenv("GRQ_OS_BYPASS", "").strip()


TIMEOUT = float(os.getenv("GRQ_OS_TIMEOUT", "30"))


def configured() -> bool:
    return bool(_url() and _secret())



# A dropped connection is worth another go; an HTTP answer is not. Only the
# transport failures are retried - httpx.TransportError covers timeouts,
# connect/read/write errors and protocol errors, which is where the TLS
# handshake timeout lands.
_ATTEMPTS = 3
_BACKOFF_SECONDS = 1.5


def _post_with_retry(url: str, raw: bytes, headers: dict, what: str):
    """
    POST, retrying only when the request never got an answer.

    Returns the response, or None when every attempt failed in transit.
    Safe to retry: every endpoint these clients call is idempotent, and the
    calls that matter most run after a message has already been sent - the
    one case where giving up quietly causes a customer to be messaged twice.
    """
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return httpx.post(url, content=raw, headers=headers, timeout=TIMEOUT)
        except httpx.TransportError as e:
            if attempt == _ATTEMPTS:
                log.error("GRQ OS %s failed after %d attempts: %s", what, _ATTEMPTS, e)
                return None
            log.warning("GRQ OS %s did not get through (%s); retrying %d/%d",
                        what, e, attempt + 1, _ATTEMPTS)
            time.sleep(_BACKOFF_SECONDS * attempt)
        except Exception as e:
            # Not a transport problem - repeating it will not help.
            log.error("GRQ OS %s failed: %s", what, e)
            return None
    return None




def _try_direct(payload: dict):
    """
    (handled, body) - False when this one still needs the endpoint.

    `photos` is the reason this is a table rather than a blanket switch: it
    downloads images and writes them to storage, which Postgres cannot do.
    """
    if not db.enabled():
        return False, None
    entry = work._FULFILMENT_DIRECT.get(payload.get("action"))
    if entry is None:
        return False, None
    fn, args, envelope = entry(payload)
    try:
        return True, envelope(db.rpc(fn, args))
    except db.Failed as e:
        log.error("GRQ OS fulfilment %s direct: %s", payload.get("action"), e)
        return True, None


def _post(payload: dict) -> dict | None:
    """Signed POST. Returns the parsed body, or None if anything went wrong."""
    handled, body = _try_direct(payload)
    if handled:
        return body

    if not configured():
        return None
    raw = json.dumps(payload, ensure_ascii=False)
    # Sign the exact bytes sent: an Arabic customer name 401s otherwise.
    sig = hmac.new(_secret().encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "x-grq-signature": sig}
    if _bypass():
        headers["x-vercel-protection-bypass"] = _bypass()
    res = _post_with_retry(f"{_url()}/api/ingest/fulfilment", raw.encode("utf-8"), headers,
                           f"fulfilment {payload.get('action')}")
    if res is None:
        return None
    if res.status_code != 200:
        log.error(
            "GRQ OS fulfilment %s returned %s: %s",
            payload.get("action"), res.status_code, res.text[:200],
        )
        return None
    return res.json()


def claim(limit: int = 20, worker: str = "order-bridge", stale_minutes: int = 10) -> list[dict]:
    """Orders to send, already ticked so nobody else takes them."""
    body = _post({"action": "claim", "limit": limit, "worker": worker, "stale_minutes": stale_minutes})
    return (body or {}).get("orders") or []


def adopt_photos(order_code: str, images: list[str]) -> list[str]:
    """
    Give GRQ OS links that are about to expire; get back permanent ones.

    GRQ OS copies the bytes into its own bucket, puts them on the order and
    its line items, and returns the new URLs in the order given. An empty
    list back means none of them could be kept, which is worth a log and not
    worth blocking the send: a caption with no photographs still beats no
    order in the group.
    """
    body = _post({"action": "photos", "order_code": order_code, "images": images})
    if body is None:
        return []
    for note in body.get("skipped") or []:
        log.warning("  %s: photo not kept - %s", order_code, note)
    return body.get("urls") or []


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def match_line_photos(items: list[dict], line_items: list[dict]) -> dict[str, str]:
    """
    GRQ OS item id -> the photo Telegram used for that item (2026-11-03).

    Telegram reads each line's photo off the Shopify order itself, which is the
    variant actually bought; GRQ OS's stored photo could be the product's
    featured one (another colour). Matched on title + variant, then title,
    then position when both lists are the same length. Pure.
    """
    pool = [li for li in (line_items or []) if li.get("image")]
    out: dict[str, str] = {}
    left = [it for it in (items or []) if it.get("id")]

    def take(pred):
        for it in list(left):
            for k, li in enumerate(pool):
                if pred(it, li):
                    out[str(it["id"])] = li["image"]
                    left.remove(it)
                    pool.pop(k)
                    break

    take(lambda it, li: _norm(it.get("product_title")) == _norm(li.get("title"))
         and _norm(it.get("variant")) == _norm(li.get("variant")))
    take(lambda it, li: _norm(it.get("product_title")) == _norm(li.get("title")))
    if left and len(left) == len(pool):
        for it, li in zip(left, pool):
            out[str(it["id"])] = li["image"]
    return out


def _units(rows: list[dict]) -> int:
    return sum(max(1, int(r.get("quantity") or 1)) for r in rows or [])


def trim_to_crm(items: list[dict], lines: list[dict], images: list[str],
                compress=lambda u: u) -> tuple[list[str], list[dict]]:
    """
    The album for what is still on the order in GRQ OS (2026-12-09).

    The pictures and sizes come off the Shopify order page, which never
    changes: an item removed in the CRM (4 items, the customer dropped one)
    still went to the packers. When the CRM and the page agree - same lines,
    same units - the page is used exactly as before. When they differ, the
    CRM decides what is packed: each CRM item keeps its Shopify line's
    variant photo and size where one matches (title + variant, then title),
    at the CRM's quantity; one with no match uses GRQ OS's own photo; a
    Shopify line no CRM item claims is dropped. Pure.
    """
    if not items or (len(items) == len(lines or []) and _units(items) == _units(lines)):
        return images, lines
    pool = list(enumerate(lines or []))
    picked: dict[int, dict] = {}

    def take(pred):
        for i, it in enumerate(items):
            if i in picked:
                continue
            for k, (_, li) in enumerate(pool):
                if pred(it, li):
                    picked[i] = li
                    pool.pop(k)
                    break

    take(lambda it, li: _norm(it.get("product_title")) == _norm(li.get("title"))
         and _norm(it.get("variant")) == _norm(li.get("variant")))
    take(lambda it, li: _norm(it.get("product_title")) == _norm(li.get("title")))

    out_images: list[str] = []
    out_lines: list[dict] = []
    for i, it in enumerate(items):
        qty = max(1, int(it.get("quantity") or 1))
        li = picked.get(i)
        if li is not None:
            url = li.get("image") or (it.get("image_url") or "").strip()
            out_lines.append({**li, "quantity": qty})
            if url:
                out_images.extend([compress(url) if li.get("image") else url] * qty)
        else:
            url = (it.get("image_url") or "").strip()
            out_lines.append({"title": it.get("product_title") or it.get("sku") or "Item",
                              "variant": it.get("variant") or "", "quantity": qty,
                              "image": url or None})
            if url:
                out_images.extend([url] * qty)
    return out_images, out_lines


def fit_to_crm(order: dict, items: list[dict], fetch, compress=lambda u: u) -> bool:
    """
    Read a single (not merged) Shopify order's page once and trim it to the
    CRM's items, leaving `image_urls` and `line_items` on the order so the
    sender uses them instead of reading the page again. A typed order, a
    merged one (combine_merged does its parts) or a page that gives nothing
    is left to the sender as before. Returns True when it set them.
    """
    url = order.get("order_source_url") or ""
    if not url or order.get("merged_parts"):
        return False
    holder: dict = {}
    try:
        got = fetch(url, holder) or []
    except Exception as e:  # noqa: BLE001 - the sender reads it again on its own
        log.warning("  %s: Shopify page failed before the send: %s", order.get("order_id"), e)
        return False
    lines = holder.get("line_items") or []
    if not got and not lines:
        return False
    imgs, kept = trim_to_crm(items, lines, got, compress)
    if kept is not lines:
        log.info("  %s: edited in GRQ OS - sending its %d unit(s), not the Shopify page's %d",
                 order.get("order_id"), _units(items), _units(lines))
    order["image_urls"] = imgs
    order["line_items"] = kept
    return True


def correct_photos(order_code: str, items: list[dict], photos: dict[str, str]) -> int:
    """
    Put Telegram's photos on GRQ OS's items where they differ, so the order,
    costing, Discord and /images all show the variant bought. Best effort: a
    failure is logged and never holds up the send. Returns how many changed.
    """
    changed = [{"item_id": i, "image_url": u} for i, u in photos.items()
               if u and u != next((it.get("image_url") for it in items if str(it.get("id")) == i), None)]
    if not changed or not db.enabled():
        return 0
    try:
        db.rpc("set_item_photos", {"p_order_code": order_code, "p_photos": changed})
        return len(changed)
    except db.Failed as e:
        log.warning("  %s: photos not corrected in GRQ OS - %s", order_code, e)
        return 0


def albums_sent(order_id: str, sent: int, message_id: int | None = None) -> bool:
    return _post({"action": "albums", "order_id": order_id, "sent": sent, "message_id": message_id}) is not None


def finish(order_id: str, total_albums: int | None = None) -> bool:
    return _post({"action": "finish", "order_id": order_id, "total_albums": total_albums}) is not None


def release(order_id: str, reason: str | None = None) -> bool:
    return _post({"action": "release", "order_id": order_id, "reason": reason}) is not None


def to_bridge_order(claimed: dict) -> dict:
    """
    A claimed GRQ OS order in the shape telegram_client.send_order_to_group
    already expects, so the sender itself does not change.

    Images are deliberately left to the sender: it fetches the *variant*
    picture and the size from the Shopify order-status page, which is what
    somebody packing needs to see. GRQ OS's own per-product picture goes in as
    `image_urls`, which the sender uses only when that fetch comes back empty
    - the hand-typed orders, where it is the only picture there is.
    """
    items = claimed.get("items") or []

    parts = []
    for it in items:
        title = (it.get("product_title") or it.get("sku") or "Item").strip()
        variant = (it.get("variant") or "").strip()
        qty = it.get("quantity") or 1
        parts.append(f"{title}{f' ({variant})' if variant else ''} x{qty}")

    # One picture per unit, the same convention the GraphQL path uses.
    fallback_images: list[str] = []
    for it in items:
        url = (it.get("image_url") or "").strip()
        if url:
            fallback_images.extend([url] * int(it.get("quantity") or 1))

    # Orders merged into this one. `items` above already holds all of them;
    # `own_items` is what was this order's to begin with, so each Shopify
    # page can be paired with the items it actually describes.
    merged = claimed.get("merged") or []
    own_items = _without(items, [it for part in merged for it in (part.get("items") or [])])

    total = claimed.get("total")
    return {
        # The bridge logs and captions by order code.
        "order_id": claimed.get("order_code"),
        # GRQ OS's id. Named page_id because that is what the sender's resume
        # protocol calls its opaque key.
        "page_id": claimed.get("order_id"),
        "grq_os_order_id": claimed.get("order_id"),
        "notion_page_id": claimed.get("notion_page_id"),
        "customer_name": claimed.get("customer") or "",
        "phone": claimed.get("phone") or "",
        "full_address": claimed.get("address") or "",
        "total_aed": "" if total is None or not claimed.get("total_known", True) else str(total),
        "internal_note": claimed.get("internal_note") or "",
        "order_source_url": claimed.get("order_source_url") or "",
        "item_qty": ", ".join(parts),
        "image_urls": fallback_images,
        "albums_sent": int(claimed.get("albums_sent") or 0),
        "own_items": own_items,
        "merged_parts": merged,
    }


def _item_key(it: dict) -> tuple:
    return (it.get("product_title"), it.get("variant"), it.get("sku"),
            it.get("quantity"), it.get("image_url"))


def _without(items: list[dict], remove: list[dict]) -> list[dict]:
    """`items` minus `remove`, one for one - two identical lines stay two."""
    left = list(remove)
    out = []
    for it in items:
        k = _item_key(it)
        hit = next((i for i, r in enumerate(left) if _item_key(r) == k), None)
        if hit is None:
            out.append(it)
        else:
            left.pop(hit)
    return out


def item_images(items: list[dict]) -> list[str]:
    """GRQ OS's own picture per unit, for a part with no Shopify page."""
    out: list[str] = []
    for it in items:
        url = (it.get("image_url") or "").strip()
        if url:
            out.extend([url] * int(it.get("quantity") or 1))
    return out


def item_lines(items: list[dict]) -> list[dict]:
    """GRQ OS items in the line-item shape the caption prints."""
    return [{"title": it.get("product_title") or it.get("sku") or "Item",
             "variant": it.get("variant") or "",
             "quantity": int(it.get("quantity") or 1)} for it in items]


def combine_merged(order: dict, fetch, compress=lambda u: u) -> bool:
    """
    One album for an order that other orders were merged into.

    The sender reads pictures and sizes from ONE Shopify order-status page.
    A merged order has one page per original order, so reading only the
    survivor's sent AM5393 to the packers without the cap AM5392 brought in.
    This reads every page and pairs each with its own items, then sets
    `image_urls` and `line_items` on the order so the sender uses them as
    they are instead of fetching the survivor's page again.

    A part whose page gives nothing - no link (a typed order), or Shopify
    not answering - falls back to GRQ OS's own pictures for exactly that
    part's items, so one bad page never drops the other orders' items.

    `fetch(url, holder)` is telegram_client.fetch_order_images_graphql:
    returns image URLs and may put `line_items` on `holder`.

    Returns False (and touches nothing) when nothing was merged in.
    """
    merged = order.get("merged_parts") or []
    if not merged:
        return False

    parts = [(order.get("order_id"), order.get("order_source_url") or "", order.get("own_items") or [])]
    parts += [(p.get("order_code"), p.get("order_source_url") or "", p.get("items") or []) for p in merged]

    images: list[str] = []
    lines: list[dict] = []
    for code, url, items in parts:
        holder: dict = {}
        got = []
        if url:
            try:
                got = fetch(url, holder) or []
            except Exception as e:  # one page failing must not sink the rest
                log.warning("  %s: Shopify page for merged part failed: %s", code, e)
        if got:
            # Each part trimmed to what is still on it in GRQ OS (2026-12-09).
            got, part_lines = trim_to_crm(items, holder.get("line_items") or item_lines(items), got, compress)
            images += got
            lines += part_lines
        else:
            if url:
                log.warning("  %s: no pictures from its Shopify page; using GRQ OS's", code)
            images += item_images(items)
            lines += item_lines(items)

    order["image_urls"] = images
    order["line_items"] = lines
    log.info("  %s: combined %d merged order(s) - %d picture(s), %d line(s)",
             order.get("order_id"), len(merged), len(images), len(lines))
    return True
