"""The reconciler polls one courier per run: --courier filex|expo (ExpoExpress, 2026-12-29)."""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import filex_reconcile as fr  # noqa: E402


def test_tell_grq_os_uses_courier(monkeypatch):
    sent = {}
    monkeypatch.setattr(fr.grq_os_ingest, "courier", lambda p: sent.update(p))
    fr._tell_grq_os({"order_id": "AM 1"}, "Delivered", "Delivered", "T1", None, courier="expo")
    assert sent["courier"] == "expo"


def test_tell_grq_os_defaults_to_filex(monkeypatch):
    sent = {}
    monkeypatch.setattr(fr.grq_os_ingest, "courier", lambda p: sent.update(p))
    fr._tell_grq_os({"order_id": "AM 1"}, "Delivered", "Delivered", "T1", None)
    assert sent["courier"] == "filex"


def _row(code, tn, status="Label Created"):
    return {"order_id": code, "tracking_number": tn, "filex_status": status,
            "order_status": "Processed", "page_id": "notion-page"}


def test_expo_run_asks_expo_and_never_touches_notion():
    client = mock.Mock()
    client.get_status.return_value = [{"tracking_No": "E1", "trackingStatus": "Delivered", "eventTime": None}]
    told = []
    with mock.patch.object(fr, "FILEX_FROM_GRQ_OS", False), \
         mock.patch.object(fr.grqw, "parcels_in_flight", return_value=[_row("AM 1", "E1")]) as pif, \
         mock.patch.object(fr, "_as_notion_shape", side_effect=lambda r: r), \
         mock.patch.object(fr.courier_clients, "get_client", return_value=client) as gc, \
         mock.patch.object(fr.courier_clients, "configured", return_value=True), \
         mock.patch.object(fr.cutover, "write_notion", return_value=True), \
         mock.patch.object(fr.nc, "set_filex_status") as notion_status, \
         mock.patch.object(fr.nc, "update_order_status") as notion_order, \
         mock.patch.object(fr.nc, "set_last_update") as notion_time, \
         mock.patch.object(fr.nc, "query_filex_active") as notion_query, \
         mock.patch.object(fr, "_tell_grq_os", side_effect=lambda *a, **kw: told.append(kw.get("courier"))):
        fr.reconcile_active_orders(courier="expo")
    # Expo has no Notion history: GRQ OS is the work list even with FILEX_FROM_GRQ_OS off.
    pif.assert_called_once_with(within_days=14, courier="expo")
    notion_query.assert_not_called()
    gc.assert_called_once_with("expo")
    assert told == ["expo"]
    notion_status.assert_not_called(); notion_order.assert_not_called(); notion_time.assert_not_called()


def test_stuck_alert_names_the_courier():
    sent = []
    rows = [{"order_code": "AM 1", "tracking_number": "E1", "customer": "X"}]
    with mock.patch.object(fr.grqw, "parcels_stuck", return_value=rows) as ps, \
         mock.patch.object(fr, "send_telegram", side_effect=sent.append):
        fr.alert_stuck_orders(courier="expo")
    ps.assert_called_once_with(hours=24, courier="expo")
    assert "Expo" in sent[0]


def test_main_takes_courier_and_installs_the_reporter_by_name():
    with mock.patch.object(sys, "argv", ["filex_reconcile.py", "--status-only", "--courier", "expo"]), \
         mock.patch.object(fr, "reconcile_active_orders") as rec, \
         mock.patch.object(fr, "alert_stuck_orders") as stuck, \
         mock.patch("error_reporter.install") as inst:
        fr.main()
    rec.assert_called_once_with(cutoff_iso=None, courier="expo")
    stuck.assert_not_called()
    assert inst.call_args.args[0] == "expo-poll"


def test_an_unconfigured_courier_is_not_polled():
    with mock.patch.object(fr.courier_clients, "configured", return_value=False), \
         mock.patch.object(fr.courier_clients, "get_client") as gc, \
         mock.patch.object(fr.grqw, "parcels_in_flight") as pif:
        fr.reconcile_active_orders(courier="expo")
    gc.assert_not_called()
    pif.assert_not_called()


def test_the_dead_filex_settings_are_gone():
    import courier_clients as cc
    for k in ("FILEX_USERNAME", "FILEX_PASSWORD", "FILEX_ACCOUNT_NUMBER", "FILEX_API_BASE", "FilexClient"):
        assert not hasattr(fr, k), k
    assert all("tracking" not in cfg for cfg in cc._CONFIG.values())


def test_expo_has_a_nightly_reconcile_unit_like_filex():
    here = Path(__file__).resolve().parents[1] / "execution"
    svc = (here / "expo-reconcile.service").read_text()
    timer = (here / "expo-reconcile.timer").read_text()
    assert "filex_reconcile.py --courier expo" in svc and "--status-only" not in svc
    assert "expo_reconcile.log" in svc
    assert "OnCalendar=*-*-* 23:00:00" in timer and "Persistent=true" in timer


def test_missing_filex_login_is_an_error_but_expo_only_a_warning(caplog):
    import logging
    with mock.patch.object(fr.courier_clients, "configured", return_value=False), \
         mock.patch.object(fr.courier_clients, "get_client") as gc:
        with caplog.at_level(logging.WARNING, logger="filex_reconcile"):
            fr.reconcile_active_orders(courier="filex")
            fr.reconcile_active_orders(courier="expo")
    gc.assert_not_called()
    levels = [(r.levelno, r.getMessage().split(" ")[0]) for r in caplog.records if "not configured" in r.getMessage()]
    assert levels == [(logging.ERROR, "Filex"), (logging.WARNING, "Expo")]
