"""
An item removed from an order in the CRM is not sent to the packers (2026-12-09).

The case: a 4-item Shopify order, the customer dropped one, the agent removed it
in the CRM - and all 4 went to Telegram, because the album is read off the
Shopify order page, which never changes.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import grq_os_fulfilment as grq  # noqa: E402

URL = "https://amaraswatches.shop/1/orders/abc"


def item(title, variant="", qty=1, img=None, id_=None):
    return {"id": id_ or title, "product_title": title, "variant": variant, "sku": None,
            "quantity": qty, "image_url": img or f"https://grq/{title}.jpg"}


def line(title, variant="", qty=1):
    return {"title": title, "variant": variant, "quantity": qty, "image": f"https://cdn/{title}.jpg"}


def page(lines):
    def fetch(url, holder):
        holder["line_items"] = [dict(l) for l in lines]
        return [l["image"] for l in lines for _ in range(l["quantity"])]
    return fetch


FOUR = [line("Watch A", "Gold"), line("Watch B"), line("Bag C", "Black"), line("Ring D", "8")]


class EditedOrderAlbum(unittest.TestCase):
    def order(self, items):
        return grq.to_bridge_order({"order_id": "u1", "order_code": "AM6000",
                                    "order_source_url": URL, "items": items, "merged": []})

    def test_an_unedited_order_is_sent_exactly_as_the_shopify_page(self):
        items = [item("Watch A", "Gold"), item("Watch B"), item("Bag C", "Black"), item("Ring D", "8")]
        o = self.order(items)
        self.assertTrue(grq.fit_to_crm(o, items, page(FOUR)))
        self.assertEqual(len(o["image_urls"]), 4)
        self.assertEqual([l["title"] for l in o["line_items"]], ["Watch A", "Watch B", "Bag C", "Ring D"])

    def test_a_removed_item_is_not_sent(self):
        items = [item("Watch A", "Gold"), item("Bag C", "Black"), item("Ring D", "8")]
        o = self.order(items)
        grq.fit_to_crm(o, items, page(FOUR))
        self.assertEqual([l["title"] for l in o["line_items"]], ["Watch A", "Bag C", "Ring D"])
        self.assertEqual(o["image_urls"], ["https://cdn/Watch A.jpg", "https://cdn/Bag C.jpg", "https://cdn/Ring D.jpg"])

    def test_a_lowered_quantity_sends_fewer_units(self):
        lines = [line("Watch A", "Gold", qty=2), line("Watch B")]
        items = [item("Watch A", "Gold", qty=1), item("Watch B")]
        o = self.order(items)
        grq.fit_to_crm(o, items, page(lines))
        self.assertEqual(o["line_items"][0]["quantity"], 1)
        self.assertEqual(len(o["image_urls"]), 2)

    def test_an_item_added_in_the_crm_is_sent_with_its_own_photo(self):
        items = [item("Watch A", "Gold"), item("Strap X")]
        o = self.order(items)
        grq.fit_to_crm(o, items, page([line("Watch A", "Gold")]))
        self.assertEqual(o["image_urls"], ["https://cdn/Watch A.jpg", "https://grq/Strap X.jpg"])

    def test_a_typed_order_is_left_to_the_sender(self):
        items = [item("Ring")]
        o = grq.to_bridge_order({"order_id": "u2", "order_code": "AM 9", "items": items, "merged": []})
        self.assertFalse(grq.fit_to_crm(o, items, page(FOUR)))
        self.assertNotIn("line_items", o)

    def test_a_page_that_fails_is_left_to_the_sender(self):
        def boom(url, holder):
            raise RuntimeError("shopify down")
        items = [item("Watch A")]
        o = self.order(items)
        self.assertFalse(grq.fit_to_crm(o, items, boom))


if __name__ == "__main__":
    unittest.main()
