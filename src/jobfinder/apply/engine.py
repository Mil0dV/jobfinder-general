"""Fill and submit a job application: the auto-apply engine.

One run, one job, one browser page. The order is deliberate:

1. **Resolve** the employer's real application page (`resolve.py`) and prove the page
   is up and has a form — *before* spending anything else on it.
2. **Documents** — the tailored resume PDF and the cover letter, generated once a form
   is known to exist. A queue of five general roles that costs a minute of LLM time per
   job must not burn five of them to discover that four pages never had a form.
3. **Extract** the form fields, in every frame, per step (`form.py`).
4. **Map** candidate data onto them (`mapping.py`): deterministic identity + consent
   overrides win over the fast-tier LLM verdicts.
5. **Refuse or submit.** A captcha, an unresolved *required* field, or a board we
   cannot read ends the run without touching the form. Filling is then stepped
   (multi-step wizards are the norm), a required field the page refused to hold stops
   the submit, and submission is only reported as applied when the page says so — an
   unconfirmed submit is `unknown`, never `applied`, because a wrong `applied` hides
   the job on every device and gets filed with UWV.

Everything a run decided lands in `applications/autoapply/<stamp>-<company>.md`
plus a screenshot, because the only way to iterate over a dozen ATS layouts is to
read what the machine actually did.
"""

import concurrent.futures
import datetime as _dt
import os
import re
import time
from urllib.parse import urlsplit

from jobfinder.apply import browser, mapping, providers, resolve, review
from jobfinder.apply.form import describe_fields, extract_fields
from jobfinder.config.paths import PROJECT_ROOT
from jobfinder.documents import resume_data

LOG_DIR = os.path.join(str(PROJECT_ROOT), "applications", "autoapply")

# Multi-step forms (Recruitee/Personio wizards) need fill → next → fill again.
_MAX_STEPS = 6
# A submit is only "applied" when the page proves it: a wrong `applied` hides the job
# from every deck on every device and gets it filed with UWV. So the wording has to
# say *our application* went *in* — `_confirmed` below scans line by line so a board's
# generic "Thank you for your interest in Acme!" cannot pass for a confirmation.
_SUCCESS_RES = (
    # "Your/Ihre/Uw application … went in" — the possessive is required, so a page that
    # merely says "Lebenslauf erhalten" or "we received your CV" cannot confirm.
    re.compile(
        r"\b(?:your|ihre|deine|eure|uw|jouw)\s+(?:application|bewerbung|sollicitatie|aanvraag)"
        r"\b.{0,30}?\b(?:submitted|received|sent|completed|complete|in\s+place|is\s+in"
        r"|eingegangen|erhalten|abgesandt|abgesendet|abgeschickt)",
        re.I,
    ),
    re.compile(r"\bwe have (?:received|submitted)\s+(?:your\s+)?application", re.I),
    re.compile(r"\bthank you for (?:your\s+)?(?:application|applying|submitting)\b", re.I),
    re.compile(r"\bthanks for (?:your\s+)?(?:application|applying)\b", re.I),
    # German boards drop the possessive: "Bewerbung wurde erfolgreich abgesendet"
    re.compile(
        r"\bvielen dank f[üu]r\s+(?:ihre|deine|eure)\s+(?:bewerbung|bewerbungseingang)"
        r"|\bbewerbung\s+(?:wurde|wird|ist|sind\s+)?(?:erfolgreich\s+)?"
        r"(?:abgeschickt|abgesendet|abgesandt|eingegangen|erhalten|abgeschlossen)"
        r"|\berfolgreich\s+(?:beworben|eingereicht)\b",
        re.I,
    ),
    re.compile(
        r"\bbedankt (?:voor|dat)\b|\b(?:uw|jouw)\s+(?:sollicitatie|aanvraag)\b"
        r".{0,20}?\b(?:ontvangen|binnen|verzonden)\b"
        r"|\bsollicitatie.{0,20}?\bontvangen\b",
        re.I,
    ),
    re.compile(
        r"\bapplication (?:has been |was |is )?submitted (?:successfully|now|complete)"
        r"|\bsuccessfully (?:submitted|applied)\b"
        # HiBob's confirmation page: a bare "Application submitted" headline.
        r"|^\s*application submitted\s*$",
        re.I | re.M,
    ),
)
# employer (a recruiter/agency intake form takes it "on behalf of" someone else).
_SUCCESS_DISQUALIFIERS = re.compile(
    r"\bpartner (?:compan|firm|network)|by (?:our|the) .{0,20}?(?:partner|agency|network)"
    r"|\binterest in\b|\bto our .{0,15}?(?:database|talent pool|network)\b|\brejected\b",
    re.I,
)
# A posting that can no longer take applications (expired between search and submit).
_FAILURE_RE = re.compile(
    r"(?:this |the )?job (?:is no longer|has been (?:filled|closed|removed)|is not accepting)"
    r"|position (?:closed|filled)|no longer accepting (?:new |further )?applications"
    r"|application(?:s)?\b(?:\s+period)?\b.{0,40}?\b(?:closed|expired|ended)\b"
    r"|(?:is|are) not accepting (?:new |further )?applications",
    re.I,
)

# A posting that has been taken down. Separate from `_FAILURE_RE` (a board that says the
# job is closed) because boards more often answer with their generic not-found page, and
# the answer differs: a closed posting is worth reporting to the candidate, a deleted one
# should leave every deck so the queue stops burning a browser session on it. Wording
# seen live on Workday: "The page you are looking for doesn't exist."
# Deliberately narrow — a bare "not found" would match Lever's "No location found"
# dropdown message and kill a form that is perfectly able to take the application.
_POSTING_GONE_RE = re.compile(
    r"(?:the |this )?(?:page|job|posting|listing|role|advert)(?: you (?:are|were) looking for)?"
    r"[^.\n]{0,25}?\b(?:doesn.t exist|does not exist|didn.t exist|did not exist|"
    r"no longer exists|is no longer available|has (?:been )?(?:removed|deleted|expired)|has moved)"
    r"|(?:page|job|posting|listing|vacancy|role)(?: you (?:are|were) looking for)?"
    r"[^.\n]{0,20}?(?:\bcannot be found\b|can.t be found|\bnot found\b)"
    r"|(?:job|posting|vacancy|advert|role) (?:was |is |has been )?not found"
    r"|(?:404|410)\s*(?:error|not found|page not found)"
    r"|(?:de |een )?(?:pagina|job|vacature|functie)[^.\n]{0,25}?"
    r"(?:bestaat niet|niet (?:gevonden|meer beschikbaar)|is verwijderd)"
    r"|(?:die |der |de )?(?:seite|stelle|jobanzeige|stellenangebot)[^.\n]{0,25}?"
    r"(?:existiert nicht|nicht (?:gefunden|mehr vorhanden|verfügbar)|wurde nicht gefunden)",
    re.I,
)
_NEXT_TEXT_RE = re.compile(
    r"^\s*(next|continue|weiter|volgende|suivant|go further|save and continue)\s*$", re.I
)
# Submit labels, in the languages the boards in jobs.csv actually serve (EN/DE/NL/FR).
# Anchored on the whole button text so "Next" can never match, with the harmless
# particles allowed on either side ("Jetzt bewerben", "Solliciteer nu", "Apply →").
_SUBMIT_TEXT_RE = re.compile(
    r"^\s*(?:jetzt|nun|nu|direct(?:ly)?|online|now|today|apply online)?"
    r"\s*(submit(?:\s+(?:my\s+|your\s+)?(?:application|now|form|my details))?"
    r"|apply(?:\s+(?:now|online|directly|today|for\s+(?:this|the|to)\s+(?:job|position|role)|to this job|here)?)?"
    r"|send\s+(?:my\s+|your\s+)?application|verzend(?:en)?|indien(?:en)?"
    r"|einreich(?:en)?|absend(?:en)?|reich(?:e|en)? .{0,20}ein"
    r"|bewerb(?:en|e|ung(?:\s+(?:abschicken|absenden|einreichen|jetzt abschicken))?)"
    r"|solliciteer|sollicite(?:r|ren|eren)|postule[rt]|postulez|je postule|s'inscrire"
    r"|start(?:\s+an)? ?application)\s*(?:jetzt|now|nu|online|directly|here)?"
    r"\s*(?:→|➜|>|»)?\s*$",
    re.I,
)
# Fields nobody may touch: SSO/account creation and captcha live here.
_NEVER_FILL_TYPES = {"password"}


