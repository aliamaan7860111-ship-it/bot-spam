"""/print: Expo labels one per page, and earlier labels (made in a previous run, not shipped yet) printed again at
the end of the night's PDF (operator, 2027-01-01)."""
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pypdf import PdfReader, PdfWriter  # noqa: E402

import courier_clients  # noqa: E402
import order_bridge as ob  # noqa: E402
from filex_client import keep_top_copy, merge_pdfs  # noqa: E402
from test_discord_print import PerCourierRun, _board_row  # noqa: E402


def _a4_pdf(pages: int) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=595, height=842)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def _labelled(code, courier, awb, oid=None):
    return {"order_code": code, "order_id": oid or f"u-{code}", "courier": courier,
            "delivery_status": "Label Created", "awb": awb}


class ExpoOneLabelPerPage(unittest.TestCase):
    def test_every_page_keeps_only_its_top_copy(self):
        r = PdfReader(io.BytesIO(keep_top_copy(_a4_pdf(3))))
        self.assertEqual(len(r.pages), 3)
        for p in r.pages:
            self.assertEqual(round(float(p.mediabox.width)), 595)
            self.assertEqual(round(float(p.mediabox.top)), 842)            # the top edge stays
            self.assertLess(float(p.mediabox.height), 842 / 2)             # below the middle (the cut line) is gone
            self.assertGreater(float(p.mediabox.height), 842 * 0.4)        # the whole top copy is kept

    def test_merge_keeps_page_order(self):
        self.assertEqual(len(PdfReader(io.BytesIO(merge_pdfs(_a4_pdf(2), b"", _a4_pdf(1)))).pages), 3)

    def test_expo_client_crops_and_filex_does_not(self):
        courier_clients._clients.clear()
        try:
            self.assertTrue(courier_clients.get_client("expo").top_copy_only)
            self.assertFalse(courier_clients.get_client("filex").top_copy_only)
        finally:
            courier_clients._clients.clear()


class Reprints(PerCourierRun):
    def run_all(self, board, **kw):
        with mock.patch.object(ob, "merge_pdfs", side_effect=lambda *p: b"|".join(p)):
            return super().run_all(board, **kw)

    def test_earlier_labels_go_at_the_end_of_tonights_pdf_and_the_caption_says_so(self):
        board = {"to_place": [_board_row("AM 1", "expo")],
                 "already_labelled": [_labelled("AM 9", "expo", "T9")], "no_courier": []}
        sent, docs, recorded, clients, _ = self.run_all(board, configured=("expo",))
        calls = [c.args[0] for c in clients["expo"].get_label_pdf.call_args_list]
        self.assertEqual(calls, [["E-AM 1"], ["T9"]])                     # new first, then the earlier one
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["document"], b"%PDF E|%PDF E")           # one PDF: new pages, then earlier pages
        self.assertIn("AM 9", docs[0]["caption"])
        self.assertIn("at the end", docs[0]["caption"])
        self.assertTrue(docs[0]["filename"].endswith("_2.pdf"), docs[0]["filename"])
        note = [t for t in sent if "already have" in t]
        self.assertEqual(len(note), 1)
        self.assertIn("printed again", note[0])
        self.assertEqual([c for c, _ in recorded], ["expo"])              # nothing bought or recorded for AM 9

    def test_a_night_with_only_earlier_labels_still_sends_them(self):
        board = {"to_place": [], "already_labelled": [_labelled("AM 9", "expo", "T9")], "no_courier": []}
        sent, docs, recorded, clients, _ = self.run_all(board, configured=("expo",))
        clients["expo"].place_orders.assert_not_called()
        self.assertEqual(recorded, [])
        self.assertEqual(len(docs), 1)
        self.assertIn("labels_again", docs[0]["filename"])
        self.assertIn("AM 9", docs[0]["caption"])
        self.assertFalse(any("No labels generated" in t for t in sent), sent)

    def test_merged_orders_sharing_one_label_are_fetched_once(self):
        board = {"to_place": [],
                 "already_labelled": [_labelled("AM 8", "expo", "T8"), _labelled("AM 9", "expo", "T8")],
                 "no_courier": []}
        _, docs, _, clients, _ = self.run_all(board, configured=("expo",))
        self.assertEqual([c.args[0] for c in clients["expo"].get_label_pdf.call_args_list], [["T8"]])
        self.assertIn("AM 8", docs[0]["caption"])
        self.assertIn("AM 9", docs[0]["caption"])

    def test_a_failed_earlier_fetch_never_costs_tonights_labels(self):
        board = {"to_place": [_board_row("AM 1", "expo")],
                 "already_labelled": [_labelled("AM 9", "expo", "T9")], "no_courier": []}

        def fetch(tns):
            if tns == ["T9"]:
                raise RuntimeError("old label gone")
            return b"%PDF new"

        import test_discord_print as tdp
        real_fake = tdp._fake_client

        def fake(tag, events=None):
            c = real_fake(tag, events)
            c.get_label_pdf.side_effect = fetch
            return c

        with mock.patch.object(tdp, "_fake_client", side_effect=fake):
            sent, docs, _, _, _ = self.run_all(board, configured=("expo",))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["document"], b"%PDF new")               # tonight's labels went out alone
        self.assertNotIn("AM 9", docs[0]["caption"])
        self.assertTrue(any("Could not fetch 1 earlier Expo label" in t for t in sent), sent)

    def test_rows_without_tracking_or_courier_setup_stay_in_the_message_only(self):
        board = {"to_place": [_board_row("AM 1", "expo")],
                 "already_labelled": [_labelled("AM 7", "expo", ""), _labelled("AM 6", "filex", "T6")],
                 "no_courier": []}
        sent, docs, _, clients, _ = self.run_all(board, configured=("expo",))
        self.assertEqual([c.args[0] for c in clients["expo"].get_label_pdf.call_args_list], [["E-AM 1"]])
        clients["filex"].get_label_pdf.assert_not_called()
        self.assertEqual(len(docs), 1)
        self.assertTrue(any("AM 7" in t and "AM 6" in t for t in sent), sent)


if __name__ == "__main__":
    unittest.main()
