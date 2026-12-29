"""
Nightly Filex reconciliation.

Two jobs in one run:
  1. Stuck-order alert: orders sitting at 'Label Created' for >24h get
     reported to the fulfillment Telegram group.
  2. Status reconciliation: for every active (non-RTO, dispatched within
     14 days) order, query Filex's ShipmentLastStatus and update Notion
     if the status has changed. Catches webhooks missed during downtime.

Run via systemd timer (filex-reconcile.timer) at 23:00 daily.

One courier per run: `--courier filex` (default) or `--courier expo`.
ExpoExpress is the same courier platform as Filex, so the same client and
status words serve both; Expo's work list always comes from GRQ OS (Notion
never held an Expo order) and Expo never writes to Notion. expo-poll.timer
runs `--status-only --courier expo` every 5 minutes.
"""

import os
import sys
import argparse
import logging
from pathlib import Path
from datetime import datetime, timezone
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv
import requests

load_dotenv()

import notion_client as nc
import cutover
import filex_status_mapper
import grq_os_ingest
import grq_os_work as grqw
import courier_clients  # the API client and its FILEX_* / EXPO_* credentials

# Where the list of parcels to ask Filex about comes from. Once Notion stops
# being written, its list of active shipments stops growing - and a poller
# whose work list has quietly stopped growing looks exactly like a poller
# with nothing left to do.
FILEX_FROM_GRQ_OS = os.getenv("FILEX_FROM_GRQ_OS", "").strip().lower() in ("1", "true", "yes", "on")

TELEGRAM_BOT_TOKEN  = os.getenv("TELEGRAM_BOT_TOKEN")
FULFILLMENT_GROUP_ID = os.getenv("TELEGRAM_FULFILLMENT_GROUP_ID")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("filex_reconcile")


def _as_notion_shape(row: dict) -> dict:
    """
    A GRQ OS parcel in the shape this module has always spoken.

    The two disagree on more than names. GRQ OS calls the courier's word
    `delivery_status` and uses `order_id` for its own uuid; Notion calls them
    `filex_status` and `order_id`-the-code. Reading the wrong key does not
    fail, it compares against None - so every parcel looks like it just
    changed status, on every pass, forever.

    `page_id` is deliberately absent. There is no Notion page behind these,
    and every Notion write downstream checks for one.
    """
    return {
        "order_id":        row.get("order_code"),
        "grq_os_order_id": row.get("order_id"),
        "tracking_number": row.get("tracking_number"),
        "filex_status":    row.get("delivery_status"),
        "order_status":    row.get("order_status"),
        "customer_name":   row.get("customer"),
        "phone":           row.get("phone"),
        "page_id":         None,
    }


def _tell_grq_os(order: dict, raw_status: str, mapped: str, tracking_no: str, event_iso: str | None,
                 courier: str = "filex") -> None:
    """
    Send the same courier status to GRQ OS.

    GRQ OS does its own promotion: `ingest_courier` maps the courier's word
    through `status_options` and drags the ORDER STATUS along for the three
    that mean something to the team - Shipped, Delivered, Return to Origin -
    while refusing to walk back a decision a person made by hand. So only the
    raw status goes over; the mapping is not duplicated here, where the two
    copies would drift.

    Fire and forget, like every other GRQ OS write on this box: a problem
    there must never stop the Filex reconciliation, which is the job that
    keeps Notion honest.
    """
    try:
        grq_os_ingest.courier({
            "order_code": order.get("order_id"),
            "courier": courier,
            "status": raw_status or mapped,
            "awb": tracking_no,
            "at": event_iso,
        })
    except Exception as e:
        log.warning("GRQ OS courier update skipped for %s: %s", order.get("order_id"), e)


def send_telegram(text: str) -> None:
    """Plain HTTP POST to Telegram Bot API. Avoids importing the full bot."""
    if not (TELEGRAM_BOT_TOKEN and FULFILLMENT_GROUP_ID):
        log.warning("Telegram not configured; skipping alert.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(url, json={
        "chat_id": FULFILLMENT_GROUP_ID,
        "text": text,
        "parse_mode": "Markdown",
    }, timeout=20)


def _from_grq_os(courier: str) -> bool:
    """GRQ OS is the work list for Filex once switched over, and always for Expo."""
    return FILEX_FROM_GRQ_OS or courier != "filex"


def alert_stuck_orders(courier: str = "filex"):
    """Find orders stuck at 'Label Created' for 24h+ and alert."""
    name = courier_clients.label(courier)
    stuck = ([_as_notion_shape(r) for r in grqw.parcels_stuck(hours=24, courier=courier)]
             if _from_grq_os(courier) else nc.query_filex_stuck(hours=24))
    if not stuck:
        log.info("No stuck %s orders.", name)
        return
    lines = [f"⚠️ *{len(stuck)} {name} order(s) stuck at 'Label Created' for 24h+:*"]
    for order in stuck:
        lines.append(
            f"- `{order['order_id']}` (`{order.get('tracking_number') or '?'}`) "
            f"— {order.get('customer_name') or '?'}"
        )
    lines.append(f"\nInvestigate with {name} / fulfillment.")
    send_telegram("\n".join(lines))
    log.info("Sent stuck-order alert for %d orders.", len(stuck))


