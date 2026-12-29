"""The Discord #fulfillment message for an order."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import discord_client as dc  # noqa: E402


def raw(n_items=2, **over):
    base = {
        "order_code": "AM5459", "customer": "Mahmoud @everyone", "phone": "0501234567",
        "address": "Villa 1", "city": "Dubai", "total": 259, "total_known": True, "payment_method": "COD",
        "items": [{"id": f"id-{i}", "product_title": f"Bag *{i}*", "variant": "Blush Pink", "quantity": 1,
                   "unit_cost": None, "image_url": f"https://cdn/{i}.png"} for i in range(n_items)],
    }
    base.update(over)
    return base


class DiscordMessage(unittest.TestCase):
    def test_one_button_per_item_carrying_the_item_id(self):
        msg = dc.build_messages(raw(), ["https://cdn/a.png", "https://cdn/b.png"])
        self.assertEqual(len(msg), 1)
        inner = msg[0]["components"][0]["components"]
        buttons = [b for c in inner if c["type"] == 1 for b in c["components"] if b["custom_id"].startswith("cost:")]
        self.assertEqual([b["custom_id"] for b in buttons], ["cost:id-0", "cost:id-1"])
        self.assertTrue(all(b["label"] == "Enter cost" for b in buttons))
        self.assertEqual(msg[0]["flags"], 1 << 15)

    def test_each_item_has_its_own_photo_beside_it(self):
        inner = dc.build_messages(raw(), [])[0]["components"][0]["components"]
        photos = [c["accessory"]["media"]["url"] for c in inner if c["type"] == 9]
        self.assertEqual(photos, ["https://cdn/0.png", "https://cdn/1.png"])

    def test_an_item_without_its_own_photo_uses_the_order_photos(self):
        r = raw(2)
        for it in r["items"]:
            it["image_url"] = None
        inner = dc.build_messages(r, ["https://shop/a.png"])[0]["components"][0]["components"]
        self.assertEqual([c["accessory"]["media"]["url"] for c in inner if c["type"] == 9], ["https://shop/a.png"])
        self.assertEqual(sum(1 for c in inner if c["type"] == 1 and c["components"][0]["custom_id"].startswith("cost:")), 2)  # both still get a button

    def test_never_more_than_forty_components(self):
        for n in (1, 6, 7, 8, 10, 11, 14, 25):
            for m in dc.build_messages(raw(n), ["https://cdn/x.png"]):
                self.assertLessEqual(dc._count(m["components"]), 40, f"{n} items")

    def test_a_big_order_is_split_and_every_item_gets_a_button(self):
        msgs = dc.build_messages(raw(25), [])
        ids = [b["custom_id"] for m in msgs for c in m["components"][0]["components"] if c["type"] == 1 for b in c["components"] if b["custom_id"].startswith("cost:")]
        self.assertEqual(len(ids), 25)
        self.assertGreater(len(msgs), 1)

    def test_customer_text_cannot_mention_or_format(self):
        text = str(dc.build_messages(raw(), []))
        self.assertNotIn("@everyone", text)        # broken by a zero-width space
        self.assertIn("Bag \\\\*0\\\\*", text)     # asterisks escaped
        self.assertEqual(dc.build_messages(raw(), [])[0]["allowed_mentions"], {"parse": []})

    def test_an_item_already_costed_says_so_but_never_the_amount(self):
        r = raw(1)
        r["items"][0]["unit_cost"] = 120
        inner = dc.build_messages(r, [])[0]["components"][0]["components"]
        sec = [c for c in inner if c["type"] == 9][0]
        self.assertIn("✅ Cost entered", sec["components"][0]["content"])
        self.assertNotIn("120", sec["components"][0]["content"])
        self.assertEqual([c for c in inner if c["type"] == 1][0]["components"][0]["label"], "Edit cost")

    def test_unprocess_button_at_the_foot_of_the_last_post_only(self):
        msgs = dc.build_messages(raw(9), [])
        def unprocess(m):
            return [b for c in m["components"][0]["components"] if c["type"] == 1
                    for b in c["components"] if b["custom_id"].startswith("unprocess:")]
        self.assertEqual(unprocess(msgs[0]), [])
        last = unprocess(msgs[-1])
        self.assertEqual(len(last), 1)
        self.assertEqual(last[0]["custom_id"], "unprocess:AM5459")
        self.assertEqual(last[0]["style"], 4)
        # The courier buttons follow (CourierButtons below).
        self.assertEqual([b["label"] for b in msgs[-1]["components"][0]["components"][-1]["components"]][:2],
                         ["View costs", "Unprocess"])

    def test_disabled_without_token_or_channel(self):
        import os
        old = os.environ.pop("DISCORD_FULFILMENT_CHANNEL_ID", None)
        try:
            self.assertFalse(dc.enabled())
            self.assertEqual(dc.post_order(raw(), []), [])
        finally:
            if old is not None:
                os.environ["DISCORD_FULFILMENT_CHANNEL_ID"] = old


if __name__ == "__main__":
    unittest.main()


class ViewCosts(unittest.TestCase):
    def buttons(self, msg):
        return [b for c in msg["components"][0]["components"] if c["type"] == 1 for b in c["components"]]

    def test_view_costs_sits_beside_unprocess_on_the_last_message_only(self):
        for n in (1, 7, 14, 25):
            msgs = dc.build_messages(raw(n), [])
            last = [b["custom_id"] for b in self.buttons(msgs[-1]) if not b["custom_id"].startswith("cost:")]
            self.assertEqual(last[:1], [f"costs:{raw(n)['order_code']}"], f"{n} items")
            self.assertTrue(last[1].startswith("unprocess:"))
            for m in msgs[:-1]:
                self.assertFalse(any(b["custom_id"].startswith("costs:") for b in self.buttons(m)))

    def test_no_amount_anywhere_but_the_selling_price(self):
        r = raw(3)
        for it in r["items"]:
            it["unit_cost"] = 987
        self.assertNotIn("987", str(dc.build_messages(r, [])))

    def test_every_item_still_gets_its_button_when_the_last_message_is_split(self):
        msgs = dc.build_messages(raw(7), [])
        ids = [b["custom_id"] for m in msgs for b in self.buttons(m) if b["custom_id"].startswith("cost:")]
        self.assertEqual(len(ids), 7)
        self.assertEqual(len(msgs), 2)


class CourierButtons(unittest.TestCase):
    """Filex / Expo / Private on the fulfilment post: the courier is picked where the order is packed (2026-12-29)."""

    def buttons(self, msg):
        return [b for c in msg["components"][0]["components"] if c["type"] == 1 for b in c["components"]]

    def build(self, n, expo="1", buttons="1"):
        from unittest import mock
        import os
        env = {k: v for k, v in os.environ.items() if k not in ("EXPO_ENABLED", "COURIER_BUTTONS")}
        if expo is not None:
            env["EXPO_ENABLED"] = expo
        if buttons is not None:
            env["COURIER_BUTTONS"] = buttons
        with mock.patch.dict(os.environ, env, clear=True):
            return dc.build_messages(raw(n), ["https://cdn/x.png"])

    def test_no_courier_buttons_unless_switched_on(self):
        # Expo-only from 2026-12-29: every order goes with Expo, so the post has no picker.
        for off in (None, "", "0", "false"):
            row = self.build(2, buttons=off)[-1]["components"][0]["components"][-1]["components"]
            self.assertEqual([b["label"] for b in row], ["View costs", "Unprocess"], repr(off))

    def test_the_last_row_is_costs_unprocess_and_the_three_couriers(self):
        msgs = self.build(2)
        row = msgs[-1]["components"][0]["components"][-1]["components"]
        self.assertEqual([b["label"] for b in row], ["View costs", "Unprocess", "Filex", "Expo", "Private"])
        self.assertEqual([b["custom_id"] for b in row[2:]],
                         ["courier:AM5459:filex", "courier:AM5459:expo", "courier:AM5459:tjr"])
        self.assertTrue(all(b["style"] == 2 and b["type"] == 2 for b in row[2:]))

    def test_expo_is_hidden_until_expo_is_switched_on(self):
        for off in (None, "", "0", "false", "no"):
            row = self.build(2, expo=off)[-1]["components"][0]["components"][-1]["components"]
            self.assertEqual([b["label"] for b in row], ["View costs", "Unprocess", "Filex", "Private"], repr(off))
        for on in ("1", "true", "YES", "on"):
            row = self.build(2, expo=on)[-1]["components"][0]["components"][-1]["components"]
            self.assertIn("Expo", [b["label"] for b in row], on)

    def test_courier_buttons_are_on_the_last_message_only(self):
        for n in (6, 7, 9, 13, 14, 25):
            msgs = self.build(n)
            for m in msgs[:-1]:
                self.assertFalse(any(b["custom_id"].startswith("courier:") for b in self.buttons(m)), f"{n} items")
            self.assertEqual(len([b for b in self.buttons(msgs[-1]) if b["custom_id"].startswith("courier:")]), 3)

    def test_six_and_thirteen_item_orders_stay_within_the_cap(self):
        for n in (6, 13):
            msgs = self.build(n)
            for m in msgs:
                self.assertLessEqual(dc._count(m["components"]), dc.MAX_COMPONENTS, f"{n} items")
            # Every item still has its own Enter cost button.
            ids = [b["custom_id"] for m in msgs for b in self.buttons(m) if b["custom_id"].startswith("cost:")]
            self.assertEqual(len(ids), n)

    def test_every_size_up_to_thirty_fits(self):
        for n in range(0, 31):
            for m in self.build(n):
                self.assertLessEqual(dc._count(m["components"]), dc.MAX_COMPONENTS, f"{n} items")

    def test_a_long_order_code_is_cut_to_discords_100_chars(self):
        from unittest import mock
        import os
        r = raw(1, order_code="X" * 120)
        with mock.patch.dict(os.environ, {"EXPO_ENABLED": "1", "COURIER_BUTTONS": "1"}):
            row = dc.build_messages(r, [])[-1]["components"][0]["components"][-1]["components"]
        self.assertTrue(all(len(b["custom_id"]) <= 100 for b in row))