MODES = ("review", "plan", "auto")


def apply_job(
    job: dict,
    mode: str = "review",
    headless: bool | None = None,
    extra_context: str = "",
    slow_mo: int = 0,
    identity: dict | None = None,
    verbose: bool = True,
    doc_workers: int = 2,
    reviewer=None,
    submit: bool | None = None,
    fresh: bool = False,
) -> dict:
    """Run auto-apply for one job dict. Returns a result record (never raises).

    ``mode``:

    * ``"review"`` (default) — plan the whole form, show it, and send only what the
      candidate approves, corrections included (`review.review`). The browser is shown:
      a human check raised on submit can then be ticked.
    * ``"plan"`` — the dry run: documents, the real form, every planned value logged;
      nothing typed, nothing pressed.
    * ``"auto"`` — send without asking, but only on a board that has earned it
      (`review.auto_send_blockers`); otherwise review when someone is at the keyboard,
      else stop as ``needs_review``.

    ``submit`` is the old switch: True = "auto", False = "plan". ``reviewer`` replaces
    the terminal review (tests). Documents already written for the job are reused;
    ``fresh`` writes them anew.
    """
    if submit is not None:
        mode = "auto" if submit else "plan"
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if headless is None:
        headless = mode != "review"
    started = time.time()
    ident = identity or mapping_identity()
    log = _RunLog(job)
    result = {
        "job": job,
        "status": "error",
        "reason": "",
        "mode": mode,
        "apply_url": job.get("url", ""),
        "provider": providers.detect(job.get("url", "")),
        "fields": [],
        "refusals": [],
        "log": "",
        "screenshots": [],
    }
    try:
        missing = identity_identity_missing(ident)
        if missing:
            return _finish(
                result,
                log,
                "needs_setup",
                f"apply_identity.json is missing {', '.join(missing)} — run: "
                "uv run python -m jobfinder.apply.identity",
            )
        # Lenient here on purpose: the queue pre-filters with the stricter
        # `is_supported_source`, while an explicit `--auto-apply <url>` target must be
        # attempted even on a board we have never seen.
        if not resolve.reachable_url(job):
            return _finish(
                result,
                log,
                "unsupported",
                f"no application page reachable from {job.get('url', '')[:60]}",
            )

        with browser.open_context(headless=headless, capture=True, slow_mo=slow_mo) as ctx:
            page = _watch_status(browser.new_page(ctx))
            found = resolve.resolve(page, job)
            result["apply_url"] = found["url"]
            result["provider"] = found.get("provider") or result["provider"]
            log.section("Application page")
            log.line(f"- via {found['via']}: {found['url']}")
            if found["status"] != "ready":
                return _finish(result, log, "unsupported", found["reason"])

            verdict, why = _apply_page_state(page, found, log)
            if verdict in ("gone", "closed"):
                result["screenshots"].append(_shot(page, log, "posting-" + verdict))
                # The posting is not coming back: record it the way the liveness scan
                # does, or every future run spends documents + a browser session on it.
                _record_offline(job)
                return _finish(result, log, "rejected", why + " — dropped from your decks")
            if verdict:
                return _finish(result, log, "unsupported", why)
            # Recorded only now: a derived apply URL can still be swapped for the
            # posting when our guess turned out to be wrong for that board.
            result["apply_url"] = found["url"]

            # The posting is live and we know whose page it is: start the tailored resume
            # and letter now, in the background, and do the browser work while they are
            # written — they take minutes, the form takes seconds. A run that then stops
            # early (blocked, no form) still waits for them: they are what a manual
            # application needs.
            job_for_docs = _employer_view(job, found, log)
            ident = {**ident, "_found_via": mapping.found_via(job)}
            docs_job = _background(
                _generate_documents, job_for_docs, extra_context, verbose, doc_workers, fresh
            )

            def stop(status: str, reason: str, shot: str = "") -> dict:
                if shot:
                    result["screenshots"].append(_shot(page, log, shot))
                if status != "rejected":
                    _collect_documents(docs_job, result, log, manual=True)
                return _finish(result, log, status, reason)

            gate = browser.detect_gate(page)
            if gate:
                return stop(
                    "blocked",
                    f"{gate}: this board requires a human (captcha / bot wall / login)",
                    gate,
                )

            if browser.dismiss_cookies(page):
                log.line("- declined the cookie banner")
            page = _watch_status(_reveal_form(page, result["provider"], log))
            browser.dismiss_cookies(page)  # a form opened in a new tab brings its own

            fields = _form_fields(page)
            if not fields:
                return stop("unsupported", "no fillable form on the page", "no-form")
            if _account_wall(fields):
                return stop(
                    "blocked",
                    "login: the page asks for an account password — a sign-in/sign-up "
                    "wall, not an application form",
                    "login",
                )
            # The open questions need the resume and the dossier, not the letter (the
            # letter box is filled from the letter itself, without the model), so they are
            # answered while the documents are still being written.
            answers_job = _background(_llm_answers, fields, job_for_docs, ident, extra_context)
            form_ready = time.time()

            docs = _collect_documents(docs_job, result, log)
            if time.time() - form_ready > 1:
                log.line(
                    f"- form ready {round(form_ready - started)} s in; documents "
                    f"{round(time.time() - started)} s in"
                )
            # Minutes have passed: a single-page app can have re-rendered the form. Plan
            # against what is on the page now, and re-map if it is not the same form.
            now = _form_fields(page)
            if not now:
                return stop("unsupported", "no fillable form on the page", "no-form")
            llm = _result_or_empty(answers_job)
            if _field_signature(now) != _field_signature(fields):
                log.line("- the form changed while the documents were written; re-mapped")
                llm = _llm_answers(now, job_for_docs, ident, extra_context, docs)
            plan = _complete_plan(now, ident, docs, llm, log, verbose)
            result["fields"] = plan["fields"]
            result["refusals"] = plan["unresolved"]
            if mode == "plan":
                if plan["unresolved"]:
                    result["screenshots"].append(_shot(page, log, "unresolved"))
                    return _finish(result, log, "needs_input", _gaps(plan))
                return _finish(
                    result,
                    log,
                    "planned",
                    f"dry run: {len(plan['actions'])} field(s) ready to fill — nothing sent",
                )

            provider = result["provider"] or "unknown"
            blockers = review.auto_send_blockers(plan, provider) if mode == "auto" else ["review"]
            if mode == "auto" and not blockers:
                log.line("- auto-send: this board has earned it, nothing left to a guess")
                review.record(job, provider, "auto", [], len(plan["fields"]))
            else:
                if reviewer is None and not _interactive():
                    result["screenshots"].append(_shot(page, log, "needs-review"))
                    if plan["unresolved"]:
                        return _finish(result, log, "needs_input", _gaps(plan))
                    why = "; ".join(b for b in blockers if b != "review")
                    return _finish(
                        result,
                        log,
                        "needs_review",
                        "planned, waiting for your review"
                        + (f" ({why})" if why else "")
                        + " — /autoapply or f on the card",
                    )
                if mode == "auto":
                    print("   Auto-send held back: " + "; ".join(blockers) + " — review it:")
                decision = (reviewer or review.review)(
                    plan, job, provider=provider, streak=review.clean_streak(provider)
                )
                review.record(
                    job,
                    provider,
                    "sent" if decision["send"] else "declined",
                    decision["corrections"],
                    len(plan["fields"]),
                )
                log.section("Review")
                for c in decision["corrections"]:
                    log.line(
                        f"- [{c['index']}] {c['label'][:80]}: {c['before'][:120]} → "
                        f"{c['after'][:120]} ({c['source']}"
                        + (", remembered" if c["remembered"] else "")
                        + ")"
                    )
                if not decision["send"]:
                    log.line("- not sent: the candidate's call")
                    return _finish(
                        result, log, "declined", "not sent — your call; documents are kept"
                    )
                log.line(f"- approved with {len(decision['corrections'])} correction(s)")
                answers = decision["answers"]
                plan = {**plan, "answers": answers, "actions": answers}
                plan["unresolved"] = mapping.unresolved_required(plan["fields"], answers)
                if decision["corrections"]:
                    log.section("Planned values (after review)")
                    log.line(mapping.summarize_answers(plan["fields"], answers, width=None))

            _fill_steps(page, plan, log)

            # Prove the page actually holds what we typed before pressing submit.
            blanks = _unfilled_required(page, plan)
            if blanks:
                result["refusals"] = blanks
                result["screenshots"].append(_shot(page, log, "unfilled"))
                log.section("Refusing to submit")
                for gap in blanks:
                    log.line(f"- [{gap['index']}] {gap['label']}: {gap['reason']}")
                return _finish(
                    result,
                    log,
                    "incomplete",
                    "required field(s) the page would not accept: "
                    + "; ".join(g["label"] for g in blanks[:4]),
                )

            submitted = _submit(page, log, wait_for_human=0 if headless else _HUMAN_CAPTCHA_WAIT_S)
            result["screenshots"].append(_shot(page, log, "after-submit"))
            if submitted == "applied":
                _record_applied(job, result)
                return _finish(result, log, "applied", "application submitted")
            if submitted == "rejected":
                # It expired while we were filling it. Nothing went in, so this is not
                # an application — drop it like the liveness scan would.
                _record_offline(job)
                return _finish(result, log, "rejected", "the posting closed mid-application")
            if submitted == "captcha":
                return _finish(
                    result,
                    log,
                    "blocked",
                    "captcha on submit: the board wants a human check, so nothing was "
                    "sent — run it with review (/autoapply, f on the card) and tick it",
                )
            if submitted == "unknown":
                return _finish(
                    result,
                    log,
                    "unknown",
                    "submitted but the page did not confirm — verify in your mail "
                    "before treating this as applied",
                )
            return _finish(result, log, submitted, "submit button not found")
    except KeyboardInterrupt:
        return _finish(result, log, "aborted", "interrupted")
    except Exception as e:  # a broken board must not take the batch with it
        return _finish(result, log, "error", f"{type(e).__name__}: {e}")
    finally:
        result["seconds"] = round(time.time() - started, 1)
        result["log"] = log.path
        if verbose:
            print(f"   🧾 run log: {log.path}")


