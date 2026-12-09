"""UWV sollicitatieactiviteiten — report your job applications to UWV (Mijn Werkmap).

UWV requires you to file each *sollicitatieactiviteit* (an application, a webinar,
a network call, …) separately. The filing is DigiD-gated (mijn.uwv.nl / werk.nl)
with no public API, and DigiD's 2FA (SMS or the DigiD app) is designed to need a
human — so it cannot be fully automated. What this does instead:

  * keeps a persistent DigiD browser session (like the WTTJ source) so you log in
    once and the session survives;
  * reads the applied jobs from the decision store (job_decisions.json — synced
    with the phone, so applications made on any device are all here) and lists
    the ones from the last 3 weeks not yet reported to UWV;
  * opens the browser and auto-files them one by one — you do the DigiD login
    once, it fills and submits the form for each job and verifies each filing
    against the UWV API — then marks them reported so they never reappear.

It is a periodic, human-in-the-loop step — not per-application. Run it on demand
(`jobfinder --uwv` or `/uwv` in the shell); the shell nudges you when it's due.
"""

import calendar
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from jobfinder.config.paths import PROJECT_ROOT

PROFILE_DIR = Path(os.getenv("UWV_PROFILE_DIR") or PROJECT_ROOT / ".jobfinder_uwv_profile")
CAPTURE_FILE = PROJECT_ROOT / ".jobfinder_uwv_capture.jsonl"
STATE_FILE = PROJECT_ROOT / "uwv_reported.json"
APP_URL = "https://mijn.uwv.nl/mijntaken/nog-doen"
# The sollicitatie filing task ("Uw sollicitatieactiviteiten doorgeven"). UWV
# mints a NEW task (new id, new 4-week Periode) every period and retires the
# old one, so the id is not stable — discover it from the "nog doen" list
# instead of hardcoding (a hardcoded id goes stale and files into a dead task).
TASKS_URL = "https://mijn.uwv.nl/mijntaken/nog-doen"
TASK_TITLE_RE = r"sollicitatieactiviteiten doorgeven"
# Activity type for a normal job application ("Sollicitatie op vacature").
ACTIVITY_TYPE = os.getenv("UWV_ACTIVITY_TYPE", "sollicitatie-op-vacature")

# Monthly income declaration ("Inkomstenopgave", /doorgevenwijzigen) — report zero
# income for the period when you earn nothing. The form stands ready from the
# first day of the month after the 4-week period ends.
INCOME_URL = "https://mijn.uwv.nl/doorgevenwijzigen?dmn=2H"
INCOME_FORM_URL = "https://mijn.uwv.nl/mijnww/inkomstenformulier"
INCOME_LOGIN_URL = (
    "https://mijn.uwv.nl/iam/inloggen/?ReturnUrl="
    "https:%2F%2Fmijn.uwv.nl%2Fdoorgevenwijzigen%3Fdmn%3D2H"
)
INCOME_STATE_FILE = PROJECT_ROOT / "uwv_income.json"
# Email for the form's receipt confirmation (override with UWV_INCOME_EMAIL).
INCOME_EMAIL = os.getenv("UWV_INCOME_EMAIL", "intensmilo@gmail.com")

# Contact person when we don't know one.
DEFAULT_CONTACT = os.getenv("UWV_DEFAULT_CONTACT", "onbekend")
_STATIC_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".woff", ".woff2")
_NOISE_HOSTS = ("google", "gstatic", "doubleclick", "segment", "sentry", "datadog", "amplitude")
_DEFAULT_INTERVAL_DAYS = 7
_DEFAULT_LOOKBACK_DAYS = 21


def _load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def last_report_ts() -> str | None:
    """UTC timestamp of the last UWV reporting session, or None if never."""
    return _load_state().get("last_report_ts")


# Timestamp formats seen in the decision store: the current ISO-8601 UTC
# (`2026-10-22T20:51:17Z`) and an older space-separated one (`2026-07-13 15:33`).
_TS_FORMATS = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


def _days_since(ts: str | None) -> float | None:
    if not ts:
        return None
    for fmt in _TS_FORMATS:
        try:
            return (time.time() - time.mktime(time.strptime(ts, fmt))) / 86400.0
        except ValueError:
            continue
    return None


def due(interval_days: int | None = None) -> bool:
    """True when a UWV report is due: never reported, or the last report is older
    than `interval_days` (default from UWV_REPORT_INTERVAL_DAYS, else 7)."""
    if interval_days is None:
        try:
            interval_days = int(os.getenv("UWV_REPORT_INTERVAL_DAYS", _DEFAULT_INTERVAL_DAYS))
        except ValueError:
            interval_days = _DEFAULT_INTERVAL_DAYS
    days = _days_since(last_report_ts())
    return days is None or days >= interval_days


def _lookback_days() -> int:
    """How far back (days) to look for applications to file with UWV."""
    try:
        return int(os.getenv("UWV_REPORT_LOOKBACK_DAYS", _DEFAULT_LOOKBACK_DAYS))
    except ValueError:
        return _DEFAULT_LOOKBACK_DAYS


def pending_reports(lookback_days: int | None = None) -> list[dict]:
    """Applied jobs not yet reported to UWV, within the last `lookback_days`
    (default from UWV_REPORT_LOOKBACK_DAYS, else 21 = 3 weeks), oldest first.

    Driven by the decision store (applied decisions carry company/title/ts and are
    synced with the phone), so it covers applications made on any device. A
    matching jobs.csv row adds the URL and location. Applications older than the
    window are not listed (UWV only needs recent activity); a job with no
    parseable date is still listed rather than silently dropped.
    """
    from jobfinder.ui.tui import load_decisions

    if lookback_days is None:
        lookback_days = _lookback_days()
    decisions = load_decisions()
    applied = [
        (key, rec)
        for key, rec in decisions.items()
        if isinstance(rec, dict) and rec.get("decision") == "applied"
    ]
    reported = set(_load_state().get("reported", []))
    pending = []
    for key, rec in applied:
        if key in reported:
            continue
        ts = rec.get("ts", "")
        days = _days_since(ts)
        if days is not None and days > lookback_days:
            continue  # older than the window — not needed for UWV
        pending.append(
            {
                "key": key,
                "company": rec.get("company", ""),
                "title": rec.get("title", ""),
                "ts": ts,
            }
        )

    # Enrich with the URL/location from jobs.csv when the key matches a saved row.
    try:
        from jobfinder.documents.cover_letter import load_jobs_from_csv

        by_key = {r.get("key", ""): r for r in load_jobs_from_csv() if r.get("key")}
    except Exception:
        by_key = {}
    for item in pending:
        row = by_key.get(item["key"])
        if row:
            item["url"] = row.get("url", "")
            item["location"] = row.get("location", "")
    pending.sort(key=lambda x: x.get("ts") or "")
    return pending


