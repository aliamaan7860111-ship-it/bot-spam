"""New Elara UAE store (ujpmdz-sz -> EL) + expiring Shopify token auto-refresh (2026-12-14)."""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "execution"))

(ROOT / ".tmp").mkdir(exist_ok=True)  # the webhook server logs there on import

import shopify_token  # noqa: E402
import shopify_webhook_server as sws  # noqa: E402
import whatchimp_client as wc  # noqa: E402
from execution.bridge import config as bridge_cfg  # noqa: E402


def test_elara_new_order_names_become_el():
    assert sws.parse_shopify_order({"name": "#E11003237", "id": 1}, "EL")["order_id"] == "EL1003"
    assert sws.parse_shopify_order({"name": "#E11005237", "id": 2}, "EL")["order_id"] == "EL1005"
    assert sws.parse_shopify_order({"name": "#E11006237", "id": 3}, "EL")["order_id"] == "EL1006"
    assert sws.parse_shopify_order({"name": "#E110000237", "id": 4}, "EL")["order_id"] == "EL10000"
    assert sws.parse_shopify_order({"name": "#1006", "id": 5}, "EL")["order_id"] == "EL1006"


def test_elara_domain_and_query_prefix():
    assert sws.get_store_prefix("/shopify/orders/create?store=EL", {}) == "EL"
    assert sws.get_store_prefix(
        "/shopify/orders/create",
        {"x-shopify-shop-domain": "ujpmdz-sz.myshopify.com"},
    ) == "EL"
    assert sws.STORE_ENV_SUFFIX["EL"] == "ELARA"
    assert "E" not in sws.STORE_ENV_SUFFIX


def test_elara_shares_dalal_whatsapp_number_without_breaking_dalal():
    el = wc.brand_config_for("EL1006")[1]
    dl = wc.brand_config_for("DL1002")[1]
    assert el["phone_number_id"] == dl["phone_number_id"] == "1298231630040402"
    assert el["brand_display"] == "Elara UAE"
    assert el["confirm_button_qr"] == "DL_CONFIRM_ORDER"
    assert wc.POSTBACK_TO_PREFIX["DL_CONFIRM_ORDER"] == "DL"
    assert wc.get_ofd_config("EL1006")["phone_number_id"] == "1298231630040402"
    assert wc.get_ofd_config("EL1006")["brand_display"] == "Elara UAE"
    assert wc.brand_config_for("E 14")[1]["phone_number_id"] == "1298231630040402"
    assert wc.get_ofd_config("E 14")["phone_number_id"] == "1298231630040402"
    assert "EL" in wc.PAY_LINK_CONFIG
    assert bridge_cfg.RECOVERY_BRAND_DISPLAY["elara"] == "Elara"


def test_shopify_token_static_passthrough(monkeypatch):
    monkeypatch.setenv("SHOPIFY_TOKEN_LEGACY", "shpca_static_123")
    monkeypatch.delenv("SHOPIFY_REFRESH_TOKEN_LEGACY", raising=False)
    assert shopify_token.get_token("LEGACY") == "shpca_static_123"


def test_shopify_token_expiring_refresh_and_persist(monkeypatch, tmp_path):
    store_file = tmp_path / "tokens.json"
    monkeypatch.setenv("SHOPIFY_TOKEN_STORE", str(store_file))
    monkeypatch.setenv("SHOPIFY_DOMAIN_TESTSHOP", "test.myshopify.com")
    monkeypatch.setenv("SHOPIFY_TOKEN_TESTSHOP", "shpca_old")
    monkeypatch.setenv("SHOPIFY_REFRESH_TOKEN_TESTSHOP", "shprt_old")
    monkeypatch.setenv("SHOPIFY_TOKEN_EXPIRES_AT_TESTSHOP", str(int(time.time()) + 3600))
    monkeypatch.setenv("SHOPIFY_CLIENT_ID_TESTSHOP", "cid")
    monkeypatch.setenv("SHOPIFY_CLIENT_SECRET_TESTSHOP", "csec")

    calls = []

    def fake_refresh(domain, cid, csec, rtok):
        calls.append((domain, cid, csec, rtok))
        return {
            "access_token": "shpca_new",
            "refresh_token": "shprt_new",
            "expires_in": 3600,
        }

    monkeypatch.setattr(shopify_token, "_refresh_via_shopify", fake_refresh)

    # Still valid -> returns seeded token without calling Shopify
    assert shopify_token.get_token("TESTSHOP") == "shpca_old"
    assert len(calls) == 0

    # Force refresh -> rotates both access & refresh token and persists to JSON
    assert shopify_token.get_token("TESTSHOP", force_refresh=True) == "shpca_new"
    assert len(calls) == 1
    assert calls[0] == ("test.myshopify.com", "cid", "csec", "shprt_old")

    saved = json.loads(store_file.read_text(encoding="utf-8"))
    assert saved["TESTSHOP"]["access_token"] == "shpca_new"
    assert saved["TESTSHOP"]["refresh_token"] == "shprt_new"

    # Subsequent call uses persisted fresh token without refreshing again
    assert shopify_token.get_token("TESTSHOP") == "shpca_new"
    assert len(calls) == 1