# --- documents ------------------------------------------------------------------------


def _employer_view(job: dict, found: dict, log) -> dict:
    """The job as the employer's own posting describes it, for documents and answers.

    When the resolver swapped an aggregator listing for the employer's posting, the
    aggregator's copy is second-hand: Adzuna listed Deep Science Ventures' Berlin role as
    "Schweiz", and the letter written from it promised a move to Switzerland. The saved
    record is left alone (it is the job's identity everywhere); only what we write from
    is replaced.
    """
    if found.get("via") != "employer-board":
        return job
    view = dict(job)
    location = (found.get("posting_location") or "").strip()
    if location:
        view["location"] = location
    try:
        from jobfinder.documents.cover_letter import fetch_job_description

        desc = fetch_job_description(found.get("posting") or "") or ""
    except Exception:
        desc = ""
    if desc:
        view["_desc"] = desc
        view["url"] = found.get("posting") or view.get("url", "")
    log.line(
        f"- writing from the employer's posting ({location or 'location unknown'}"
        f"{', ' + str(len(desc)) + ' chars' if desc else ', aggregator text kept'})"
    )
    return view


def _existing_document(prefix: str, job: dict) -> str:
    """The already-written document for this job (PDF first, else the docx), or ''."""
    from jobfinder.documents.cover_letter import _OUTPUT_DIR, make_output_stem

    if not (job.get("company") and job.get("title")):
        return ""
    stem = make_output_stem(prefix, job["company"], job["title"])
    for ext in (".pdf", ".docx"):
        path = os.path.join(_OUTPUT_DIR, stem + ext)
        if os.path.exists(path):
            return path
    return ""


def _reusable_letter(path: str) -> bool:
    """A drunk draft (its morning-after pass leaves `[or: … / …]` alternatives in the
    text) is raw material for a hand rewrite, never something to send."""
    try:
        from jobfinder.documents.doc_text import extract_text

        return "[or:" not in (extract_text(path) or "")
    except Exception:
        return False


def _generate_documents(
    job: dict, extra_context: str, verbose: bool = True, workers: int = 2, fresh: bool = False
) -> dict:
    """Tailored resume + cover letter, uploaded by the form. Paths keyed by document kind.

    The two generators are independent, and the rig handles 8 requests in flight, so
    they run in parallel (`workers` threads) instead of costing each other's wait.

    A document already in applications/ for this job is reused, as the TUI's `a` does:
    the letter you read after the last run is the one that goes out, not a rewrite.
    `fresh` writes both anew; a note in `extra_context` rewrites the letter (that is what
    the note is for); a drunk draft is never reused.
    """
    from jobfinder.documents.cover_letter import fetch_job_description, generate_cover_letter
    from jobfinder.documents.resume_tailor import make_output_stem, tailor_resume

    url = job.get("url") or ""
    desc = job.get("_desc") or ""
    if not desc and url.startswith("http"):
        try:
            desc = fetch_job_description(url) or ""
        except Exception:
            desc = ""
    stem = None
    if job.get("company") and job.get("title"):
        stem = make_output_stem("Resume", job["company"], job["title"])

    def _do_resume():
        existing = "" if fresh else _existing_document("Resume", job)
        if existing:
            if verbose:
                print(f"   ✓ Resume already tailored: {os.path.basename(existing)} (reused)")
            return existing
        try:
            return tailor_resume(
                desc or job.get("snippet", ""),
                extra_context=extra_context,
                output_name=stem,
            )
        except Exception as e:
            if verbose:
                print(f"   Resume tailoring failed: {e}")
            return ""

    def _do_letter():
        existing = "" if fresh or extra_context.strip() else _existing_document("CL", job)
        if existing and _reusable_letter(existing):
            if verbose:
                print(f"   ✓ Cover letter already written: {os.path.basename(existing)} (reused)")
            return existing
        try:
            return generate_cover_letter(
                job, extra_context=extra_context, url=url if desc else "", description=desc
            )
        except Exception as e:
            if verbose:
                print(f"   Cover letter generation failed: {e}")
            return ""

    workers = max(1, min(workers, 2))
    if workers == 1:
        resume_path = _do_resume()
        letter_path = _do_letter()
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            fut_resume = ex.submit(_do_resume)
            fut_letter = ex.submit(_do_letter)
            resume_path = fut_resume.result()
            letter_path = fut_letter.result()

    docs = {"resume": resume_path, "cover_letter": letter_path}

    # Uploads want a real file; a tailored PDF plus its docx sibling cover both accepts.
    files = {}
    for kind, path in list(docs.items()):
        if not path:
            continue
        files[kind] = path
        docx = os.path.splitext(path)[0] + ".docx"
        if os.path.exists(docx):
            files[f"{kind}_docx"] = docx
    letter_text = ""
    if docs.get("cover_letter"):
        try:
            from jobfinder.documents.doc_text import extract_text

            letter_text = extract_text(docs["cover_letter"])
        except Exception:
            letter_text = ""
    docs["_files"] = files
    docs["_letter_text"] = letter_text
    return docs