def mark_reported(keys: list[str]) -> int:
    """Record that these applied jobs were filed with UWV. Returns how many."""
    if not keys:
        return 0
    state = _load_state()
    reported = set(state.get("reported", []))
    reported.update(keys)
    state["reported"] = sorted(reported)
    state["last_report_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_state(state)
    return len(keys)


def _load_income_state() -> dict:
    try:
        with open(INCOME_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_income_state(state: dict):
    with open(INCOME_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def income_reported_periods() -> list[str]:
    """Period keys (e.g. '2026-11') already declared with zero income."""
    return _load_income_state().get("reported", [])


def mark_income_reported(period: str) -> None:
    """Record that this period's zero-income declaration was filed."""
    state = _load_income_state()
    reported = state.setdefault("reported", [])
    if period not in reported:
        reported.append(period)
    state["last_income_ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_income_state(state)
    _push_income_state_async(state.get("reported", []), state.get("last_income_ts", ""))


def _push_income_state_async(reported: list, last_ts: str) -> None:
    """Best-effort background push of the income bookkeeping to the phone."""
    try:
        from jobfinder.sync.firestore import get_sync

        sync = get_sync()
        if sync:
            import threading

            def _push():
                try:
                    sync.push_income_state(reported, last_ts)
                except Exception:
                    pass

            threading.Thread(target=_push, daemon=True).start()
    except Exception:
        pass


def income_due() -> bool:
    """True when this month's zero-income declaration is not filed yet.

    The Inkomstenopgave for month M covers 4-week period(s) ending in M-1;
    it stands ready from the first of M. We key the bookkeeping on the
    declaration month, so the nudge fires once per month.
    """
    period = time.strftime("%Y-%m")
    return period not in income_reported_periods()


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit(
            "Playwright is not installed. Run:\n"
            "  uv sync --extra wttj --extra dev && uv run playwright install chromium\n"
            "  (uv sync prunes extras you don't list — include the ones you need)"
        )
    return sync_playwright


def session_available() -> bool:
    """True when a DigiD login profile exists and Playwright is importable."""
    if not PROFILE_DIR.is_dir():
        return False
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


def _shape(value, depth=0):
    """Structure of a JSON value without its content (keys, list lengths, types)."""
    if isinstance(value, dict):
        if depth >= 3:
            return "{…}"
        return {k: _shape(v, depth + 1) for k, v in list(value.items())[:25]}
    if isinstance(value, list):
        return [f"len={len(value)}", _shape(value[0])] if value else []
    return type(value).__name__


def _log_response(response, out):
    """Append one API call (URL, request body, response *shape*) — never headers/cookies."""
    req = response.request
    if req.resource_type not in ("xhr", "fetch"):
        return
    parts = urlsplit(req.url)
    if parts.path.lower().endswith(_STATIC_EXT) or any(n in parts.netloc for n in _NOISE_HOSTS):
        return
    try:
        body = (req.post_data or "")[:20000] or None
    except Exception:
        body = None  # binary / undecodable request body
    entry = {
        "method": req.method,
        "url": f"{parts.scheme}://{parts.netloc}{parts.path}"
        + (f"?{parts.query}" if parts.query else ""),
        "status": response.status,
        "request_body": body,
    }
    try:
        entry["response_shape"] = _shape(response.json())
    except Exception:
        entry["response_shape"] = None
    out.write(json.dumps(entry, ensure_ascii=False) + "\n")
    out.flush()


def login(capture: bool = True) -> None:
    """Open a browser window so the user can sign in to UWV with DigiD; the session
    persists on disk. With `capture`, the app's XHR/fetch calls are logged to
    CAPTURE_FILE (URLs, request bodies and response shapes only) — used to find
    the filing API if it ever becomes automatable.
    """
    sync_playwright = _require_playwright()
    PROFILE_DIR.mkdir(exist_ok=True)
    print(
        "A browser window will open. Sign in to UWV with DigiD (SMS or the DigiD app),\n"
        "open the 'Sollicitatieactiviteiten doorgeven' task, then close the window to finish."
    )
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=False,
            viewport=None,
            # DigiD refuses sign-in from browsers that announce they are automated.
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        out = open(CAPTURE_FILE, "a", encoding="utf-8") if capture else None
        if out:
            ctx.on("response", lambda r: _log_response(r, out))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(APP_URL)
        try:
            ctx.wait_for_event("close", timeout=0)  # until the user closes the window
        except Exception:
            pass
        if out:
            out.close()
    print(
        f"Session saved in {PROFILE_DIR}/"
        + (f"; API calls logged to {CAPTURE_FILE}" if capture else "")
    )


def _fmt_date(ts: str) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return ts or "?"


def print_pending(pending: list[dict]):
    if not pending:
        print("\n   ✓ Nothing to report — every applied job is already filed with UWV.")
        return
    print(f"\n   {len(pending)} application(s) to file with UWV:")
    for i, item in enumerate(pending, 1):
        loc = f"  ·  {item['location']}" if item.get("location") else ""
        print(
            f"   {i:>3}. {item.get('title', '?')} @ {item.get('company', '?')}"
            f"  ({_fmt_date(item.get('ts', ''))}{loc})"
        )
        if item.get("url"):
            print(f"        {item['url']}")


def _company_from_url(url: str) -> str:
    """Recover a company name from a job URL when the store only has 'Unknown'.

    Arbeitnow (/companies/<slug>/) is the pattern that matters; anything else
    returns ''. Returns '' when nothing usable is found.
    """
    if not url:
        return ""
    parts = [seg for seg in urlsplit(url).path.split("/") if seg]
    if "companies" in parts:
        i = parts.index("companies")
        if i + 1 < len(parts):
            return parts[i + 1].replace("-", " ").title()
    return ""


def _date_dmy(ts: str) -> str:
    """The application date as dd-mm-jjjj (the form's date format), or ''."""
    for fmt in _TS_FORMATS:
        try:
            t = time.strptime(ts, fmt)
        except ValueError:
            continue
        if fmt.endswith("Z"):
            t = time.localtime(calendar.timegm(t))
        return time.strftime("%d-%m-%Y", t)
    return ""


def _activity_count(page) -> int | None:
    """How many sollicitatie activities are filed, counted from the rendered list.

    The `/kias/.../application-activities` API returned a list that did not
    grow after a submit (stale or paginated), while the page's own list under
    "Uw doorgegeven sollicitatieactiviteiten" showed the new row — so count
    the rendered rows instead.
    """
    try:
        return page.evaluate(
            "() => { "
            "let n = 0; "
            "document.querySelectorAll('table tr').forEach(tr => { "
            "  if (/sollicitatie/i.test(tr.innerText)) n++; }); "
            "if (n) return n; "
            "const txt = document.body.innerText; "
            "const m = txt.match(/(\\d+)\\s+activiteiten\\s+doorgegeven/i); "
            "return m ? parseInt(m[1], 10) : null; }"
        )
    except Exception:
        return None


def _wait_for_count(page, expected: int, timeout: int = 15) -> int | None:
    """Poll the activity count until it reaches `expected` (the API lags a bit)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        c = _activity_count(page)
        if c is not None and c >= expected:
            return c
        page.wait_for_timeout(1000)
    return _activity_count(page)


_PERIODE_RE = re.compile(
    r"Periode:\s*(\d{2}-\d{2}-\d{4})\s*tot(?:\s*en\s*met)?\s*(\d{2}-\d{2}-\d{4})"
)


def _task_period(page) -> tuple[str, str] | None:
    """The open task's reporting window ("Periode: dd-mm-jjjj tot en met …") as
    (lo, hi) ISO dates, or None. UWV's real requirement boundary — applications
    are selected by this, not by a rolling week count."""
    try:
        m = _PERIODE_RE.search(page.inner_text("body"))
        if not m:
            return None
        fmt = "%d-%m-%Y"
        return (
            time.strftime("%Y-%m-%d", time.strptime(m.group(1), fmt)),
            time.strftime("%Y-%m-%d", time.strptime(m.group(2), fmt)),
        )
    except Exception:
        return None


def unmark_reported(keys: list[str]) -> int:
    """Remove keys from the reported store so they come back as pending
    (e.g. jobs a previous run marked reported but never actually filed)."""
    if not keys:
        return 0
    state = _load_state()
    reported = set(state.get("reported", []))
    before = len(reported)
    reported.difference_update(keys)
    state["reported"] = sorted(reported)
    _save_state(state)
    return before - len(reported)


def _type(page, selector: str, value: str):
    """Click a field and type into it (real key events, for the date picker)."""
    page.click(selector)
    page.keyboard.press("Control+a")
    page.type(selector, value, delay=30)


def _set_date(page, selector: str, date: str, attempts: int = 3):
    """Type the date and verify it stuck; clear-and-retype on mismatch.

    Chrome's autofill (and UWV's date picker) can replace what we typed —
    '11-11-2026' came back when '20-11-2026' was typed — so read the value
    back and retry with a hard clear until it matches.
    """
    for attempt in range(attempts):
        _type(page, selector, date)
        page.wait_for_timeout(400)
        got = page.eval_on_selector(selector, "e => e.value")
        if got == date:
            return
        # Nuke the field via JS (bypasses any widget state) and type once more.
        page.eval_on_selector(
            selector,
            "(e, v) => { e.value = ''; e.dispatchEvent(new Event('input', {bubbles: true})); }",
            date,
        )
    raise RuntimeError(f"date field shows {got!r}, expected {date!r}")


_SAFE_RE = re.compile(
    r"[^0-9a-zA-Zàáâäãåąčćęèéêëėįìíîïłńòóôöõøùúûüųūÿýżźñçčšž"
    r"ÀÁÂÄÃÅĄĆČĖĘÈÉÊËÌÍÎÏĮŁŃÒÓÔÖÕØÙÚÛÜŲŪŸÝŻŹÑßÇŒÆČŠŽ∂ð.,:;\-_&@!()'\"?*/\\ #\n\r]"
)
_FOLD = str.maketrans({"–": "-", "—": "-", "‘": "'", "’": "'", "“": '"', "”": '"'})
_REPL = {"%": " procent", "€": " EUR", "£": " GBP", "$": " USD"}


def _safe_text(text: str) -> str:
    """Fold characters UWV's RegularInputValidator rejects into accepted ones.

    The field's allowlist (read from mijn.uwv.nl's main.js) is letters, digits,
    punctuation and a handful of accented characters — no %, no €, no en/em
    dashes. Jobs titles like "… (100%, m/f/d)" fail on the %, so fold the
    typographic dashes/quotes first, then replace each still-rejected
    character with a readable equivalent (% -> " procent").
    """
    out = text.translate(_FOLD)
    out = _SAFE_RE.sub(lambda m: _REPL.get(m.group(0), ""), out)
    return out


def _fill_form(page, title: str, company: str, date: str):
    """Fill the sollicitatie form for one application."""
    try:
        page.select_option("#activiteit", ACTIVITY_TYPE)
    except Exception:
        page.select_option("#activiteit", label="Sollicitatie op vacature")
    _set_date(page, "#wanneer_was_uw_sollicitatieactiviteit", date)
    _type(page, "#naar_welke_functie_heeft_u_gesolliciteerd", _safe_text(title))
    _type(page, "#hoe_heet_het_bedrijf_of_de_organisatie", _safe_text(company))
    _type(page, "#hoe_heet_de_contactpersoon", DEFAULT_CONTACT)


def _clamp_date_to_task(page, date: str) -> str:
    """Clamp the application date into the task's reporting window.

    UWV rejects a date outside the task's reporting window ("De datum moet
    voor of op de einddatum van de taak liggen, en mag niet in de toekomst
    liggen"). The window is rendered on the page ("Periode: dd-mm-jjjj tot en
    met dd-mm-jjjj"); a date outside it is moved to the nearest edge. Returns
    the date to use.
    """
    try:
        m = re.search(
            r"Periode:\s*(\d{2}-\d{2}-\d{4})\s*tot(?:\s*en\s*met)?\s*(\d{2}-\d{2}-\d{4})",
            page.inner_text("body"),
        )
    except Exception:
        return date
    if not m:
        return date
    fmt = "%d-%m-%Y"
    try:
        d = time.strptime(date, fmt)
        lo = time.strptime(m.group(1), fmt)
        hi = time.strptime(m.group(2), fmt)
    except ValueError:
        return date
    if d < lo:
        return m.group(1)
    if d > hi:
        return m.group(2)
    return date


# --- Monthly zero-income declaration (Inkomstenopgave) ------------------------
#
# With a WW benefit you must report your income every month — and when you earn
# nothing, you still have to declare that. The Inkomstenopgave stands ready on
# Mijn UWV from the first day of each month (mijn.uwv.nl/doorgevenwijzigen);
# this files "no income" for it: every monetary field left at 0, submitted,
# confirmed. Same persistent DigiD session as the sollicitatie filing above.

_INCOME_DONE_RE = re.compile(
    r"inkomstenopgave.*(?:ontvangen|verstuurd|ingediend|doorgegeven)"
    r"|(?:ontvangen|verstuurd|ingediend|doorgegeven).*inkomstenopgave"
    r"|inkomsten\s+door\s*gegeven",
    re.IGNORECASE | re.DOTALL,
)
# The menu's call-to-action ("Inkomsten doorgeven" / "Inkomsten door te geven") —
# while it is visible the declaration can still be filed, so the page is NOT done
# no matter what the body text says. A page that still offers the action is by
# definition unfiled; only a receipt (the action gone) counts. The receipt's
# "Inkomsten doorgegeven" (participle) does not contain the action's "Inkomsten
# doorgeven" (infinitive), so this guard never blocks a genuine receipt.
_INCOME_ACTION_RE = re.compile(r"inkomsten\s+door\s*(?:te\s*)?geven\b", re.IGNORECASE)


def _income_done(page) -> bool:
    """True when the page says the Inkomstenopgave was received/sent.

    The doorgevenwijzigen menu carries the call-to-action card "Inkomstenopgave …
    Inkomsten doorgeven" — its wording used to match the receipt regex and made
    report_income mark the month filed without ever opening the form. A page that
    still offers the "Inkomsten doorgeven" action is by definition not filed, so
    the receipt wording only counts when that action is gone.
    """
    try:
        body = page.inner_text("body")
    except Exception:
        return False
    if not _INCOME_DONE_RE.search(body):
        return False
    # Still offerable => not filed yet (the menu card, not a receipt).
    return not _INCOME_ACTION_RE.search(body)


def _open_income_form(page) -> bool:
    """From the "Doorgeven en wijzigen" menu, open the Inkomstenopgave form —
    the card reads "Inkomstenopgave … November 2026 … Inkomsten doorgeven"."""
    try:
        btn = page.get_by_role("link", name="Inkomsten doorgeven").first
        if not btn.is_visible(timeout=3000):
            btn = page.get_by_role("button", name="Inkomsten doorgeven").first
        if btn.is_visible(timeout=3000):
            btn.click()
            page.wait_for_timeout(2500)
            return True
    except Exception:
        pass
    return False


def _check_uwv_checkbox(page, selector: str) -> bool:
    """Tick a UWV custom checkbox. The real <input> is visually hidden
    (positioned off-screen); the visible control is its <label>, so click
    that and verify the input ended up checked."""
    try:
        # the input may sit inside its <label> (Truthfully) or be referenced
        # by for=; label:has() covers both, and the label is the visible box.
        locator = page.locator(f"label:has({selector})").first
        locator.click(timeout=5000)
        page.wait_for_timeout(400)
        return bool(page.eval_on_selector(selector, "e => e.checked"))
    except Exception:
        return False


def _click_step_button(page, label: str) -> bool:
    """Click a wizard step button ("Verder"/"Volgende")."""
    try:
        btn = page.get_by_role("button", name=label, exact=False).first
        if btn.is_visible(timeout=3000):
            btn.click()
            page.wait_for_timeout(2500)
            return True
    except Exception:
        pass
    return False


def _prefilled_income(page) -> str | None:
    """The sv-loon UWV pre-filled for this month (the main, id-less input),
    or None when there is none."""
    try:
        return page.evaluate(
            "() => { const el = document.querySelector(\"input[name='sv_loon']\");"
            " return el ? el.value : null; }"
        )
    except Exception:
        return None


def _file_zero_wizard(page, email: str, submit: bool) -> bool:
    """Drive the Inkomstenopgave wizard (3 steps) and file zero income.

    Step 1 "Intentieverklaring": tick the truthfulness box, Verder.
    Step 2 "dienstverbanden": tick every known employment, Volgende.
    Step 3 "inkomsten": UWV pre-fills the sv-loon; it must already be 0,00
       (a non-zero pre-fill means the employer reported income — refuse and
       let the candidate review, never silently overwrite). Volgende.
    Step 4 "Bevestigen": the e-mail address twice, then "Gegevens versturen".

    Returns True when the declaration was filed (or, with submit=False, when
    the wizard was walked through to the confirmation step without sending).
    """
    # Step: Intentieverklaring
    if page.query_selector("#Truthfully"):
        if not _check_uwv_checkbox(page, "#Truthfully"):
            raise RuntimeError("could not tick the truthfulness checkbox")
        if not _click_step_button(page, "Verder"):
            raise RuntimeError("no 'Verder' button on the intentieverklaring step")
    # Step: dienstverbanden — tick every known employment
    for dv in page.query_selector_all("input[name$='.IsGeselecteerd']"):
        name = dv.get_attribute("name") or ""
        if not _check_uwv_checkbox(page, f"input[name='{name}']"):
            raise RuntimeError(f"could not tick employment checkbox {name}")
    if not _click_step_button(page, "Volgende"):
        raise RuntimeError("no 'Volgende' button on the dienstverbanden step")
    # Step: inkomsten — the pre-fill must already be zero
    val = _prefilled_income(page)
    if val is not None and val.strip() not in ("", "0", "0,00", "0.00"):
        raise RuntimeError(
            f"UWV pre-filled income {val!r} for this month — review it manually; "
            "not filing zeros over real reported income"
        )
    if not _click_step_button(page, "Volgende"):
        raise RuntimeError("no 'Volgende' button on the inkomsten step")
    # Step: Bevestigen — e-mail twice, then send
    if not submit:
        print("   Preview: wizard walked to the confirmation step, NOT submitted.")
        return False
    page.fill("#EmailAdres", email)
    page.fill("#EmailAdresControle", email)
    errs = _form_errors(page)
    if errs:
        _dump_page(page, "income_validation")
        raise RuntimeError("form validation: " + "; ".join(errs[:3]))
    try:
        page.locator("button[type=submit]").first.click(timeout=5000)
    except Exception:
        _dump_page(page, "income_submit")
        raise RuntimeError("no 'Gegevens versturen' submit button")
    deadline = time.time() + 60
    while time.time() < deadline:
        if _income_done(page):
            return True
        try:
            page.wait_for_timeout(1500)
        except Exception:
            break
    _dump_page(page, "income_submit_timeout")
    raise TimeoutError("no submission confirmation within timeout")


def report_income(declaration_month: str | None = None, submit: bool = True) -> bool:
    """File the monthly zero-income declaration ("Inkomstenopgave").

    `declaration_month` is 'YYYY-MM' (the month the form stands in; defaults to
    the current month). With `submit` it actually sends the declaration; without
    it the form is filled with zeros but not sent (preview). Returns True when
    the declaration was filed (or confirmed already on file).
    """
    if declaration_month is None:
        declaration_month = time.strftime("%Y-%m")
    period = income_reported_periods()
    if declaration_month in period:
        # Already filed — a no-op, not a re-launch. The browser would otherwise
        # open and sit on the DigiD login page (the session cookie does not
        # survive), which is exactly what the monthly nudge exists to avoid.
        print(f"   Inkomstenopgave for {declaration_month} already filed (zero income).")
        return True

    if not session_available():
        print("\n   No UWV session yet — opening a browser to sign in with DigiD.")
        login()

    sync_playwright = _require_playwright()
    # Another session may hold the persistent-profile lock (a sollicitatie
    # filing, or a second jobfinder); Chromium would refuse to start on it.
    lock = PROFILE_DIR / "SingletonLock"
    if lock.exists():
        print(
            "   ✗ The UWV browser profile is in use by another session — "
            "try again when it's free."
        )
        return False
    headless = os.getenv("UWV_HEADED", "").lower() not in ("1", "true", "yes")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=headless,
            viewport=None,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        out = open(CAPTURE_FILE, "a", encoding="utf-8") if submit else None
        if out:
            ctx.on("response", lambda r: _log_response(r, out))
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(INCOME_FORM_URL, wait_until="domcontentloaded", timeout=60000)
            _wait_for_login(page, headless=headless)
            if "inkomstenformulier" not in page.url:
                # the form may only appear via the menu's "Inkomsten doorgeven"
                page.goto(INCOME_URL, wait_until="domcontentloaded", timeout=60000)
                _wait_for_login(page, headless=headless)
                for attempt in range(4):
                    _dismiss_banners(page)
                    _handle_session_modals(page)
                    if _income_done(page):
                        print(f"   ✓ Inkomstenopgave for {declaration_month} already on file.")
                        if submit:
                            mark_income_reported(declaration_month)
                        return True
                    if "inkomstenformulier" in page.url:
                        break
                    if not _open_income_form(page):
                        print(f"   Income form not visible (attempt {attempt + 1}) — reloading…")
                        page.goto(INCOME_URL, wait_until="domcontentloaded", timeout=60000)
                    else:
                        break
                else:
                    _dump_page(page, "income_form_missing")
                    print("   ✗ Could not find the Inkomstenopgave form — file it manually.")
                    return False

            _dismiss_banners(page)
            _handle_session_modals(page)
            try:
                filed = _file_zero_wizard(page, INCOME_EMAIL, submit)
            except Exception as e:
                print(f"   ✗ {e}")
                return False
            if not filed:
                return False
            print(f"   ✓ Zero-income declaration for {declaration_month} filed.")
            mark_income_reported(declaration_month)
            return True
        finally:
            if out:
                out.close()
            try:
                ctx.close()
            except Exception:
                pass


def _form_errors(page) -> list[str]:
    """Visible validation errors in the open form (UWV renders them per-field)."""
    try:
        errs = page.eval_on_selector_all(
            ".form-row__error, validation-message span",
            "els => els.map(e => (e.innerText || '').trim()).filter(Boolean)",
        )
    except Exception:
        return []
    out = []
    for e in errs:
        if e not in out:
            out.append(e)
    return out


def _submit_and_wait(page, timeout: int = 60):
    """Click submit and confirm the activity was filed.

    After a successful submit the form does NOT stay open — UWV collapses it
    back behind the "Extra sollicitatieactiviteit doorgeven" button and shows
    a "Sollicitatieactiviteit doorgegeven" confirmation. So success is: the
    confirmation text appears, or the form field disappears from the page.
    """
    page.click("form:has(#activiteit) button[type=submit]")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body = page.inner_text("body").lower()
        except Exception:
            body = ""  # navigated away
        if "sollicitatieactiviteit doorgegeven" in body and "u kunt hierboven" in body:
            return  # confirmation visible
        try:
            gone = not page.is_visible("#naar_welke_functie_heeft_u_gesolliciteerd", timeout=500)
        except Exception:
            gone = True
        if gone:
            return  # form collapsed after submit
        page.wait_for_timeout(1000)
    _dump_page(page, "submit_timeout")
    errs = _form_errors(page)
    if errs:
        print("   UWV says: " + " | ".join(errs)[:300], flush=True)
    raise TimeoutError("no submit confirmation within timeout")


def _digid_code_on_page(page) -> str | None:
    """A DigiD login code already typed into the page (the phone relay's input),
    or None. DigiD's code field is the only numeric-only input on the login
    screen; anything else (BSN has a different shape, search boxes are text)
    is left alone."""
    try:
        return page.evaluate(
            """() => {
                const els = [...document.querySelectorAll('input')]
                    .filter(e => e.type !== 'hidden' && e.offsetParent !== null);
                for (const e of els) {
                    const v = (e.value || '').trim();
                    if (/^\\d{4,10}$/.test(v)) return v;
                }
                return null;
            }"""
        )
    except Exception:
        return None


def _enter_digid_code(page, code: str) -> bool:
    """Type a relayed DigiD code into the login page's code field and submit.

    DigiD's code entry has come in two shapes: a single numeric input, and six
    one-digit `<input type=number class=code_box>` boxes that auto-advance as
    each digit is typed (the current Mijn UWV flow). Both are handled: the
    split boxes are filled digit by digit (each keystroke moves focus to the
    next box, which is how a person fills them), then the code form is
    submitted. Returns False when no field could be filled — the caller falls
    back to waiting for the human.
    """
    try:
        # Shape 1: six single-digit code boxes (DigiD's current split field).
        boxes = page.locator("input.code_box, input[id^='smscode_smscode_field_']")
        if boxes.count() >= 2:
            for i, ch in enumerate(code):
                try:
                    boxes.nth(i).fill(ch)
                except Exception:
                    pass
            page.wait_for_timeout(500)
            for sel in ("form button[type=submit]", "button[type=submit]"):
                try:
                    btn = page.locator(sel).first
                    if btn.is_visible(timeout=1500):
                        btn.click()
                        return True
                except Exception:
                    continue
            return True  # boxes filled; DigiD may auto-submit on the last digit

        # Shape 2: a single numeric input (the older shape).
        filled = page.evaluate(
            """(code) => {
                const els = [...document.querySelectorAll('input')]
                    .filter(e => e.type !== 'hidden' && e.offsetParent !== null);
                for (const e of els) {
                    const v = (e.value || '').trim();
                    if (v && /^\\d{4,10}$/.test(v)) continue;  // already filled
                    const proto = Object.getPrototypeOf(e);
                    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                    if (setter) setter.call(e, code); else e.value = code;
                    e.dispatchEvent(new Event('input', {bubbles: true}));
                    e.dispatchEvent(new Event('change', {bubbles: true}));
                    return true;
                }
                return false;
            }""",
            code,
        )
        if not filled:
            return False
        page.wait_for_timeout(500)
        for sel in (
            "form button[type=submit]",
            "button[type=submit]",
            "button:has-text('Inloggen')",
        ):
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=1500):
                    btn.click()
                    return True
            except Exception:
                continue
        return True  # field filled; DigiD may auto-submit on the last digit
    except Exception:
        return False


def _relay_poll(since_ts: float):
    """One poll of the phone-relayed DigiD code: (code, sent_ts) or None.
    Sync unconfigured/failed = None (the relay is optional)."""
    try:
        from jobfinder.sync.firestore import get_sync

        sync = get_sync()
        return sync.latest_digid_code(since_ts) if sync else None
    except Exception:
        return None


def _wait_for_login(page, timeout: int = 300, relay: bool = True, headless: bool = False):
    """Wait until we're past the DigiD login (up to `timeout` seconds).

    On the UWV login page ("Inloggen met DigiD") the DigiD button is clicked
    once automatically, so the saved DigiD session can carry through. The 2FA
    code is then either typed by the user in the window or — with `relay` —
    picked up from the phone: the Android app reads the DigiD SMS and publishes
    the code to the `digid_codes` Firestore collection, and this side polls it
    and types it into the page. A code already on the page (typed by hand, or
    by a previous poll) is never re-entered.
    """
    deadline = time.time() + timeout
    last = None
    clicked = False
    method_clicked = False
    creds_clicked = False
    relay_since = time.time()  # only codes arriving after the wait started
    relay_tried = set()  # codes already entered (or attempted), never twice
    relay_announced = False
    while time.time() < deadline:
        try:
            u = page.url
        except Exception:
            return  # browser closed
        if u != last:
            print(f"   at: {u}", flush=True)
            last = u
            if "inloggen" in u or "digid" in u.lower():
                relay_since = time.time()  # a fresh login page: fresh codes only
                relay_tried.clear()
        if "inloggen" not in u and "digid" not in u.lower():
            return
        if not clicked:
            try:
                btn = page.locator('button[data-ta-id="digid"]').first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    print("   Clicked 'Inloggen' (DigiD) — finish 2FA in the window…", flush=True)
                    clicked = True
                    page.wait_for_timeout(2000)
                    continue
            except Exception:
                pass
        # DigiD's method chooser ("Hoe wilt u inloggen?") offers the SMS option
        # as a LINK labelled "Met een sms-controle" — not a button, and hyphenated.
        # It must be picked before a code is sent; without this the SMS never goes
        # out and the relay never fires.
        if not method_clicked:
            try:
                link = page.get_by_role("link", name="Met een sms-controle").first
                if link.is_visible(timeout=1500):
                    link.click()
                    print("   Chose 'Met een sms-controle' — SMS on its way…", flush=True)
                    method_clicked = True
                    page.wait_for_timeout(2500)
            except Exception:
                pass
        # DigiD's credentials page (username + password) has its own "Inloggen"
        # button that actually sends the SMS code. The saved session usually
        # pre-fills it; headless runs can land here empty (DigiD does not carry
        # the prefill into a fresh headless context), so fill from the env when
        # the fields are blank — without this the SMS never goes out and the
        # relay never fires.
        if method_clicked and not creds_clicked:
            try:
                user_el = page.locator("#authentication_username")
                if user_el.count():
                    if not (user_el.input_value() or "").strip():
                        un = os.getenv("UWV_DIGID_USERNAME", "")
                        pw = os.getenv("UWV_DIGID_PASSWORD", "")
                        if un and pw:
                            user_el.fill(un)
                            page.locator("#authentication_password").fill(pw)
                            print("   Filled DigiD credentials from the env.", flush=True)
                        else:
                            print(
                                "   DigiD login needs your username/password — set "
                                "UWV_DIGID_USERNAME / UWV_DIGID_PASSWORD, or run "
                                "`/uwv login` once in a visible window.",
                                flush=True,
                            )
                btn = page.get_by_role("button", name="Inloggen").first
                if btn.is_visible(timeout=1500):
                    btn.click()
                    print("   Submitted DigiD credentials — code on its way…", flush=True)
                    creds_clicked = True
                    page.wait_for_timeout(3000)
            except Exception:
                pass
        # Phone relay: a code the phone saw in the DigiD SMS, typed for us.
        if relay and not relay_announced:
            if headless:
                print("   2FA: waiting for the phone relay to type the code…", flush=True)
            else:
                print(
                    "   2FA: type the code in the window, or the phone relay types it.",
                    flush=True,
                )
            relay_announced = True
        if relay and _digid_code_on_page(page) is None:
            got = _relay_poll(relay_since)
            # Only a code that arrived AFTER the SMS was requested counts: an
            # older relayed code belongs to a previous login and DigiD bounces
            # it back to the credentials page (which would loop until timeout).
            if got and got[0] not in relay_tried and got[1] >= relay_since:
                relay_tried.add(got[0])
                if _enter_digid_code(page, got[0]):
                    print("   2FA: entered the code relayed from the phone.", flush=True)
                    page.wait_for_timeout(2000)
                    continue
                print("   2FA: relayed code found but no field to type it in.", flush=True)
        try:
            page.wait_for_timeout(3000)
        except Exception:
            return


def _dismiss_banners(page):
    """Accept the cookie banner — it covers the page and blocks clicks."""
    for text in ("Accepteren", "Accept all", "Akkoord", "Toestaan"):
        try:
            btn = page.get_by_role("button", name=text).first
            if btn.is_visible(timeout=2000):
                btn.click()
                page.wait_for_timeout(1000)
                return
        except Exception:
            continue


def _handle_session_modals(page) -> bool:
    """Deal with UWV's session modals. Returns True when one was handled.

    "Sessie bijna verlopen" carries a *Sessie verlengen* button — click it to
    keep the session (no DigiD). "Sessie is verlopen" needs a fresh DigiD
    login; navigate to the task and let _wait_for_login drive that.
    """
    try:
        if _modal_open(page, "session-overlay"):
            page.click("#verleng")
            page.wait_for_timeout(1000)
            print("   Session warning — extended (Sessie verlengen).", flush=True)
            return True
        if _modal_open(page, "session-expired"):
            print("   Session expired — log in again in the window…", flush=True)
            page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=60000)
            _wait_for_login(page)
            return True
    except Exception:
        pass
    return False


def _modal_open(page, modal_id: str) -> bool:
    """True when a session modal is the active one (the `in` class, bootstrap)."""
    try:
        return page.evaluate(
            "id => { const m = document.getElementById(id); "
            "return !!m && m.className.includes('in'); }",
            modal_id,
        )
    except Exception:
        return False


def _dump_page(page, tag: str):
    """Debug aid: save the task page HTML + screenshot for inspection."""
    try:
        html = page.content()
        Path(PROJECT_ROOT / f".uwv_debug_{tag}.html").write_text(html, encoding="utf-8")
        page.screenshot(path=str(PROJECT_ROOT / f".uwv_debug_{tag}.png"), full_page=True)
        print(f"   dumped .uwv_debug_{tag}.html/.png", flush=True)
    except Exception as e:
        print(f"   dump failed: {e}", flush=True)


def _find_task_url(page) -> str | None:
    """The current sollicitatie task's URL, discovered from the "nog doen" list.

    UWV retires a task each period and mints a new one (new id), so the id is
    not stable. Returns the href of the "Uw sollicitatieactiviteiten doorgeven"
    task on the nog-doen list, or None."""
    try:
        if "/mijntaken/nog-doen" not in page.url:
            page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=60000)
        # The task cards render client-side; give them a moment (and wait for
        # the list itself) before scanning, or a fast run finds nothing.
        try:
            page.wait_for_selector("a[href*='/mijntaken/nog-doen/']", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        links = page.eval_on_selector_all(
            "a",
            "els => els.map(e => ({t: (e.innerText||'').replace(/\\s+/g,' ').trim(), h: e.href}))",
        )
        pat = re.compile(TASK_TITLE_RE, re.IGNORECASE)
        for link in links:
            if pat.search(link.get("t", "")) and "/mijntaken/nog-doen/" in link.get("h", ""):
                return link["h"]
    except Exception:
        pass
    return None


def _reveal_form(page) -> bool:
    """Click the task's "Extra sollicitatieactiviteit doorgeven" button — the
    form (#activiteit & co.) is not on the page until that button is pressed."""
    try:
        btn = page.locator('[data-ta-id="taak-detail__extra-sollicitatie-doorgeven"]').first
        if btn.is_visible(timeout=3000):
            btn.click()
            page.wait_for_timeout(1500)
            return True
    except Exception:
        pass
    return False


def _file_all(page, pending: list[dict], task_url: str) -> int:
    """Auto-file each pending job in the open form. Returns how many filed."""
    # UWV's session modals block the form: "bijna verlopen" has a verleng
    # button (click keeps the session); "is verlopen" needs a fresh DigiD.
    for attempt in range(6):
        _dismiss_banners(page)
        try:
            page.wait_for_selector("#activiteit", state="visible", timeout=3000)
            break
        except Exception:
            if _handle_session_modals(page):
                continue
            # Landed on the DigiD login page — drive it (click Inloggen, let
            # the user do 2FA), then return to the task.
            if "inloggen" in page.url or "digid" in page.url.lower():
                _wait_for_login(page)
                try:
                    page.goto(task_url, wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    return 0
                continue
            if _reveal_form(page):
                try:
                    page.wait_for_selector("#activiteit", state="visible", timeout=10000)
                    break
                except Exception:
                    pass
            if attempt >= 2:
                _dump_page(page, "form_missing")
                try:
                    heads = page.eval_on_selector_all(
                        "h1,h2,h3", "els => els.map(e => e.innerText.trim()).filter(Boolean)"
                    )
                    print(f"\n   Could not find the filing form on {page.url}")
                    if heads:
                        print("   Page says: " + " | ".join(heads[:5]))
                except Exception:
                    print(
                        "\n   Could not find the filing form — file manually, then run /uwv again."
                    )
                return 0
            print(f"   Form not visible (attempt {attempt + 1}) — re-navigating…", flush=True)
            try:
                page.goto(task_url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                return 0

    baseline = _activity_count(page)
    filed = 0
    for i, item in enumerate(pending, 1):
        _dismiss_banners(page)
        _handle_session_modals(page)  # the 15-min timer can fire mid-batch
        _reveal_form(page)  # after each submit the form collapses again
        title = (item.get("title") or "").strip()
        company = (item.get("company") or "").strip()
        if not company or company.lower() == "unknown":
            company = _company_from_url(item.get("url") or item.get("key") or "")
        date = _clamp_date_to_task(page, _date_dmy(item.get("ts", "")))
        print(f"\n   [{i}/{len(pending)}] {title} @ {company} ({date})")
        if not (title and company and date):
            print("   ⚠ missing data — skipping (file this one manually).")
            continue
        try:
            _fill_form(page, title, company, date)
            _submit_and_wait(page)
        except Exception as e:
            print(f"\n   ✗ {e}")
            print("   Skipping this one — the rest continue; re-run /uwv for leftovers.")
            continue
        # Verify the filing actually landed BEFORE marking it reported — a
        # submit that silently went nowhere (expired task, rejected date) must
        # not be marked, or the job is lost from every later run.
        count = _wait_for_count(page, (baseline or 0) + 1) if baseline is not None else None
        if baseline is not None and (count is None or count < baseline + 1):
            print(
                f"\n   ✗ activity list shows {count}, expected {(baseline or 0) + 1} — "
                "the submit did not land. NOT marking reported."
            )
            print("   Stopping — finish the rest manually, then run /uwv again.")
            break
        if baseline is not None:
            baseline = count
        mark_reported([item["key"]])
        filed += 1
        print("   ✓ filed")
    return filed


def run() -> int:
    """One reporting session: discover UWV's CURRENT sollicitatie task, select
    the unreported applications whose date falls in that task's Periode (UWV's
    real boundary — not a rolling week count), then — after you confirm — file
    them. Returns the number filed."""
    if not session_available():
        print(
            "\n   No UWV session yet — opening a browser to sign in with DigiD.\n"
            "   (Run `jobfinder --uwv` any time to re-login.)"
        )
        login()

    lock = PROFILE_DIR / "SingletonLock"
    if lock.exists():
        print(
            "   ✗ The UWV browser profile is in use by another session — "
            "try again when it's free."
        )
        return 0

    # Headless when no human interaction is expected: the phone relay (or an
    # already-saved DigiD session) drives 2FA, so the window — and the
    # interruption — is unnecessary. Force headed with UWV_HEADED=1 (first
    # login, or when the relay can't reach the page).
    headless = os.getenv("UWV_HEADED", "").lower() not in ("1", "true", "yes")
    sync_playwright = _require_playwright()
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=headless,
            viewport=None,
            ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=60000)
        _wait_for_login(page, headless=headless)
        # Discover the CURRENT sollicitatie task — UWV mints a new one (new id,
        # new Periode) each period, so never hardcode the id.
        task_url = _find_task_url(page)
        if not task_url:
            print(
                "\n   ✗ Could not find the sollicitatie task on the Mijn UWV task list.\n"
                "     (Is there an open 'Uw sollicitatieactiviteiten doorgeven' task?)"
            )
            try:
                ctx.close()
            except Exception:
                pass
            return 0
        page.goto(task_url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_selector("text=Periode", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        period = _task_period(page)
        if not period:
            print(f"\n   ✗ Could not read the task's Periode from {task_url}.")
            try:
                ctx.close()
            except Exception:
                pass
            return 0
        lo, hi = period
        print(f"   Task: {task_url}")
        print(f"   Periode: {lo} tot en met {hi}")

        # Select by UWV's actual boundary: unreported applications whose date
        # falls in this task's Periode (not a rolling week count).
        from jobfinder.ui.tui import load_decisions

        reported = set(_load_state().get("reported", []))
        pending = []
        for key, rec in load_decisions().items():
            if not isinstance(rec, dict) or rec.get("decision") != "applied":
                continue
            if key in reported:
                continue
            d = _date_dmy(rec.get("ts", ""))
            if not d:
                continue  # no parseable date — leave for manual handling
            iso = f"{d[6:10]}-{d[3:5]}-{d[0:2]}"
            if not (lo <= iso <= hi):
                continue
            pending.append(
                {
                    "key": key,
                    "company": rec.get("company", ""),
                    "title": rec.get("title", ""),
                    "ts": rec.get("ts", ""),
                }
            )
        try:
            from jobfinder.documents.cover_letter import load_jobs_from_csv

            by_key = {r.get("key", ""): r for r in load_jobs_from_csv() if r.get("key")}
            for item in pending:
                row = by_key.get(item["key"])
                if row:
                    item["url"] = row.get("url", "")
                    item["location"] = row.get("location", "")
        except Exception:
            pass
        pending.sort(key=lambda x: x.get("ts") or "")

        print_pending(pending)
        if not pending:
            print("   ✓ Nothing to file in this Periode.")
            try:
                ctx.close()
            except Exception:
                pass
            return 0

        try:
            confirm = input(f"\n   File these {len(pending)} with UWV now? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            confirm = "n"
        if confirm not in ("", "y", "yes"):
            print("   Aborted — nothing filed.")
            try:
                ctx.close()
            except Exception:
                pass
            return 0

        filed = _file_all(page, pending, task_url)
        try:
            ctx.close()
        except Exception:
            pass

    if filed:
        print(
            f"\n   ✓ Filed {filed} application(s) with UWV. Last report: "
            f"{_fmt_date(last_report_ts() or '')}"
        )
    else:
        print("\n   Nothing filed — run /uwv again when you're ready.")
    return filed


if __name__ == "__main__":
    login()
