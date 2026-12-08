"""Confirm taps recover order_id from the new platform's contact (2026-12-08).

The drop-in /whatsapp/subscriber/get leaves custom_fields out, so every tap
since the switch logged "subscriber has no order_id" and was dropped.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution"))

import whatchimp_client as wc  # noqa: E402


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def test_order_id_comes_from_the_v1_contact(monkeypatch):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return _Resp(200, {"fields": {"order_id": "AM5925", "brand_name": "Amara's Room"}})

    def no_post(*a, **k):
        raise AssertionError("old subscriber/get should not be needed")

    monkeypatch.setattr(wc, "WHATCHIMP_API_TOKEN", "wc_live_test")
    monkeypatch.setattr(wc.requests, "get", fake_get)
    monkeypatch.setattr(wc.requests, "post", no_post)

    fields = wc.get_subscriber_custom_fields("971585755453", phone_number_id="1253320094539905")

    assert fields["order_id"] == "AM5925"
    assert calls == [f"{wc.V1_BASE}/contacts/+971585755453"]


def test_unknown_contact_falls_back_to_the_old_lookup(monkeypatch):
    monkeypatch.setattr(wc, "WHATCHIMP_API_TOKEN", "wc_live_test")
    monkeypatch.setattr(wc.requests, "get", lambda *a, **k: _Resp(404, {"error": "not_found"}))
    monkeypatch.setattr(
        wc.requests, "post",
        lambda *a, **k: _Resp(200, {"status": "1", "message": [{"custom_fields": "order_id:PT1793"}]}),
    )
    assert wc.get_subscriber_custom_fields("971500000000", phone_number_id="x") == {"order_id": "PT1793"}


def test_another_brands_order_is_not_accepted():
    assert wc.order_id_prefix("VL 525") == "VL"
    assert wc.order_id_prefix("AM EX 12") == "AM"
    assert wc.order_id_matches_brands("AM5925", ["AM"])
    assert not wc.order_id_matches_brands("JW1047", ["AM"])
    assert not wc.order_id_matches_brands("", ["AM"])
