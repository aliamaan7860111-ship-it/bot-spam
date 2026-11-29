"""New WhatChimp platform events (/wc/events): signed, converted to the old shape, routed."""
import asyncio
import base64
import hashlib
import hmac
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "execution"))

from execution import rpgrq_webhook_server as srv  # noqa: E402

SECRET = "whsec_" + base64.b64encode(b"a-test-signing-key").decode()


def _headers(body: bytes, ts: int | None = None, secret: str = SECRET) -> dict:
    ts = ts if ts is not None else int(time.time())
    key = base64.b64decode(secret.split("_", 1)[1])
    sig = base64.b64encode(hmac.new(key, f"evt_1.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"webhook-id": "evt_1", "webhook-timestamp": str(ts), "webhook-signature": f"v1,{sig}"}


def _event(kind="message.incoming", msg_type="text", reply_id=None, actor=None, channel_phone="+966570280888"):
    return {
        "id": "evt_1", "type": kind, "test": False, "created_at": "2026-11-30T09:00:00.000Z",
        "channel": {"id": "ch_1", "type": "whatsapp", "name": "Amara's Room", "phone": channel_phone},
        "contact": {"id": "ct_1", "name": "Ana", "phone": "+971501234567", "labels": ["VIP", "Hot"]},
        "actor": actor or {"type": "customer", "id": "ct_1", "name": "Ana"},
        "data": {"message": {"id": "msg_1", "provider_message_id": "wamid.1", "type": msg_type,
                             "text": "Confirm", "reply": {"id": reply_id, "title": "Confirm"} if reply_id else None,
                             "created_at": "2026-11-30T09:00:00.000Z"}},
    }


# --- signature -----------------------------------------------------------------

def test_a_correct_signature_is_accepted():
    body = b'{"id":"evt_1"}'
    assert srv.wc_signature_ok(SECRET, _headers(body), body)


def test_a_changed_body_is_refused():
    body = b'{"id":"evt_1"}'
    assert not srv.wc_signature_ok(SECRET, _headers(body), b'{"id":"evt_2"}')


def test_another_secret_is_refused():
    body = b"{}"
    other = "whsec_" + base64.b64encode(b"someone-else").decode()
    assert not srv.wc_signature_ok(SECRET, _headers(body, secret=other), body)


def test_an_old_timestamp_is_refused():
    body = b"{}"
    assert not srv.wc_signature_ok(SECRET, _headers(body, ts=int(time.time()) - 3600), body)


def test_no_secret_configured_refuses_everything():
    body = b"{}"
    assert not srv.wc_signature_ok("", _headers(body), body)


# --- conversion ------------------------------------------------------------------

def test_an_event_becomes_the_old_payload():
    p = srv.wc_to_old_payload(_event())
    assert p["chat_id"] == "971501234567"
    assert p["phone_number_id"] == "1253320094539905"   # Amara's number
    assert p["whatsapp_bot_name"] == "Amara's Room"
    assert p["wa_message_id"] == "wamid.1"
    assert p["label_names"] == "VIP,Hot"


def test_a_campaign_number_maps_to_its_own_id():
    p = srv.wc_to_old_payload(_event(channel_phone="+966 57 113 6064"))
    assert p["phone_number_id"] == "1219755847895209"   # Layali


# --- routing ---------------------------------------------------------------------

def _run(event, monkeypatch, confirm_ids=("AM_CONFIRM",)):
    calls = {"in": [], "out": [], "confirm": []}

    async def inc(client, rr, payload): calls["in"].append(payload)
    async def out(client, payload): calls["out"].append(payload)
    async def fwd(client, payload): calls["confirm"].append(payload)
    async def tee(client, d, payload): pass

    monkeypatch.setattr(srv, "handle_incoming", inc)
    monkeypatch.setattr(srv, "handle_outgoing", out)
    monkeypatch.setattr(srv, "forward_confirm_tap", fwd)
    monkeypatch.setattr(srv, "tee_to_rescue", tee)
    monkeypatch.setattr(srv, "_confirm_postbacks", lambda: set(confirm_ids))
    monkeypatch.setattr(srv, "wc_event_seen", srv.BoundedSet())

    async def go():
        await srv.handle_wc_event(None, None, event)
        await asyncio.sleep(0)
    asyncio.run(go())
    return calls


def test_a_confirm_tap_goes_to_order_bridge_and_to_leads(monkeypatch):
    c = _run(_event(msg_type="reply", reply_id="AM_CONFIRM"), monkeypatch)
    assert [p["postbackid"] for p in c["confirm"]] == ["AM_CONFIRM"]
    assert len(c["in"]) == 1


def test_an_ordinary_message_is_a_lead_only(monkeypatch):
    c = _run(_event(), monkeypatch)
    assert c["confirm"] == [] and len(c["in"]) == 1


def test_another_button_is_not_a_confirm(monkeypatch):
    c = _run(_event(msg_type="reply", reply_id="YES_START_CHAT_WITH_HUMAN"), monkeypatch)
    assert c["confirm"] == []


def test_outgoing_goes_to_the_outgoing_handler(monkeypatch):
    c = _run(_event(kind="message.outgoing", actor={"type": "person", "name": "Sara"}), monkeypatch)
    assert len(c["out"]) == 1 and c["out"][0]["_wc_actor"]["name"] == "Sara"


def test_test_events_and_repeats_and_other_types_are_skipped(monkeypatch):
    ev = _event()
    ev["test"] = True
    assert _run(ev, monkeypatch)["in"] == []
    other = _event(kind="contact.updated")
    assert _run(other, monkeypatch)["in"] == []


def test_the_same_event_twice_is_handled_once(monkeypatch):
    monkeypatch.setattr(srv, "wc_event_seen", srv.BoundedSet())
    seen = []

    async def inc(client, rr, payload): seen.append(1)
    async def tee(client, d, payload): pass
    monkeypatch.setattr(srv, "handle_incoming", inc)
    monkeypatch.setattr(srv, "tee_to_rescue", tee)
    monkeypatch.setattr(srv, "_confirm_postbacks", lambda: set())

    async def go():
        await srv.handle_wc_event(None, None, _event())
        await srv.handle_wc_event(None, None, _event())
    asyncio.run(go())
    assert seen == [1]


# --- agent by name -----------------------------------------------------------------

def test_roster_match_by_full_or_first_name():
    roster = [{"name": "Sara"}, {"name": "Ushda"}, {"name": "Maira Khan"}]
    assert srv.match_roster_by_name(roster, "sara")["name"] == "Sara"
    assert srv.match_roster_by_name(roster, "Maira")["name"] == "Maira Khan"
    assert srv.match_roster_by_name(roster, "Nobody") is None


def test_a_teammate_reply_is_stamped_without_a_conversation_lookup(monkeypatch):
    stamped, lookups = [], []
    ticket = {"id": "t1"}

    async def find_ticket(client, phone, brand): return ticket
    async def nothing(*a, **k): return None
    async def roster(client): return [{"name": "Sara", "team_member_id": None, "shift_start": 11, "shift_end": 20}]
    async def stamp(client, tid, at, first, speed): stamped.append((tid, at, first)); return True
    async def update_list(client, tid, names): return True
    async def lookup(*a, **k): lookups.append(1); return (None, None)

    n = srv.notion
    monkeypatch.setattr(n, "find_ticket", find_ticket)
    monkeypatch.setattr(n, "get_active_roster", roster)
    monkeypatch.setattr(n, "stamp_agent_reply", stamp)
    monkeypatch.setattr(n, "update_agent_assigned_list", update_list)
    monkeypatch.setattr(n, "ticket_agent_assigned_list", lambda t: [])
    monkeypatch.setattr(n, "ticket_agent_assigned", lambda t: "")
    monkeypatch.setattr(n, "ticket_actioned_at", lambda t: "2026-11-30T08:00:00Z")
    monkeypatch.setattr(srv, "sync_labels_side_effect", nothing)
    monkeypatch.setattr(srv.grq_leads, "outbound", nothing)
    monkeypatch.setattr(srv.wc, "get_latest_message_any", lookup)
    monkeypatch.setattr(srv, "message_id_seen", srv.BoundedSet())

    p = srv.wc_to_old_payload(_event(kind="message.outgoing", actor={"type": "person", "name": "Sara"}))
    asyncio.run(srv.handle_outgoing(None, p))
    assert stamped == [("t1", "2026-11-30T09:00:00.000Z", False)] and lookups == []


def test_a_bot_message_is_not_an_agent_reply(monkeypatch):
    stamped = []

    async def find_ticket(client, phone, brand): return {"id": "t1"}
    async def nothing(*a, **k): return None
    async def stamp(*a, **k): stamped.append(1); return True

    monkeypatch.setattr(srv.notion, "find_ticket", find_ticket)
    monkeypatch.setattr(srv.notion, "stamp_agent_reply", stamp)
    monkeypatch.setattr(srv.notion, "ticket_agent_assigned", lambda t: "")
    monkeypatch.setattr(srv, "sync_labels_side_effect", nothing)
    monkeypatch.setattr(srv.grq_leads, "outbound", nothing)
    monkeypatch.setattr(srv, "message_id_seen", srv.BoundedSet())

    p = srv.wc_to_old_payload(_event(kind="message.outgoing", actor={"type": "bot", "name": "Confirm bot"}))
    asyncio.run(srv.handle_outgoing(None, p))
    assert stamped == []


def test_old_outgoing_is_stale_only_on_the_new_platform(monkeypatch):
    monkeypatch.setattr(srv, "WC_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setattr(srv.wc, "API_BASE", "https://api.whatchimp.com/api/v1/whatsapp")
    assert srv.old_outgoing_is_stale()
    monkeypatch.setattr(srv.wc, "API_BASE", "https://app.whatchimp.com/api/v1/whatsapp")
    assert not srv.old_outgoing_is_stale()
    monkeypatch.setattr(srv, "WC_WEBHOOK_SECRET", "")
    monkeypatch.setattr(srv.wc, "API_BASE", "https://api.whatchimp.com/api/v1/whatsapp")
    assert not srv.old_outgoing_is_stale()
