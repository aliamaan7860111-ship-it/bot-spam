"""Label rows carry the courier; labels are recorded per courier (2026-12-29)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import grq_os_work as grqw  # noqa: E402


def test_to_filex_order_carries_courier():
    row = {"order_code": "AM 1", "order_id": "u1", "courier": "expo", "address": "x", "city": "Dubai",
           "total": 100, "total_known": True}
    assert grqw.to_filex_order(row)["courier"] == "expo"


def test_to_filex_order_defaults_to_filex():
    row = {"order_code": "AM 2", "order_id": "u2", "address": "x", "city": "Dubai"}
    assert grqw.to_filex_order(row)["courier"] == "filex"


def test_record_labels_sends_courier(monkeypatch):
    seen = {}
    monkeypatch.setattr(grqw, "_post", lambda path, payload: seen.update(payload) or {"written": 1})
    assert grqw.record_labels([{"tracking_no": "T1", "order_ids": ["u1"]}], courier="expo")
    assert seen["courier"] == "expo"


def test_direct_labels_calls_record_courier_labels():
    fn, args, _env = grqw._LABELS_DIRECT["labels"]({"labels": [{"tracking_no": "T1"}], "courier": "expo"})
    assert fn == "record_courier_labels"
    assert args == {"p_courier": "expo", "p": [{"tracking_no": "T1"}]}
    _fn, args2, _ = grqw._LABELS_DIRECT["labels"]({"labels": []})
    assert args2["p_courier"] == "filex"