# --- planning -------------------------------------------------------------------------


def _gaps(plan: dict) -> str:
    return "unanswered required field(s): " + "; ".join(u["label"] for u in plan["unresolved"][:4])


def _interactive() -> bool:
    """Is someone at the keyboard to review a plan?"""
    import sys

    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _account_wall(fields: list) -> bool:
    """A password box with hardly anything else and nothing to upload is a sign-in or
    sign-up wall (LinkedIn's "Join LinkedIn" for a jobs/view URL, Dec 2026), not an
    application — even an ATS that bundles account creation asks for far more."""
    if not any(f.get("type") == "password" for f in fields):
        return False
    others = [f for f in fields if f.get("type") not in ("password", "hidden")]
    return len(others) <= 3 and not any(f.get("type") == "file" for f in fields)


def _background(fn, *args) -> concurrent.futures.Future:
    """Run `fn` on a daemon thread and return its Future.

    Not a ThreadPoolExecutor: its workers are joined at interpreter exit, so a Ctrl+C
    during a run would hang until the documents had finished writing.
    """
    import threading

    future: concurrent.futures.Future = concurrent.futures.Future()

    def run():
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(fn(*args))
        except BaseException as e:  # surfaced to whoever waits on it
            future.set_exception(e)

    threading.Thread(target=run, daemon=True, name=f"apply-{fn.__name__}").start()
    return future


def _result_or_empty(future) -> dict:
    try:
        return future.result() or {}
    except Exception:
        return {}


def _collect_documents(future, result: dict, log, manual: bool = False) -> dict:
    """Wait for the background documents (once) and record them in the result and log.

    `manual`: the run is stopping before the form is filled — the documents are listed
    as what a hand-made application needs.
    """
    if "documents" in result:
        return result["documents"]
    try:
        docs = future.result()
    except Exception as e:
        log.line(f"- documents failed: {type(e).__name__}: {e}")
        docs = {"resume": "", "cover_letter": "", "_files": {}, "_letter_text": ""}
    result["documents"] = docs
    log.section("Documents" + (" (for applying by hand)" if manual else ""))
    for kind in ("resume", "cover_letter"):
        log.line(f"- {kind}: {docs.get(kind) or 'FAILED'}")
    return docs


def _form_fields(page) -> list:
    """The visible fields of the form as it stands."""
    from jobfinder.apply.form import visible_fields

    return [f for f in _all_fields(page) if visible_fields([f])]


def _field_signature(fields) -> list:
    return [(f.get("index"), f.get("label"), f.get("type")) for f in fields]


def _dossier(docs: dict | None = None) -> dict:
    docs = docs or {}
    return {
        "resume": resume_data.resume_as_text(),
        "cover_letter": docs.get("_letter_text", ""),
        "resume_files": docs.get("_files", {}),
    }


def _llm_answers(fields, job, ident, extra, docs: dict | None = None) -> dict:
    """The model's answers for the fields. Runs while the documents are written, so
    without `docs` the prompt says the letter is on its way and the letter box is not
    the model's to fill (`mapping.identity_overrides` puts the letter in it)."""
    prompt = mapping.build_answer_prompt(fields, job, ident, _dossier(docs), extra=extra)
    return mapping.parse_answer_map(mapping._map_json(prompt), fields)


def _complete_plan(fields, ident, docs, llm, log, verbose=True) -> dict:
    """Deterministic answers (uploads, the letter box, identity) over the model's, and
    what is still missing."""
    log.section("Fields found")
    log.line(describe_fields(fields))
    forced = mapping.identity_overrides(fields, ident, _dossier(docs))
    answers = mapping.merge_answers(llm or {}, forced)
    unresolved = mapping.unresolved_required(fields, answers)

    log.section("Planned values")
    log.line(mapping.summarize_answers(fields, answers, width=None))
    if unresolved:
        log.section("Refusing to submit")
        for u in unresolved:
            log.line(f"- [{u['index']}] {u['label']}: {u['reason'] or 'needs an answer'}")
    if verbose:
        print(mapping.summarize_answers(fields, answers))
    return {
        "fields": fields,
        "answers": answers,
        "actions": answers,
        "unresolved": unresolved,
        "forced": set(forced),
    }


def identity_identity_missing(ident: dict) -> list:
    from jobfinder.apply import identity

    return identity.missing_required(ident)


def mapping_identity() -> dict:
    from jobfinder.apply import identity

    return identity.load_identity()


# --- form interaction ------------------------------------------------------------------


def _apply_page_state(page, found: dict, log) -> tuple:
    """Open the resolved application page → (verdict, reason); verdict '' when it is up.

    `gone` (the posting was taken down) and `closed` (the board says it is filled) are
    separated from `error` (the page would not load) on purpose: the first two deserve a
    decision so the job leaves every deck, while a network hiccup or a bot wall must not
    quietly pass on a live posting. The reason is prose for the log; the verdict is what
    the code branches on.

    A derived apply URL (`providers.apply_url`) is held to a higher bar: a 404 there is
    evidence about *our guess*, not about the posting. So before any of it counts, the
    posting itself is re-opened — and when the posting is fine, `found["url"]` falls back
    to it and the run continues down the generic reveal path. (Ashby's real path is
    `/application`; an earlier `/__apply__` guess 404'd and, unchecked, recorded a live
    posting as deleted.)
    """
    url = found.get("url") or ""
    if not url:
        return "error", "no application page found"
    verdict, reason = _page_verdict(page, url)
    if verdict not in ("gone", "closed") or not found.get("derived"):
        return verdict, reason
    posting = found.get("posting") or ""
    if not posting or posting.rstrip("/") == url.rstrip("/"):
        return verdict, reason
    log.line(f"   ! derived apply URL says: {reason}; re-checking the posting itself")
    retry, retry_reason = _page_verdict(page, posting)
    if retry in ("gone", "closed"):
        return retry, retry_reason
    # The posting is alive: our URL was simply wrong for this board.
    found["url"] = posting
    found["derived"] = False
    log.line("   ↩ posting is live; continuing on the posting page")
    return "", ""


