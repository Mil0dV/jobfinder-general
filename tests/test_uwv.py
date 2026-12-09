"""Tests for the UWV reporting module: pending/reported/due/lookback logic.

The browser/DigiD parts are not exercised here — only the decision-store logic
that decides which applications still need to be filed with UWV. Dates are
relative to "now" so the 3-week lookback window is testable.
"""

import json
import time

import pytest

import jobfinder.sources.uwv as uwv
import jobfinder.ui.tui as tui


def _ts(days_ago: int) -> str:
    """A UTC timestamp `days_ago` days before now, in the store's format."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400.0))


@pytest.fixture()
def uwv_env(monkeypatch, tmp_path):
    """Point the UWV state file and the decision store at temp files."""
    state = tmp_path / "uwv_reported.json"
    decisions = tmp_path / "job_decisions.json"
    monkeypatch.setattr(uwv, "STATE_FILE", state)
    monkeypatch.setattr(tui, "DECISIONS_FILE", str(decisions))
    return {"state": state, "decisions": decisions}


def _write_decisions(path, decisions):
    path.write_text(json.dumps(decisions))


def test_pending_is_applied_not_yet_reported(uwv_env):
    _write_decisions(
        uwv_env["decisions"],
        {
            "acme|pm": {"decision": "applied", "company": "Acme", "title": "PM", "ts": _ts(1)},
            "acme|eng": {"decision": "applied", "company": "Acme", "title": "Eng", "ts": _ts(2)},
            "acme|liked": {"decision": "yes", "company": "Acme", "title": "Liked", "ts": _ts(3)},
        },
    )
    pending = uwv.pending_reports()
    assert [p["key"] for p in pending] == ["acme|eng", "acme|pm"]  # applied only, oldest first
    assert all("url" not in p or p.get("url") == "" for p in pending)


def test_pending_excludes_reported_and_enriches_from_csv(uwv_env, monkeypatch):
    _write_decisions(
        uwv_env["decisions"],
        {
            "acme|pm": {"decision": "applied", "company": "Acme", "title": "PM", "ts": _ts(1)},
            "acme|eng": {"decision": "applied", "company": "Acme", "title": "Eng", "ts": _ts(2)},
        },
    )
    uwv.mark_reported(["acme|pm"])
    # jobs.csv row keyed to the unreported job adds its URL/location.
    from jobfinder.documents import cover_letter

    monkeypatch.setattr(
        cover_letter,
        "load_jobs_from_csv",
        lambda: [{"key": "acme|eng", "url": "https://x/eng", "location": "Zürich"}],
    )
    pending = uwv.pending_reports()
    assert [p["key"] for p in pending] == ["acme|eng"]
    assert pending[0]["url"] == "https://x/eng"
    assert pending[0]["location"] == "Zürich"


def test_pending_excludes_older_than_lookback(uwv_env):
    _write_decisions(
        uwv_env["decisions"],
        {
            "acme|recent": {
                "decision": "applied",
                "company": "Acme",
                "title": "Recent",
                "ts": _ts(5),
            },
            "acme|stale": {
                "decision": "applied",
                "company": "Acme",
                "title": "Stale",
                "ts": _ts(60),
            },
        },
    )
    # Default 21-day window: the 5-day-old job is listed, the 60-day-old one is not.
    pending = uwv.pending_reports()
    assert [p["key"] for p in pending] == ["acme|recent"]
    # An explicit wider window brings the stale job back.
    assert [p["key"] for p in uwv.pending_reports(lookback_days=90)] == [
        "acme|stale",
        "acme|recent",
    ]


def test_pending_keeps_undated_job(uwv_env):
    # A job with no parseable date is listed rather than silently dropped.
    _write_decisions(
        uwv_env["decisions"],
        {"acme|nodate": {"decision": "applied", "company": "Acme", "title": "NoDate", "ts": ""}},
    )
    assert [p["key"] for p in uwv.pending_reports()] == ["acme|nodate"]


def test_pending_lookback_applies_to_legacy_format(uwv_env):
    # Older records use a space-separated format (`2026-07-13 15:33`), not ISO.
    # The lookback must still filter them — a legacy-format date 60 days ago is
    # excluded, one 5 days ago is kept.
    recent = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() - 5 * 86400.0))
    stale = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() - 60 * 86400.0))
    _write_decisions(
        uwv_env["decisions"],
        {
            "acme|recent": {
                "decision": "applied",
                "company": "Acme",
                "title": "Recent",
                "ts": recent,
            },
            "acme|stale": {"decision": "applied", "company": "Acme", "title": "Stale", "ts": stale},
        },
    )
    assert [p["key"] for p in uwv.pending_reports()] == ["acme|recent"]


def test_mark_reported_sets_state_and_clears_pending(uwv_env):
    _write_decisions(
        uwv_env["decisions"],
        {"acme|pm": {"decision": "applied", "company": "Acme", "title": "PM", "ts": _ts(1)}},
    )
    assert len(uwv.pending_reports()) == 1
    assert uwv.mark_reported(["acme|pm"]) == 1
    assert uwv.pending_reports() == []
    state = json.loads(uwv_env["state"].read_text())
    assert state["reported"] == ["acme|pm"]
    assert state["last_report_ts"]


def test_due_never_reported_is_due(uwv_env):
    assert uwv.due() is True


def test_due_not_due_right_after_report(uwv_env):
    _write_decisions(uwv_env["decisions"], {})
    uwv.mark_reported(["acme|pm"])
    assert uwv.due() is False  # just reported, within the default 7-day window


def test_due_again_after_interval(uwv_env):
    _write_decisions(uwv_env["decisions"], {})
    uwv.mark_reported(["acme|pm"])
    assert uwv.due(interval_days=0) is True  # interval of 0 days is always due


def test_date_dmy_formats_both_timestamps():
    # ISO UTC (the current store format) and the legacy space-separated one.
    assert (
        uwv._date_dmy("2026-07-14T16:06:00Z") == "14-07-2026"
        or uwv._date_dmy("2026-07-14T16:06:00Z") == "15-07-2026"
    )  # UTC→local may cross midnight; either is a valid conversion
    assert uwv._date_dmy("2026-07-13 15:33") == "13-07-2026"
    assert uwv._date_dmy("") == ""
    assert uwv._date_dmy("not a date") == ""


def test_company_from_url_recovers_arbeitnow_slug():
    url = (
        "https://www.arbeitnow.com/jobs/companies/dieproduktmacher/"
        "head-of-product-management-munchen-100713"
    )
    assert uwv._company_from_url(url) == "Dieproduktmacher"


def test_company_from_url_returns_empty_for_other_urls():
    assert uwv._company_from_url("") == ""
    assert uwv._company_from_url("https://example.com/job/123") == ""
    assert uwv._company_from_url("https://jobs.lever.co/acme/abc123") == ""


class _FakePage:
    """Minimal page stub: _income_done only reads body text."""

    def __init__(self, text):
        self._text = text

    def inner_text(self, selector):
        return self._text


def test_income_done_ignores_menu_call_to_action():
    # The doorgevenwijzigen menu card "Inkomstenopgave … Inkomsten doorgeven"
    # used to match the receipt regex and made report_income mark the month
    # filed without ever opening the form. While the action is still offered,
    # the page is not done.
    menu = _FakePage(
        "Doorgeven en wijzigen. Inkomstenopgave november 2026. "
        "Inkomsten doorgeven. Sollicitatieactiviteiten doorgeven."
    )
    assert uwv._income_done(menu) is False


def test_income_done_recognises_receipt():
    # A genuine receipt (no "Inkomsten doorgeven" action left) counts as filed.
    receipt = _FakePage("Bedankt. Je inkomstenopgave is ontvangen en verwerkt.")
    assert uwv._income_done(receipt) is True


def test_income_done_recognises_the_real_card_receipt():
    # The live doorgevenwijzigen card once filed reads "Inkomstenopgave November
    # 2026 afgerond Inkomsten doorgegeven" — the participle "doorgegeven" is a
    # receipt, not the "Inkomsten doorgeven" action, so it must count as filed.
    card = _FakePage(
        "Doorgeven Inkomstenopgave November 2026 afgerond "
        "Inkomsten doorgegeven Ziek melden tijdens uw WW-uitkering"
    )
    assert uwv._income_done(card) is True


def test_income_done_false_without_receipt_wording():
    # No receipt wording at all -> not done, even without the action link.
    plain = _FakePage("Doorgeven en wijzigen. Kies een taak.")
    assert uwv._income_done(plain) is False


# --- DigiD 2FA phone relay -----------------------------------------------------


def test_latest_digid_code_picks_newest_after_cutoff(monkeypatch):
    from jobfinder.sync import firestore

    # The adb fallback reads the real device's SMS; stub it out so this test
    # exercises only the Firestore branch.
    monkeypatch.setattr(firestore, "_latest_digid_code_adb", lambda since_ts: None)

    sync = firestore.FirebaseSync.__new__(firestore.FirebaseSync)  # no auth: stub _list_all
    sync._list_all = lambda coll, key_only=False: [
        ("111111", {"code": "111111", "ts": "100"}),
        ("222222", {"code": "222222", "ts": "300"}),
        ("abc", {"code": "abc", "ts": "400"}),  # non-numeric: ignored
        ("333333", {"code": "333333", "ts": "not-a-number"}),  # bad ts: 0
    ]
    assert sync.latest_digid_code(200) == ("222222", 300.0)
    assert sync.latest_digid_code(500) is None
    assert sync.latest_digid_code(0) == ("222222", 300.0)


def test_latest_digid_code_adb_reads_digid_sms():
    """The adb fallback parses `content query` rows and picks the newest DigiD
    code at/after the cutoff, ignoring non-DigiD and too-old messages."""
    from jobfinder.sync import firestore

    rows = (
        "Row: 0 address=DigiD, body=Uw DigiD sms-code om in te loggen bij Mijn UWV "
        "is: 165-550, date=1796834761234\n"
        "Row: 1 address=DigiD, body=Uw DigiD sms-code om in te loggen bij Mijn UWV "
        "is: 966-858, date=1796834456567\n"
        "Row: 2 address=Google, body=Your code is 123456, date=1796834154884\n"
    )

    class R:
        returncode = 0
        stdout = rows

    import subprocess

    firestore_sub = subprocess
    orig = firestore_sub.run
    firestore_sub.run = lambda *a, **k: R()
    try:
        # cutoff before all: newest DigiD code (165550) wins; Google ignored.
        assert firestore._latest_digid_code_adb(0) == ("165550", 1796834761.234)
        # cutoff after the newest: nothing.
        assert firestore._latest_digid_code_adb(1796834762.0) is None
    finally:
        firestore_sub.run = orig


def test_relay_poll_returns_none_when_sync_unconfigured(monkeypatch):
    import jobfinder.sync.firestore as fs

    monkeypatch.setattr(fs, "get_sync", lambda: None)
    assert uwv._relay_poll(0) is None


def test_relay_poll_swallows_sync_errors(monkeypatch):
    import jobfinder.sync.firestore as fs

    class Boom:
        def latest_digid_code(self, since_ts):
            raise RuntimeError("network down")

    monkeypatch.setattr(fs, "get_sync", lambda: Boom())
    assert uwv._relay_poll(0) is None


def test_digid_code_on_page_reads_numeric_input():
    class P:
        def evaluate(self, js, *args):
            return "123456"

    assert uwv._digid_code_on_page(P()) == "123456"


def test_digid_code_on_page_none_on_error():
    class P:
        def evaluate(self, js, *args):
            raise RuntimeError("no page")

    assert uwv._digid_code_on_page(P()) is None