def reconcile_active_orders(cutoff_iso: str | None = None, courier: str = "filex"):
    """Poll the courier for status drift and tell GRQ OS (and Notion, Filex only) when found."""
    if not courier_clients.configured(courier):
        # No credentials on this box: nothing to ask, and a client without them
        # would only log a login failure every 5 minutes. Expo before switch-on
        # is expected (a warning); Filex missing its login is an outage, so it
        # is an error and error_reporter alerts.
        level = log.error if courier == "filex" else log.warning
        level("%s is not configured (username/password/account); skipping the poll.",
              courier_clients.label(courier))
        return
    if _from_grq_os(courier):
        # GRQ OS bounds this itself: active parcels only, behind the
        # automation line, so the eleven thousand imported tracking numbers
        # are never handed to a courier API.
        active = [_as_notion_shape(r) for r in grqw.parcels_in_flight(within_days=14, courier=courier)]
    elif cutoff_iso:
        active = nc.query_filex_active_since(cutoff_iso)
    else:
        active = nc.query_filex_active(within_days=14)
    if not active:
        log.info("No active orders to reconcile.")
        return

    client = courier_clients.get_client(courier)

    # tracking_no -> EVERY order on it. Same-customer orders merged onto one
    # Filex label share a tracking number; a dict of one order per number kept
    # only the last of them, so the others never moved (VL 238 shipped while
    # VL 239 on the same label sat at Label Created, 2026-10-29).
    by_tn: dict[str, list[dict]] = {}
    for o in active:
        if o.get("tracking_number"):
            by_tn.setdefault(o["tracking_number"], []).append(o)
    if not by_tn:
        log.info("No tracking numbers in active orders.")
        return

    # Batch in groups of 50
    tracking_numbers = list(by_tn.keys())
    for i in range(0, len(tracking_numbers), 50):
        chunk = tracking_numbers[i : i + 50]
        try:
            results = client.get_status(chunk)
        except Exception as e:
            log.error("get_status batch failed: %s", e)
            continue
        for r in results:
            tn = r["tracking_No"]
            for order in by_tn.get(tn, []):
                _reconcile_one(order, r, tn, courier)


def _reconcile_one(order: dict, r: dict, tn: str, courier: str = "filex") -> None:
    """
    Bring one order in line with one courier status reading (every order on a
    shared label gets its own call). The Notion writes are Filex history only.
    """
    notion = courier == "filex" and cutover.write_notion() and bool(order.get("page_id"))
    mapped = filex_status_mapper.map_status(
        r.get("trackingStatus", ""), order.get("filex_status"),
    )
    if mapped != order.get("filex_status"):
        log.info(
            "Reconcile drift: %s %s -> %s",
            order["order_id"], order.get("filex_status"), mapped,
        )
        if notion:
            nc.set_filex_status(order["page_id"], mapped)
        _tell_grq_os(order, r.get("trackingStatus", ""), mapped, tn, r.get("eventTime"), courier=courier)
        # Also promote to the main ORDER STATUS for Shipped/Delivered/RTO.
        # Pass current ORDER STATUS so we don't stomp downstream manual moves
        # (e.g. ops marked the order as ↩️ RETURNED after verifying the return).
        promoted = filex_status_mapper.order_status_from_filex(
            mapped, order.get("order_status"),
        )
        if promoted:
            # GRQ OS promotes the order status itself, inside
            # `ingest_courier`, and refuses to walk back a decision a
            # person made by hand. This branch is Notion only.
            if notion:
                nc.update_order_status(order["page_id"], promoted)
            log.info(
                "  ↳ ORDER STATUS promoted to %r for %s",
                promoted, order["order_id"],
            )
            # The out-for-delivery WhatsApp used to be fired here, the
            # instant we promoted to SHIPPED, and the comment said the
            # double-send was prevented by "the success-set checkbox".
            # That checkbox was Notion's. Notion is retired, so this
            # path sent the customer a message and recorded it nowhere:
            # the order dict has no GRQ OS id and no page worth
            # writing to, so `_mark_sent` did nothing and the poller
            # was free to send it again.
            #
            # `grq-ofd` polls GRQ OS every 30 seconds and now takes a
            # real claim before sending. One sender, one latch; the
            # only cost is up to half a minute.
        event_iso = r.get("eventTime")
        if event_iso:
            # Filex eventTime is naive PKT; tag as +05:00 so stored UTC matches reality.
            if "T" in event_iso and "+" not in event_iso and "Z" not in event_iso:
                event_iso = event_iso + "+05:00"
            if notion:
                nc.set_last_update(order["page_id"], event_iso)


def main():
    parser = argparse.ArgumentParser(description="Courier (Filex / Expo) reconciliation runner.")
    parser.add_argument("--status-only", action="store_true",
                        help="Skip stuck-order alerts; only reconcile statuses (used by polling timer).")
    parser.add_argument("--cutoff-iso", default=None,
                        help="ISO timestamp; only poll orders dispatched at or after this. "
                             "Default: 14 days back.")
    parser.add_argument("--courier", default="filex", choices=["filex", "expo"],
                        help="Which courier to poll (default filex).")
    args = parser.parse_args()

    # Named per courier so an Expo alert never reads as a Filex one.
    import error_reporter
    error_reporter.install(f"{args.courier}-poll", host="gcp-vm")

    name = courier_clients.label(args.courier)
    log.info("=== %s reconcile starting (status_only=%s, cutoff=%s) ===",
             name, args.status_only, args.cutoff_iso)

    if not args.status_only:
        try:
            alert_stuck_orders(courier=args.courier)
        except Exception:
            log.exception("alert_stuck_orders crashed")

    try:
        reconcile_active_orders(cutoff_iso=args.cutoff_iso, courier=args.courier)
    except Exception:
        log.exception("reconcile_active_orders crashed")

    log.info("=== %s reconcile run done ===", name)


if __name__ == "__main__":
    main()
