"""Dalal UAE (DL) is wired like the other stores (2026-11-30)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "execution"))

(ROOT / ".tmp").mkdir(exist_ok=True)  # the webhook server logs there on import

import whatchimp_client as wc  # noqa: E402
from execution import rpgrq_whatchimp as rw  # noqa: E402
import shopify_webhook_server as sws  # noqa: E402


def test_dalal_order_name_becomes_dl():
    assert sws.parse_shopify_order({"name": "#DAL10029", "id": 1}, "DL")["order_id"] == "DL1002"
    assert sws.parse_shopify_order({"name": "#DAL10199", "id": 2}, "DL")["order_id"] == "DL1019"
    assert sws.parse_shopify_order({"name": "#1001", "id": 3}, "DL")["order_id"] == "DL1001"


def test_dalal_confirmation_and_ofd_route_to_its_own_number():
    assert wc.brand_config_for("DL1001")[1]["phone_number_id"] == "1298231630040402"
    assert wc.POSTBACK_TO_PREFIX["DL_CONFIRM_ORDER"] == "DL"


def test_dalal_leads_resolve_by_number_not_by_the_shared_name():
    pnid = rw.phone_id_for_number("+966570982335")
    assert pnid == "1298231630040402"
    assert rw.resolve_source("", "UAE Shopping", pnid) == "Dalal"
    # Layali's number still resolves to Layali
    assert rw.resolve_source("", "UAE Shopping", rw.phone_id_for_number("+966571136064")) == "Layali"