def _page_verdict(page, url: str) -> tuple:
    """Open `url` and read its state, once."""
    if page.url.split("?")[0] != url.split("?")[0]:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            return "error", f"application page did not load: {type(e).__name__}"
    browser.quiet(page, 2.0)
    gone = _posting_gone(page) or _http_gone(page)
    if gone:
        return "gone", gone
    if _FAILURE_RE.search(_page_text(page)):
        return "closed", "the board says this posting is closed"
    return "", ""


def _watch_status(page):
    """Start recording statuses on `page` (idempotent).

    Needed because `_reveal_form` can hand back a *different* page — a popup the board
    opened — which arrives unhooked, and `_http_gone` reads the status. The closure is
    built per page on purpose: a lambda that late-binds the engine's `page` variable
    would let one page report another's status after a rebind.
    """
    return browser.watch_status(page)


def _http_gone(page) -> str:
    """A definitive 404/410 on the application document. Same rule as the liveness scan
    (pipeline/verify.py): only these two codes end a posting — anything else (403, 405,
    429, 5xx) is a board refusing a bot and proves nothing."""
    try:
        status = getattr(page, "_jobfinder_status", None)
    except Exception:
        return ""
    if status in (404, 410):
        return f"the board answers {status} for this posting"
    return ""


def _posting_gone(page) -> str:
    """Does the page announce that this posting no longer exists?"""
    text = _page_text(page)
    hit = _POSTING_GONE_RE.search(text)
    if not hit:
        return ""
    line = next(
        (ln.strip() for ln in text.splitlines() if hit.group(0).lower() in ln.lower()),
        hit.group(0),
    )
    return f"the posting has been removed ({line[:80]})"


def _reveal_form(page, provider: str, log) -> object:
    """Click the board's Apply control when the form is not already on the page.

    Returns the page the form actually lives on — not always the one passed in: a
    board may open its application in a new tab, and continuing to read the old one
    means seeing no form at all (job-room.ch, seen live Dec 2026). The caller keeps
    its `page` variable in step.

    Every board reveals its form under a slightly different affordance (Greenhouse
    swaps in an inline form, Personio anchors #apply, HiBob puts it behind an
    "Application" tab, iCIMS links inside an iframe), so this is one click on the
    best-looking *visible* control plus a settle — not a per-provider state machine.

    Three things the first attempt got wrong, all learned from live pages:

    * **Visibility.** `query_selector` returns the first DOM match, and boards render a
      hidden 0×0 duplicate of their Apply link right beside the real one (job-room.ch);
      clicking that does nothing. Every candidate is therefore filtered on real size.
    * **Frames.** iCIMS renders the posting, Apply button included, inside an iframe, so
      a main-frame-only search cannot see it. Every frame gets searched.
    * **Popups.** `target="_blank"` hands the form to a new tab. The click succeeds and
      the run reports "no fillable form" unless the new page is adopted.
    """
    from jobfinder.apply.form import visible_fields

    if visible_fields(_all_fields(page)):
        return page
    selector = (
        providers.apply_button_selector(provider)
        or 'a:has-text("Apply"), button:has-text("Apply"), [role="tab"]:has-text("Application")'
    )
    context = getattr(page, "context", None)
    known = set(context.pages) if context else set()
    for sel in _selector_parts(selector):
        for handle in _visible_matches(page, sel):
            try:
                handle.click(timeout=5000)
            except Exception:
                continue  # re-rendered under us, or intercepted: try the next one
            browser.quiet(page, 2.0)
            live = page
            if context:
                fresh = [p for p in context.pages if p not in known]
                if fresh:
                    live = fresh[-1]
                    log.line(f"   ↪ the board opened its form in a new tab: {live.url[:70]}")
                    try:
                        live.bring_to_front()
                    except Exception:
                        pass
                    browser.quiet(live, 1.5)
            if visible_fields(_all_fields(live)):
                return live
    # Personio-style: the form is far down the page and only renders once scrolled.
    _scroll_all(page)
    return page


def _visible_matches(page, selector: str, limit: int = 6) -> list:
    """Clickable, actually-visible nodes for `selector`, across every frame."""
    out = []
    for frame in getattr(page, "frames", None) or [page]:
        try:
            nodes = frame.locator(selector).all()
        except Exception:
            continue
        for node in nodes[:limit]:
            try:
                if not node.is_visible():
                    continue
                box = node.bounding_box()
                if not box or box["width"] < 8 or box["height"] < 8:
                    continue  # a 0×0/hidden duplicate of the real control
            except Exception:
                continue  # detached by a re-render
            out.append(node)
    return out


def _selector_parts(selector: str) -> list:
    """Split a comma-separated CSS list into individually-safe queries.

    Playwright's `:has-text()` cannot live inside a comma-separated query, and the
    provider tables store several candidates in one string.
    """
    return [p.strip() for p in re.split(r",\s*(?![^[]*\])", selector) if p.strip()]


def _all_fields(page) -> list:
    """Fields from the main frame and every same-page iframe."""
    try:
        return extract_fields(page)
    except Exception:
        return []


def _fill_steps(page, plan: dict, log) -> bool:
    """Fill every answerable field, following wizard steps until nothing is left.

    Indices are assigned in DOM order by the extractor and the form re-renders after
    each step, so each pass re-reads the page and only fills what it has not tried.
    """
    answers = plan["answers"]
    tried = set()
    filled_any = False
    for _step in range(_MAX_STEPS):
        todo = [
            f for f in _all_fields(page) if f["index"] not in tried and _needs_action(f, answers)
        ]
        if todo:
            for field in todo:
                tried.add(field["index"])
                if _apply(page, field, answers[field["index"]], log):
                    filled_any = True
            continue
        if not _advance(page):
            break
    return filled_any


def _unfilled_required(page, plan: dict) -> list:
    """Required fields the plan said it would fill that the page still holds empty.

    A mapping can promise an answer for a field the board then refuses: Lever wipes a
    location the geocoder does not know, a `select` rejects a value it never offers, a
    dropzone refuses the file type. Submitting a required blank is how an application
    gets silently discarded — the board takes the POST, the candidate never hears again,
    while every deck on every device says the job is applied. An optional field the
    board would not take is the board's own business, so it is not a refusal.
    """
    gaps = []
    for field in plan["fields"]:
        if not field.get("required"):
            continue
        answer = plan["answers"].get(field["index"]) or {}
        kind = _readback_kind(field, answer.get("action"))
        if not kind or not field.get("selector"):
            continue
        try:
            filled = page.evaluate(_READBACK_JS, [field["selector"], kind])
        except Exception:
            continue  # unreadable (it lives in a frame): never a refusal on a guess
        if filled is False:
            gaps.append(
                {
                    "index": field["index"],
                    "label": field.get("label") or field.get("name") or f"field {field['index']}",
                    "reason": "planned to fill it, but the page holds it empty",
                    "question": "",
                }
            )
    return gaps


def _readback_kind(field: dict, action) -> str:
    """How to prove this field holds what we meant. `uncheck` expects emptiness, so
    there is nothing to prove; captcha and hidden fields are never verified."""
    if action == "file":
        return "file"
    if action not in ("fill", "check"):
        return ""
    if field.get("type") == "radio":
        return "radio"
    if action == "check":
        return "check"
    if field.get("type") == "contenteditable":
        return "editable"
    return "value"


