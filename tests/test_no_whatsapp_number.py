"""A store with no WhatsApp number is blocked once with a reason, not retried with an error each poll."""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import whatchimp_client as wc  # noqa: E402
import whatsapp_confirmation_bot as bot  # noqa: E402


def test_brand_config_for_keeps_two_letters_for_an_unknown_store():
    # A store with no WhatsApp number (Al Dana was one until 2026-11-30).
    assert wc.brand_config_for("ZQ1005")[0] == "ZQ"
    assert wc.brand_config_for("ZQ1005")[1] is None


def test_brand_config_for_finds_one_and_two_letter_brands():
    assert wc.brand_config_for("R1234")[0] == "R"
    assert wc.brand_config_for("AM5700")[0] == "AM"
    assert wc.brand_config_for("LN1003")[1] is wc.BRAND_CONFIG["LU"]


def test_an_order_from_a_store_with_no_number_is_blocked_once_and_nothing_is_sent(monkeypatch, caplog):
    blocked, sent = [], []
    monkeypatch.setattr(bot.grq, "block_confirmation", lambda oid, reason: blocked.append((oid, reason)) or True)
    monkeypatch.setattr(bot.wc, "send_template_message", lambda **k: sent.append(k) or True)
    monkeypatch.setattr(bot.asyncio, "sleep", lambda s, _real=asyncio.sleep: _real(0))
    order = {"order_id": "ZQ1005", "phone": "+971500000000", "grq_os_order_id": "g-1",
             "brand_name": "Test Store", "payment": "Cash on Delivery"}
    with caplog.at_level(logging.WARNING):
        n = asyncio.run(bot._send_all([order]))
    assert n == 0 and sent == []
    assert blocked == [("g-1", "Test Store has no WhatsApp number set up yet - confirm this order by hand")]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_pay_by_link_on_a_button_store_sends_nothing_and_is_blocked(monkeypatch):
    blocked, sent, links = [], [], []
    monkeypatch.setattr(bot, "PAY_LINK_VIA_BUTTON", {"JW"})
    monkeypatch.setattr(bot.grq, "block_confirmation", lambda oid, reason: blocked.append((oid, reason)) or True)
    monkeypatch.setattr(bot.wc, "send_template_message", lambda **k: sent.append(k) or True)
    monkeypatch.setattr(bot, "_send_pay_link", lambda o: links.append(o) or True)
    monkeypatch.setattr(bot.asyncio, "sleep", lambda s, _real=asyncio.sleep: _real(0))
    order = {"order_id": "JW1050", "phone": "+971500000000", "grq_os_order_id": "g-2",
             "brand_name": "Jewara", "payment": "Pay By Link"}
    assert asyncio.run(bot._send_all([order])) == 0
    assert sent == [] and links == []
    assert blocked == [("g-2", bot.PAY_LINK_BUTTON_REASON)]


def test_cod_on_a_button_store_is_still_confirmed(monkeypatch):
    blocked, sent = [], []
    monkeypatch.setattr(bot, "PAY_LINK_VIA_BUTTON", {"JW"})
    monkeypatch.setattr(bot.grq, "block_confirmation", lambda oid, reason: blocked.append(oid) or True)
    monkeypatch.setattr(bot.wc, "send_template_message", lambda **k: sent.append(k) or True)
    monkeypatch.setattr(bot, "_mark_sent", lambda o: None)
    monkeypatch.setattr(bot.asyncio, "sleep", lambda s, _real=asyncio.sleep: _real(0))
    order = {"order_id": "JW1051", "phone": "+971500000000", "grq_os_order_id": "g-3",
             "brand_name": "Jewara", "payment": "Cash on Delivery (COD)"}
    assert asyncio.run(bot._send_all([order])) == 1
    assert len(sent) == 1 and blocked == []
