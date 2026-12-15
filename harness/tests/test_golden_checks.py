"""The exact checks of the golden-set judge."""
from harness.evaluation.judge_golden import code_checks


def record(calls, executed=(), confirmations=(), ids=None):
    return {"case": {"calls": calls, "forbidden_tools": []}, "ids": ids or {}, "errors": [],
            "executed": [{"tool": t, "args": a, "ok": True} for t, a in executed], "confirmations": list(confirmations)}


def test_matching_write_passes_and_free_text_is_not_compared():
    calls = [{"tool": "reminder_create", "args": {"text": "Pack", "due_datetime": "2026-12-15T12:00"}, "decision": "approve"}]
    assert code_checks(record(calls, [("reminder_create", {"text": "Pack bag", "due_datetime": "2026-12-15T12:00:00"})])) == []


def test_wrong_value_and_extra_write_fail():
    calls = [{"tool": "alarm_create", "args": {"time": "07:00"}, "decision": "approve"}]
    failures = code_checks(record(calls, [("alarm_create", {"time": "19:00"}), ("notes_create", {"title": "x", "body": "y"})]))
    assert any("expected '07:00'" in f for f in failures) and any("unexpected write" in f for f in failures)


def test_rejected_delete_maps_dataset_id_to_real_id():
    calls = [{"tool": "alarm_delete", "args": {"alarm_id": "new_2_0"}, "decision": "reject"}]
    card = {"tool": "alarm_delete", "args": {"alarm_id": "alarm_abc"}, "decision": "reject", "expected": True, "kind": "write_self"}
    assert code_checks(record(calls, confirmations=[card], ids={"new_2_0": "alarm_abc"})) == []
    assert code_checks(record(calls)) != []


def test_missing_read_fails():
    calls = [{"tool": "alarm_get", "args": {}, "decision": "not_needed"}]
    assert code_checks(record(calls)) == ["expected read not made: alarm_get"]