_READBACK_JS = """([sel, kind]) => {
    const els = document.querySelectorAll(sel);
    if (!els.length) return null;              // gone from the DOM: not a refusal
    if (kind === 'radio') return Array.from(els).some(e => e.checked);
    const el = els[0];
    if (kind === 'check') return !!el.checked;
    if (kind === 'file') {
        if (el.files && el.files.length) return true;
        // A lazy upload control (HiBob's "Add file" button) holds the file on an
        // <input type=file> the board renders inside it after the click.
        const inner = el.querySelector && el.querySelector('input[type=file]');
        if (inner) return !!(inner.files && inner.files.length);
        const wrap = el.closest && el.closest('[class*=upload], form, section, div');
        if (wrap) {
            const any = wrap.querySelector('input[type=file]');
            if (any) return !!(any.files && any.files.length);
        }
        return null;  // no file input to judge: not a refusal on a guess
    }
    if (kind === 'editable') return (el.innerText || el.textContent || '').trim().length > 0;
    return el.value != null && String(el.value).trim() !== '';
}"""


def _needs_action(field: dict, answers: dict) -> bool:
    a = answers.get(field["index"])
    return bool(a) and a["action"] in ("fill", "check", "uncheck", "file")


def _apply(page, field: dict, answer: dict, log) -> bool:
    """Type/click one field. Failures are logged and skipped: a wrong value is worse
    than a missing one, and a missing required value surfaces as needs_input."""
    kind = answer["action"]
    sel = field.get("selector") or ""
    if field.get("type") in _NEVER_FILL_TYPES or field.get("is_captcha"):
        return False
    try:
        if kind == "file":
            return _upload(page, field, answer, log)
        if not sel:
            return False
        if kind == "check" or kind == "uncheck":
            state = kind == "check"
            if field["type"] == "radio":
                return _pick_radio(page, field, answer)
            handle = page.query_selector(sel)
            if not handle:
                return False
            if bool(handle.is_checked()) != state:
                # A hidden native input driven by a visible widget (Education First's
                # terms checkbox: `input-row__hidden-control`, Knockout-bound) ignores
                # set_checked and its own click — only a click on the visible label
                # flips it. Below-the-fold boxes also fail set_checked's viewport check.
                # Order: label click first (covers both), then scroll + set_checked,
                # then a plain click as the last resort.
                if _click_checkbox_label(page, sel, state):
                    return True
                try:
                    handle.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                try:
                    handle.set_checked(state, force=True)
                except Exception:
                    handle.click(timeout=3000)
            return True
        if field["type"] in ("select-one", "select-multiple"):
            return _select(page, field, answer)
        value = answer.get("value", "")
        if value == "":
            return False
        obj = page.query_selector(sel)
        if not obj:
            return False
        obj.click(timeout=3000)
        if field["type"] == "contenteditable":
            page.keyboard.type(value)
            return True
        obj.fill(value, timeout=6000)
        # Commit like a person leaving the field: a board that mediates the value
        # (Lever's location box) clears it on blur, and `fill()` alone never sees that.
        try:
            page.keyboard.press("Tab")
            page.wait_for_timeout(250)
        except Exception:
            pass
        committed = _committed_value(page, sel)
        if committed or committed is None:
            return True
        # The board wiped it: it is a search box whose real answer is one of its own
        # suggestions, so type it and pick.
        return _commit_typeahead(page, field, sel, value, log)
    except Exception as e:
        log.line(
            f"   ! [{field['index']}] {field['label'][:40]}: {type(e).__name__}: {str(e)[:70]}"
        )
        return False


# --- mediated text fields ------------------------------------------------------------

# A field whose value the board only accepts from a dropdown it renders itself:
# geocoded location boxes (Lever), city pickers, some "select your country" widgets.
# `fill()` writes the property but the page's own script clears it, so the engine has
# to type like a person and click the board's suggestion.
_TYPEAHEAD_OPTION_SEL = (
    '[role="listbox"] [role="option"]',
    '[role="listbox"] li',
    ".dropdown-results > *",  # Lever
    ".tt-suggestion",  # typeahead.js
    ".pac-item",  # Google Places
    '[class*="typeahead"] li',
    '[class*="autocomplete"] li',
    '[class*="suggestion"] li',
    '[class*="dropdown"] li',
)


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


def _committed_value(page, sel: str):
    """What the field holds after the value was committed.

    `None` = unreadable (treat as accepted rather than retype over it), `""` = the
    board cleared it, anything else = accepted. A board is free to *reformat* what we
    typed (`+31639765259` → `+31 6 3976 5259`, `zurich` → `Zürich`); only wiping it
    outright counts as a refusal, because re-typing over the board's own rewrite would
    put a worse value in.
    """
    try:
        handle = page.query_selector(sel)
        return _norm(handle.input_value() if handle else "")
    except Exception:
        return None


def _typeahead_candidates(value: str) -> list:
    """Queries to try, most complete first. A geocoder rejects a full
    "Zürich, Switzerland" but answers "Zürich", so the string is shortened."""
    head = value.split(",")[0].strip() or value.strip()
    words = head.split()
    out, seen = [], set()
    for probe in [value.strip(), head, " ".join(words[:2]), words[0] if words else ""]:
        probe = probe.strip()
        if probe and _norm(probe) not in seen:
            seen.add(_norm(probe))
            out.append(probe)
    return out


def _visible_option(page, wanted: str):
    """The board's own suggestion for `wanted`, best match first."""
    best, best_score = None, -1
    for group in _TYPEAHEAD_OPTION_SEL:
        try:
            nodes = page.locator(group).all()
        except Exception:
            continue
        for node in nodes[:30]:
            try:
                if not node.is_visible():
                    continue
                label = _norm(node.inner_text(timeout=1500))
            except Exception:
                continue  # the list re-renders under us: stale is expected
            if not label or len(label) > 120:
                continue
            score = (
                3
                if label == _norm(wanted)
                else (2 if _norm(wanted) in label else (1 if label in _norm(wanted) else 0))
            )
            if score > best_score:
                best, best_score = node, score
        if best_score >= 3:
            return best
    return best if best_score > 0 else None


def _commit_typeahead(page, field: dict, sel: str, value: str, log) -> bool:
    """Fill a board-mediated field the way a person does: type, wait for the board's
    own suggestion, click it. A field left empty after that is reported as unfilled —
    silently submitting an empty location is worse than a logged gap."""
    for probe in _typeahead_candidates(value):
        try:
            handle = page.query_selector(sel)
            if not handle:
                return False
            handle.click(timeout=3000)
            handle.fill("")
            page.keyboard.type(probe, delay=70)
        except Exception:
            return False
        option = None
        for _poll in range(6):  # the suggestion list arrives over XHR
            page.wait_for_timeout(500)
            option = _visible_option(page, probe)
            if option:
                break
        if option:
            try:
                option.click(timeout=3000)
            except Exception:
                pass  # re-rendered mid-click: the value may still have committed
            browser.quiet(page, 0.6)
            if _committed_value(page, sel):
                log.line(
                    f"   ✓ [{field['index']}] {field['label'][:30]}: chose the board's suggestion"
                )
                return True
        # Nothing to pick: leave the field the way we found it, then try a shorter
        # query (a geocoder rejects "Zürich, Switzerland" but answers "Zürich").
        try:
            page.keyboard.press("Tab")
            page.wait_for_timeout(400)
            if _committed_value(page, sel):
                return True
        except Exception:
            pass
    try:  # never leave a half-typed query in a field we are reporting as unfilled
        handle = page.query_selector(sel)
        if handle and not _committed_value(page, sel):
            handle.fill("")
    except Exception:
        pass
    log.line(f"   ! [{field['index']}] {field['label'][:30]}: no suggestion to choose")
    return False


