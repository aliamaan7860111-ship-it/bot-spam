"""/print all from Discord: the channel sink, and the signed /print-all endpoint (2026-10-28)."""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import discord_client as dc  # noqa: E402
import order_bridge as ob  # noqa: E402


class Sink(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.p = mock.patch.object(dc.ChannelSink, "_post", lambda _self, data, files=None: self.posts.append((data, files)) or True)
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_short_text_is_one_message_that_cannot_ping(self):
        asyncio.run(dc.ChannelSink().send_message(123, "✅ Placed 3 orders"))
        self.assertEqual(self.posts, [({"content": "✅ Placed 3 orders", "allowed_mentions": {"parse": []}}, None)])

    def test_long_text_goes_as_a_file(self):
        text = "\n".join(f"AM {i} - missing city in address" for i in range(200))
        asyncio.run(dc.ChannelSink().send_message(1, text))
        data, files = self.posts[0]
        self.assertLessEqual(len(data["content"]), 2000)
        self.assertIn("full list attached", data["content"])
        self.assertEqual(files["files[0]"][1].decode(), text)

    def test_a_pdf_with_its_caption(self):
        asyncio.run(dc.ChannelSink().send_document(1, document=b"%PDF", filename="labels.pdf", caption="✅ Placed 2"))
        data, files = self.posts[0]
        self.assertEqual(data["content"], "✅ Placed 2")
        self.assertEqual(files["files[0]"][:2], ("labels.pdf", b"%PDF"))


def request(body: str, secret: str | None):
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest() if secret else ""
    text = f"POST /print-all HTTP/1.1\r\nHost: x\r\nX-GRQ-Signature: {sig}\r\nContent-Length: {len(body)}\r\n\r\n{body}"
    return text.split("\r\n"), text


class PrintEndpoint(unittest.TestCase):
    def run_start(self, body, secret, env_secret="s3cret", locked=False):
        async def go():
            started = []
            with mock.patch.dict(os.environ, {"GRQ_OS_INGEST_SECRET": env_secret}), \
                 mock.patch.object(ob, "discord_print_all", new=mock.AsyncMock(side_effect=lambda by, what="all": started.append(by))):
                if locked:
                    await ob._PRINT_LOCK.acquire()
                try:
                    lines, text = request(body, secret)
                    res = await ob._start_discord_print(lines, text)
                    await asyncio.sleep(0)
                finally:
                    if locked:
                        ob._PRINT_LOCK.release()
            return res, started
        return asyncio.run(go())

    def test_a_signed_request_starts_a_run(self):
        (status, out), started = self.run_start(json.dumps({"by": "Ahmed"}), "s3cret")
        self.assertEqual(status, "202 Accepted")
        self.assertEqual(out, {"ok": True, "started": True})
        self.assertEqual(started, ["Ahmed"])

    def test_a_wrong_or_missing_signature_starts_nothing(self):
        for secret in ("wrong", None):
            (status, _), started = self.run_start(json.dumps({"by": "x"}), secret)
            self.assertEqual(status, "401 Unauthorized")
            self.assertEqual(started, [])

    def test_without_a_secret_on_the_vm_nothing_can_start_it(self):
        (status, _), started = self.run_start("{}", "", env_secret="")
        self.assertEqual(status, "401 Unauthorized")
        self.assertEqual(started, [])

    def test_a_second_run_while_one_is_going_is_refused(self):
        (status, out), started = self.run_start(json.dumps({"by": "x"}), "s3cret", locked=True)
        self.assertEqual(status, "409 Conflict")
        self.assertEqual(out["busy"], True)
        self.assertEqual(started, [])


class TelegramWaitsToo(unittest.TestCase):
    def test_telegram_print_all_refuses_while_a_discord_run_is_going(self):
        sent = []

        async def go():
            bot = mock.Mock()
            bot.send_message = mock.AsyncMock(side_effect=lambda chat, text: sent.append(text))
            update = mock.Mock(effective_chat=mock.Mock(id=ob.FULFILLMENT_GROUP_ID or 1), effective_user=mock.Mock(id=9))
            with mock.patch.object(ob, "run_print_all", new=mock.AsyncMock()) as run:
                await ob._PRINT_LOCK.acquire()
                try:
                    await ob.cmd_print_all(update, mock.Mock(bot=bot))
                finally:
                    ob._PRINT_LOCK.release()
                return run
        run = asyncio.run(go())
        run.assert_not_called()
        self.assertTrue(any("already running" in t for t in sent))


if __name__ == "__main__":
    unittest.main()


class PvtFromDiscord(unittest.TestCase):
    def test_what_pvt_starts_the_pvt_run(self):
        async def go():
            calls = []
            body = json.dumps({"by": "Ahmed", "what": "pvt"})
            with mock.patch.dict(os.environ, {"GRQ_OS_INGEST_SECRET": "s3cret"}), \
                 mock.patch.object(ob, "discord_print_all", new=mock.AsyncMock(side_effect=lambda by, what: calls.append((by, what)))):
                lines, text = request(body, "s3cret")
                res = await ob._start_discord_print(lines, text)
                await asyncio.sleep(0)
            return res, calls
        (status, _), calls = asyncio.run(go())
        self.assertEqual(status, "202 Accepted")
        self.assertEqual(calls, [("Ahmed", "pvt")])

    def test_the_pvt_run_says_when_there_is_nothing_to_label(self):
        sent = []

        async def go():
            sink = mock.Mock()
            sink.send_message = mock.AsyncMock(side_effect=lambda chat, text: sent.append(text))
            with mock.patch.object(ob, "_TJR_AVAILABLE", True), \
                 mock.patch.object(ob, "_run_private_driver_labels", new=mock.AsyncMock(return_value={"pdf": None, "skipped": [], "label_error": None})):
                await ob.run_pvt_all(sink, 0)
        asyncio.run(go())
        self.assertIn("No new private-driver orders to label.", sent)


# ---------------------------------------------------------------------------
# Per-courier label runs (ExpoExpress, 2026-12-29)
# ---------------------------------------------------------------------------

def test_split_by_courier_keeps_order_and_drops_unwanted():
    rows = [{"order_id": "A", "courier": "filex"}, {"order_id": "B", "courier": "expo"},
            {"order_id": "C", "courier": "expo"}, {"order_id": "D"}]
    groups = ob.split_by_courier(rows, what="all")
    assert [r["order_id"] for r in groups["filex"]] == ["A", "D"]
    assert [r["order_id"] for r in groups["expo"]] == ["B", "C"]
    assert ob.split_by_courier(rows, what="expo").keys() == {"expo"}


_PHONES = iter(range(1000, 9999))


def _board_row(code, courier, oid=None):
    return {"order_id": oid or f"u-{code}", "order_code": code, "customer": "Test Customer",
            "phone": f"05012{next(_PHONES):05d}", "address": "Villa 1", "city": "Dubai",
            "total": 100, "total_known": True, "item_qty": "Bag x1", "courier": courier}


def _fake_client(tag):
    c = mock.MagicMock(name=f"{tag}-client")
    c.place_orders.side_effect = lambda payloads: {"data": "success", "trackingnos": [
        {"barcode": p["ShipperRef"], "tracking_no": f"{tag}-{p['ShipperRef']}"} for p in payloads]}
    c.get_label_pdf.return_value = b"%PDF " + tag.encode()
    return c


class PerCourierRun(unittest.TestCase):
    def run_all(self, board, what="all", configured=("filex", "expo")):
        sent, docs, recorded = [], [], []
        clients = {"filex": _fake_client("F"), "expo": _fake_client("E")}

        async def go():
            sink = mock.Mock()
            with mock.patch.object(ob, "LABELS_FROM_GRQ_OS", True), \
                 mock.patch.object(ob, "_TJR_AVAILABLE", False), \
                 mock.patch.object(ob, "_private_driver_waiting", return_value=[]) as pdw, \
                 mock.patch.object(ob.grqw, "labelling_board", return_value=board), \
                 mock.patch.object(ob.grqw, "record_labels",
                                   side_effect=lambda batch, courier="filex": recorded.append((courier, batch)) or True), \
                 mock.patch.object(ob, "_lock_pages"), mock.patch.object(ob, "_unlock_pages"), \
                 mock.patch.object(ob, "get_filex_client", side_effect=AssertionError("legacy client used")), \
                 mock.patch.object(ob.courier_clients, "get_client", side_effect=lambda c: clients[c]), \
                 mock.patch.object(ob.courier_clients, "configured", side_effect=lambda c: c in configured), \
                 mock.patch.object(ob, "_safe_send_message", new=mock.AsyncMock(side_effect=lambda b, c, t: sent.append(t))), \
                 mock.patch.object(ob, "_safe_send_document",
                                   new=mock.AsyncMock(side_effect=lambda b, c, **kw: docs.append(kw))):
                await ob.run_print_all(sink, 0, what=what)
                return pdw
        pdw = asyncio.run(go())
        return sent, docs, recorded, clients, pdw

    def test_each_courier_books_its_own_orders_into_its_own_pdf(self):
        board = {"to_place": [_board_row("AM 1", "filex"), _board_row("AM 2", "expo"), _board_row("AM 3", "filex")],
                 "already_labelled": [], "no_courier": []}
        sent, docs, recorded, clients, _ = self.run_all(board)
        f_refs = [p["ShipperRef"] for p in clients["filex"].place_orders.call_args.args[0]]
        e_refs = [p["ShipperRef"] for p in clients["expo"].place_orders.call_args.args[0]]
        self.assertEqual(sorted(f_refs), ["AM 1", "AM 3"])
        self.assertEqual(e_refs, ["AM 2"])
        self.assertEqual([c for c, _ in recorded], ["filex", "expo"])
        names = [d["filename"] for d in docs]
        self.assertTrue(names[0].startswith("filex_labels_") and names[0].endswith("_2.pdf"), names)
        self.assertTrue(names[1].startswith("expo_labels_") and names[1].endswith("_1.pdf"), names)
        self.assertIn("Filex labels attached", docs[0]["caption"])
        self.assertIn("Expo labels attached", docs[1]["caption"])

    def test_no_courier_orders_are_listed_once_and_not_printed(self):
        board = {"to_place": [_board_row("AM 1", "filex")], "already_labelled": [],
                 "no_courier": ["AM 7", "AM 8"]}
        sent, docs, _, _, _ = self.run_all(board)
        warn = [t for t in sent if t.startswith("⚠️ No courier picked")]
        self.assertEqual(len(warn), 1)
        self.assertIn("AM 7, AM 8", warn[0])
        self.assertEqual(len(docs), 1)

    def test_only_no_courier_orders_says_so_and_nothing_else(self):
        board = {"to_place": [], "already_labelled": [], "no_courier": ["AM 7"]}
        sent, docs, *_ = self.run_all(board)
        self.assertEqual(docs, [])
        self.assertEqual(len(sent), 1, sent)
        self.assertTrue(sent[0].startswith("⚠️ No courier picked"))

    def test_an_unconfigured_courier_is_skipped_without_failing_the_run(self):
        board = {"to_place": [_board_row("AM 1", "expo"), _board_row("AM 2", "filex")],
                 "already_labelled": [], "no_courier": []}
        sent, docs, recorded, clients, _ = self.run_all(board, configured=("filex",))
        clients["expo"].place_orders.assert_not_called()
        self.assertTrue(any("Expo is not set up" in t and "1 order(s)" in t for t in sent), sent)
        self.assertEqual([c for c, _ in recorded], ["filex"])
        self.assertEqual(len(docs), 1)

    def test_print_expo_only_books_expo_and_skips_the_private_driver_step(self):
        board = {"to_place": [_board_row("AM 1", "filex"), _board_row("AM 2", "expo")],
                 "already_labelled": [{"order_code": "AM 9", "order_id": "u9", "courier": "filex",
                                       "delivery_status": "Delivered", "awb": "T9"}],
                 "no_courier": []}
        sent, docs, recorded, clients, pdw = self.run_all(board, what="expo")
        clients["filex"].place_orders.assert_not_called()
        clients["expo"].place_orders.assert_called_once()
        pdw.assert_not_called()
        self.assertFalse(any("AM 9" in t for t in sent), sent)   # a Filex label is not Expo's business
        self.assertEqual([c for c, _ in recorded], ["expo"])

    def test_already_labelled_message_is_posted_once_for_all(self):
        board = {"to_place": [_board_row("AM 1", "filex"), _board_row("AM 2", "expo")],
                 "already_labelled": [{"order_code": "AM 9", "order_id": "u9", "courier": "filex",
                                       "delivery_status": "Delivered", "awb": "T9"}],
                 "no_courier": []}
        sent, *_ = self.run_all(board)
        self.assertEqual(len([t for t in sent if "already have" in t and "AM 9" in t]), 1)

    def test_nothing_for_that_courier(self):
        board = {"to_place": [_board_row("AM 1", "filex")], "already_labelled": [], "no_courier": []}
        sent, docs, *_ = self.run_all(board, what="expo")
        self.assertEqual(docs, [])
        self.assertTrue(any("No Expo orders to label" in t for t in sent), sent)


class PrintWhatFromDiscord(unittest.TestCase):
    def start(self, what):
        async def go():
            calls = []
            body = json.dumps({"by": "Ahmed", "what": what})
            with mock.patch.dict(os.environ, {"GRQ_OS_INGEST_SECRET": "s3cret"}), \
                 mock.patch.object(ob, "discord_print_all", new=mock.AsyncMock(side_effect=lambda by, what: calls.append(what))):
                lines, text = request(body, "s3cret")
                await ob._start_discord_print(lines, text)
                await asyncio.sleep(0)
            return calls
        return asyncio.run(go())

    def test_filex_expo_pvt_pass_through_and_anything_else_is_all(self):
        self.assertEqual(self.start("expo"), ["expo"])
        self.assertEqual(self.start("filex"), ["filex"])
        self.assertEqual(self.start("pvt"), ["pvt"])
        self.assertEqual(self.start("aramex"), ["all"])
        self.assertEqual(self.start(None), ["all"])

    def test_discord_print_expo_runs_print_all_for_expo(self):
        async def go():
            sink = mock.Mock()
            sink.send_message = mock.AsyncMock()
            with mock.patch.object(ob.discord, "ChannelSink", return_value=sink), \
                 mock.patch.object(ob, "run_print_all", new=mock.AsyncMock()) as run:
                await ob.discord_print_all("Ahmed", "expo")
            return run, sink
        run, sink = asyncio.run(go())
        run.assert_awaited_once()
        self.assertEqual(run.await_args.kwargs.get("what"), "expo")
        self.assertIn("/print expo", sink.send_message.await_args_list[0].args[1])


class TelegramPrintCourier(unittest.TestCase):
    def test_print_expo_routes_to_the_expo_run(self):
        async def go():
            bot = mock.Mock()
            bot.send_message = mock.AsyncMock()
            update = mock.Mock(effective_chat=mock.Mock(id=ob.FULFILLMENT_GROUP_ID or 1), effective_user=mock.Mock(id=9))
            with mock.patch.object(ob, "run_print_all", new=mock.AsyncMock()) as run, \
                 mock.patch.object(ob, "cmd_print_one", new=mock.AsyncMock()) as one:
                await ob.cmd_print(update, mock.Mock(bot=bot, args=["Expo"]))
            return run, one
        run, one = asyncio.run(go())
        one.assert_not_called()
        self.assertEqual(run.await_args.kwargs.get("what"), "expo")

    def test_usage_mentions_filex_and_expo(self):
        sent = []

        async def go():
            bot = mock.Mock()
            update = mock.Mock(effective_chat=mock.Mock(id=1))
            with mock.patch.object(ob, "_safe_send_message", new=mock.AsyncMock(side_effect=lambda b, c, t: sent.append(t))):
                await ob.cmd_print(update, mock.Mock(bot=bot, args=[]))
        asyncio.run(go())
        self.assertIn("/print filex", sent[0])
        self.assertIn("/print expo", sent[0])


class PrintOnePerCourier(unittest.TestCase):
    def run_one(self, row, configured=("filex", "expo")):
        sent, docs = [], []
        clients = {"filex": _fake_client("F"), "expo": _fake_client("E")}

        async def go():
            update = mock.Mock(effective_chat=mock.Mock(id=ob.FULFILLMENT_GROUP_ID or 0), effective_user=mock.Mock(id=1))
            with mock.patch.object(ob, "LABELS_FROM_GRQ_OS", True), \
                 mock.patch.object(ob.grqw, "label_one", return_value=row), \
                 mock.patch.object(ob.grqw, "record_labels", return_value=True) as rec, \
                 mock.patch.object(ob, "_lock_pages"), mock.patch.object(ob, "_unlock_pages"), \
                 mock.patch.object(ob, "get_filex_client", side_effect=AssertionError("legacy client used")), \
                 mock.patch.object(ob.courier_clients, "get_client", side_effect=lambda c: clients[c]), \
                 mock.patch.object(ob.courier_clients, "configured", side_effect=lambda c: c in configured), \
                 mock.patch.object(ob, "_safe_send_message", new=mock.AsyncMock(side_effect=lambda b, c, t: sent.append(t))), \
                 mock.patch.object(ob, "_safe_send_document",
                                   new=mock.AsyncMock(side_effect=lambda b, c, **kw: docs.append(kw))):
                await ob.cmd_print_one(update, mock.Mock(bot=mock.Mock()), row.get("order_code", "AM 1"))
                return rec
        rec = asyncio.run(go())
        return sent, docs, clients, rec

    def _row(self, **over):
        r = {"found": True, "order_id": "u1", "order_code": "AM 1", "printable": True, "status": "Processed",
             "action": "place", "courier": "expo", "planned_courier": "expo", "customer": "Test Customer",
             "phone": "0501234567", "address": "Villa 1", "city": "Dubai", "total": 100, "total_known": True,
             "item_qty": "Bag x1"}
        r.update(over)
        return r

    def test_no_courier_is_refused_with_a_clear_message(self):
        sent, docs, clients, _ = self.run_one(self._row(action="no_courier", courier=None, planned_courier=None))
        self.assertTrue(any("no courier picked" in t for t in sent), sent)
        clients["filex"].place_orders.assert_not_called()
        clients["expo"].place_orders.assert_not_called()
        self.assertEqual(docs, [])

    def test_an_expo_order_is_placed_with_expo_and_recorded_as_expo(self):
        sent, docs, clients, rec = self.run_one(self._row())
        clients["expo"].place_orders.assert_called_once()
        clients["filex"].place_orders.assert_not_called()
        self.assertEqual(rec.call_args.kwargs.get("courier"), "expo")
        self.assertEqual(len(docs), 1)

    def test_an_expo_reprint_fetches_from_expo(self):
        sent, docs, clients, _ = self.run_one(self._row(action="refetch", awb="E-1", delivery_status="Label Created"))
        clients["expo"].get_label_pdf.assert_called_once_with(["E-1"])
        clients["filex"].get_label_pdf.assert_not_called()
        self.assertIn("already has a Expo label", docs[0]["caption"])

    def test_an_unconfigured_courier_says_so(self):
        sent, docs, clients, _ = self.run_one(self._row(), configured=("filex",))
        clients["expo"].place_orders.assert_not_called()
        self.assertTrue(any("Expo is not set up" in t for t in sent), sent)


def test_already_labelled_message_keeps_the_filex_text_and_names_other_couriers():
    filex_only = ob._format_already_labeled_message([{"order_id": "AM 1", "filex_status": "Delivered", "tracking_number": "T1"}])
    assert filex_only.startswith("ℹ️ 1 order(s) already have a Filex label — verify and tick \"Filex Submitted\":")
    mixed = ob._format_already_labeled_message([
        {"order_id": "AM 1", "filex_status": "Delivered", "tracking_number": "T1", "courier": "filex"},
        {"order_id": "AM 2", "filex_status": "Label Created", "tracking_number": "E2", "courier": "expo"},
    ])
    assert mixed.startswith("ℹ️ 2 order(s) already have a courier label:")
    assert "AM 2 (Expo)" in mixed and "AM 1 (Filex)" in mixed
    expo_only = ob._format_already_labeled_message([{"order_id": "AM 2", "courier": "expo", "tracking_number": "E2"}])
    assert expo_only.startswith("ℹ️ 1 order(s) already have a Expo label:")


class OneCourierCrashing(unittest.TestCase):
    run_all = PerCourierRun.run_all

    def test_a_crash_in_one_courier_does_not_stop_the_next(self):
        board = {"to_place": [_board_row("AM 1", "filex"), _board_row("AM 2", "expo")],
                 "already_labelled": [], "no_courier": []}
        real = ob._record_tracking

        def boom(*a, courier="filex", **kw):
            if courier == "filex":
                raise RuntimeError("db down")
            return real(*a, courier=courier, **kw)
        with mock.patch.object(ob, "_record_tracking", side_effect=boom), \
             mock.patch.object(ob.error_reporter, "report") as rep:
            sent, docs, recorded, clients, _ = self.run_all(board)
        self.assertTrue(any("Filex labels stopped with an error: db down" in t for t in sent), sent)
        self.assertEqual([d["filename"][:5] for d in docs], ["expo_"])
        rep.assert_called_once()
