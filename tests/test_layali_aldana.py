"""Layali and Al Dana confirm and notify from their shared number (2026-11-30)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "execution"))

import whatchimp_client as wc  # noqa: E402


def test_both_stores_send_from_the_shared_number_with_their_own_name():
    ly, ad = wc.brand_config_for("LY 19")[1], wc.brand_config_for("AD1007")[1]
    assert ly["phone_number_id"] == ad["phone_number_id"] == "1219755847895209"
    assert (ly["brand_display"], ad["brand_display"]) == ("Layali", "Al Dana")
    assert ly["confirm_button_qr"] == ad["confirm_button_qr"]


def test_a_confirm_tap_maps_back_to_the_shared_number():
    prefix = wc.POSTBACK_TO_PREFIX["LY_CONFIRM_ORDER"]
    assert wc.BRAND_CONFIG[prefix]["phone_number_id"] == "1219755847895209"


def test_out_for_delivery_is_configured_for_both():
    assert wc.get_ofd_config("LY 19")["brand_display"] == "Layali"
    assert wc.get_ofd_config("AD1007")["brand_display"] == "Al Dana"