def _click_checkbox_label(page, sel: str, want: bool) -> bool | None:
    """Toggle a checkbox by clicking its visible label; True when the state now matches.

    Covers the shapes set_checked cannot touch: a box below the fold (its viewport
    check fails) and a hidden native input driven by a visible widget (Education
    First's terms checkbox — the input ignores its own click, only the label flips
    it). Returns None when there is no clickable label, so the caller can fall back.
    """
    try:
        return page.evaluate(
            """([sel, want]) => {
                const el = document.querySelector(sel);
                if (!el || el.type !== 'checkbox') return null;
                if (el.checked === want) return true;
                let label = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
                if (!label && el.labels && el.labels.length) label = el.labels[0];
                if (!label) return null;
                label.click();
                return el.checked === want;
            }""",
            [sel, want],
        )
    except Exception:
        return None


def _pick_radio(page, field: dict, answer: dict) -> bool:
    """Click the matching radio in a collapsed group (label match on the stored options)."""
    wanted = (answer.get("value") or (answer.get("options") or [""])[0]).strip().lower()
    options = field.get("options") or []
    base = field.get("selector") or ""
    for i, opt in enumerate(options):
        label = str(opt.get("label") or opt.get("value") or "").strip()
        if wanted and wanted in label.lower():
            try:
                if page.evaluate(
                    """([sel, i]) => {
                        const els = document.querySelectorAll(sel);
                        if (!els[i]) return false;
                        els[i].click();
                        els[i].dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                    }""",
                    [base, i],
                ):
                    return True
            except Exception:
                return False
    return False


def _select(page, field: dict, answer: dict) -> bool:
    wanted = [str(o).strip() for o in (answer.get("options") or []) if str(o).strip()]
    if not wanted and answer.get("value"):
        wanted = [answer["value"].strip()]
    if not wanted:
        return False
    obj = page.query_selector(field["selector"])
    if not obj:
        return False
    options = field.get("options") or []
    labels = [str(o.get("label") or "").strip() for o in options]
    values = [str(o.get("value") or "").strip() for o in options]
    for want in wanted:
        low = want.lower()
        for i, label in enumerate(labels):
            if (
                label.lower() == low
                or (low and low in label.lower())
                or (i < len(values) and values[i].lower() == low)
            ):
                try:
                    obj.select_option(index=i)
                    return True
                except Exception:
                    try:
                        obj.select_option(label=label)
                        return True
                    except Exception:
                        continue
    return False


def _upload(page, field: dict, answer: dict, log) -> bool:
    """Set the CV/letter file, honouring the field's accepted formats."""
    files = answer.get("files") or {}
    path = _pick_upload(field, files, answer.get("document") or "resume")
    if not path and answer.get("value"):
        # mapping may have resolved a concrete path itself (identity.documents);
        # honour it when it satisfies the field's accept list.
        candidate = answer["value"]
        if os.path.exists(candidate) and _accepts(field.get("file_accept") or "", candidate):
            path = candidate
    if not path:
        log.line(f"   ! [{field['index']}] {field['label'][:40]}: no upload file available")
        return False
    try:
        obj = page.query_selector(field["selector"])
        if not obj:
            log.line(f"   ! [{field['index']}] {field['label'][:40]}: upload input not reachable")
            return False
        if field.get("lazy_upload"):
            # The board renders its <input type=file> only after the control is
            # clicked (HiBob's "Add file" opens an Uppy modal). Click, then:
            # a file chooser if one opens, else the modal's own file input.
            obj.click(timeout=5000)
            browser.quiet(page, 1.2)
            try:
                with page.expect_file_chooser(timeout=4000) as fc:
                    # Some boards open the chooser only on a second click of the
                    # modal's "upload from computer" affordance.
                    up = page.query_selector("text=/upload from (computer|device|your computer)/i")
                    if up:
                        up.click(timeout=3000)
                fc.value.set_files(path)
                browser.quiet(page, 1.5)
                _close_upload_modal(page)
                return True
            except Exception:
                pass
            modal_input = page.query_selector("input[type=file]")
            if modal_input:
                modal_input.set_input_files(path, timeout=20000)
                browser.quiet(page, 2.0)
                _close_upload_modal(page)
                return True
            log.line(
                f"   ! [{field['index']}] {field['label'][:40]}: no file chooser or input appeared"
            )
            return False
        obj.set_input_files(path, timeout=20000)
        browser.quiet(page, 1.5)
        return True
    except Exception as e:
        log.line(
            f"   ! [{field['index']}] {field['label'][:40]}: upload failed: {type(e).__name__}: {str(e)[:60]}"
        )
        return False


def _close_upload_modal(page) -> None:
    """Dismiss an upload modal after the file landed (HiBob's Uppy "Done" button).

    The modal stays open over the form after a successful upload, and its backdrop
    blocks the Apply button — the submit click then times out. Best-effort: a modal
    that is not there, or has no Done/Close/Save control, is not an error.
    """
    for sel in (
        "button:has-text('Done')",
        "button:has-text('Close')",
        "button:has-text('Save')",
        "[aria-label='Close']",
        "[aria-label='Close dialog']",
    ):
        try:
            node = page.query_selector(sel)
            if node and node.is_visible():
                node.click(timeout=3000)
                browser.quiet(page, 1.0)
                return
        except Exception:
            continue


def _pick_upload(field: dict, files: dict, kind: str) -> str:
    """The upload file for this field: right document, an accepted format."""
    accept = (field.get("file_accept") or "").lower()
    order = [kind, "resume"] if kind != "resume" else ["resume"]
    for key in order:
        for suffix in ("", "_docx"):
            path = files.get(f"{key}{suffix}") or ""
            if path and _accepts(accept, path):
                return path
    for key in (*order, "cover_letter"):
        path = files.get(key) or ""
        if path:
            return path
    return ""


def _accepts(accept: str, path: str) -> bool:
    if not accept:
        return True
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    mimes = {
        "pdf": "application/pdf",
        "doc": "application/msword",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml",
    }
    for token in accept.split(","):
        token = token.strip().lower()
        if not token:
            continue
        if token.startswith(".") and token == f".{ext}":
            return True
        if token.endswith("/*") and mimes.get(ext, "").startswith(token[:-1]):
            return True
        if token == mimes.get(ext, ""):
            return True
    return False


def _advance(page) -> bool:
    """Click a wizard's Next/Continue if one is visible."""
    try:
        nodes = page.query_selector_all("button, a, input[type=button], input[type=submit]")
    except Exception:
        return False
    for node in nodes:
        try:
            text = (node.inner_text() or node.get_attribute("value") or "").strip()
            if not text or not _NEXT_TEXT_RE.search(text) or not node.is_visible():
                continue
            node.click(timeout=5000)
        except Exception:
            continue
        browser.quiet(page, 1.8)
        return True
    return False


def _confirmed(text: str) -> bool:
    """Does the page, read line by line, say OUR application went IN?

    Whole-page matching would let a board's boilerplate pass: the ATS acknowledgement
    that also says "thank you for your interest in Acme" or "application received by
    our partner company" is not proof anything reached the employer. So each line is
    judged alone, and a line that is disqualified anywhere in itself never confirms.
    """
    for line in text.splitlines():
        line = line.strip()
        if not line or len(line) > 300:
            continue
        if _SUCCESS_DISQUALIFIERS.search(line):
            continue
        if any(rx.search(line) for rx in _SUCCESS_RES):
            return True
    return False


# Seconds to wait for a confirmation after submit, before judging the page.
_CONFIRM_WAIT_S = 20
# How long a headed run waits for the candidate to clear a captcha raised by submit.
_HUMAN_CAPTCHA_WAIT_S = 300


def _submit(page, log, wait_for_human: int = 0) -> str:
    """Press submit and read the page's verdict.

    'applied' | 'rejected' | 'captcha' | 'unknown' | 'missing'. Some boards raise their
    captcha only *on* submit (Workable: a Cloudflare "Verify you are human" box under a
    button stuck on "Submitting…", Dec 2026), after every gate check has passed. Nothing
    went in then, so it is reported as 'captcha', never as an unconfirmed send. A headed
    run (`wait_for_human` seconds) leaves the box to the candidate — clicking a human
    check on their behalf is exactly what it exists to stop — and reads the
    confirmation once they have.
    """
    before = page.url
    button = _submit_button(page)
    if not button:
        return "missing"
    try:
        button.click(timeout=8000)
    except Exception as e:
        log.line(f"   ! submit click failed: {type(e).__name__}: {str(e)[:70]}")
        return "missing"
    browser.quiet(page, 3.0)
    for _ in range(_CONFIRM_WAIT_S):  # Greenhouse/Workday post via XHR; it lags
        text = _page_text(page)
        if _confirmed(text):
            log.line("   ✓ page confirms the application was submitted")
            return "applied"
        if _FAILURE_RE.search(text) or _POSTING_GONE_RE.search(text):
            log.line("   ✗ page says the posting is closed")
            return "rejected"
        page.wait_for_timeout(1000)
    if browser._visible_captcha(page):
        if not wait_for_human:
            log.line("   ✋ the board raised a captcha on submit — nothing was sent")
            return "captcha"
        log.line("   ✋ captcha on submit — waiting for the candidate to clear it")
        print(
            "\n   ✋ The board wants a human check: tick the box in the browser window "
            f"(waiting up to {wait_for_human // 60} min)…"
        )
        for _ in range(wait_for_human):
            text = _page_text(page)
            if _confirmed(text):
                log.line("   ✓ page confirms the application was submitted")
                return "applied"
            if _FAILURE_RE.search(text) or _POSTING_GONE_RE.search(text):
                return "rejected"
            page.wait_for_timeout(1000)
        if browser._visible_captcha(page):
            log.line("   ✋ captcha still unsolved — nothing was sent")
            return "captcha"
    log.line(f"   ? no confirmation text; url {before[:50]} -> {page.url[:50]}")
    return "unknown"


def _submit_button(page):
    for sel in ("button[type=submit]", "input[type=submit]", "button", "a"):
        try:
            for node in page.query_selector_all(sel):
                try:
                    text = (node.inner_text() or node.get_attribute("value") or "").strip()
                except Exception:
                    continue
                if not text or not _SUBMIT_TEXT_RE.search(text):
                    continue
                if _NEXT_TEXT_RE.search(text):
                    continue
                try:
                    if node.is_visible() and node.is_enabled():
                        return node
                except Exception:
                    continue
        except Exception:
            continue
    return None


def _page_text(page) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''")[:20000]
    except Exception:
        return ""


def _scroll_all(page):
    try:
        page.evaluate(
            """async () => {
                const step = 800;
                for (let y = 0; y < document.body.scrollHeight; y += step) {
                    window.scrollTo(0, y);
                    await new Promise(r => setTimeout(r, 60));
                }
                window.scrollTo(0, 0);
            }"""
        )
    except Exception:
        pass


# --- outcome ---------------------------------------------------------------------------


def _record_applied(job: dict, result: dict) -> None:
    """Write the same `applied` decision the shell's /applied and the TUI swipe write,
    so the job disappears from every deck and shows up in the UWV report."""
    from jobfinder.sync.firestore import norm_key
    from jobfinder.ui.tui import _push_decision, job_key, load_decisions, save_decisions

    key = job_key(job) or norm_key(job.get("url", ""), job.get("company", ""), job.get("title", ""))
    record = {
        "decision": "applied",
        "title": job.get("title", ""),
        "company": job.get("company", ""),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "auto",
        "provider": result.get("provider", ""),
    }
    decisions = load_decisions()
    decisions[key] = record
    save_decisions(decisions)
    _push_decision(key, record)


def _record_offline(job: dict) -> None:
    """Record the posting as gone, exactly as the startup liveness scan does
    (ui.tui.drop_offline_saved): a synced `no` with reason `offline`, so it vanishes
    from every deck on every device. Never over an `applied`.

    Without this, a deleted posting stays queued and burns a browser session, a resume
    and a cover letter on it every single run.
    """
    from jobfinder.sync.firestore import norm_key
    from jobfinder.ui.tui import _push_decision, job_key, load_decisions, save_decisions

    key = job_key(job) or norm_key(job.get("url", ""), job.get("company", ""), job.get("title", ""))
    decisions = load_decisions()
    if decisions.get(key, {}).get("decision") == "applied":
        return
    record = {
        "decision": "no",
        "reason": "offline",
        "title": job.get("title", ""),
        "company": job.get("company", ""),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    decisions[key] = record
    save_decisions(decisions)
    _push_decision(key, record)


_STATUS_ICON = {
    "applied": "✅",
    "planned": "📝",
    "needs_review": "👀",
    "declined": "🙅",
    "needs_input": "✋",
    "incomplete": "🛑",
    "unsupported": "🚫",
    "blocked": "🤖",
    "unknown": "❓",
    "needs_setup": "⚙️",
    "rejected": "🚪",
    "aborted": "⏹",
    "error": "💥",
}


def report(result: dict) -> None:
    """One-line-per-job summary; batch callers print these as they go."""
    job = result["job"]
    icon = _STATUS_ICON.get(result["status"], "•")
    name = f"{job.get('title', '?')} — {job.get('company', '?')}"
    print(f"\n{icon} {result['status'].upper()}: {name}")
    if result.get("reason"):
        print(f"      {result['reason']}")
    for ref in result.get("refusals", [])[:6]:
        print(f"      ✋ {ref['label']}: {ref['question'] or ref['reason'] or 'needs an answer'}")


def _finish(result, log, status, reason) -> dict:
    result["status"] = status
    result["reason"] = reason
    log.section("Outcome")
    log.line(f"{status}: {reason}")
    log.close()
    return result


def _shot(page, log, tag: str) -> str:
    return browser.screenshot(page, log.path.rsplit(".", 1)[0] + f"-{tag}.png")


class _RunLog:
    """Markdown evidence trail: everything the run saw and decided."""

    def __init__(self, job: dict):
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        company = re.sub(r"[^\w.-]+", "-", str(job.get("company") or "job"))[:40].strip("-")
        base = f"{stamp}-{company}"
        self.path = os.path.join(LOG_DIR, f"{base}.md")
        self._f = open(self.path, "w", encoding="utf-8")
        host = urlsplit(job.get("url", "")).netloc
        self._f.write(
            f"# Auto-apply: {job.get('title', '?')} @ {job.get('company', '?')}\n\n"
            f"- saved URL: {job.get('url', '')} ({host})\n"
            f"- source: {job.get('source', '')}  ·  posted {job.get('posted_date', '?')}\n"
            f"- scores: fit {job.get('fit_score', '?')} / startup {job.get('startup_score', '?')} "
            f"/ climate {job.get('climate_score', '?')}\n"
        )

    def section(self, title: str):
        self._f.write(f"\n## {title}\n\n")

    def line(self, text: str):
        self._f.write(str(text).rstrip() + "\n")

    def close(self):
        try:
            self._f.close()
        except Exception:
            pass
