"""Tests for the auto-apply plumbing: URL arithmetic, refusal rules, queue selection.

Auto-apply's decisions are "press this button, never that one" and "this page proved
the application went in, that one did not", so these cover the matchers and selectors
that decide it — against the URL shapes and wording that actually appear in jobs.csv.
No browser, no network, no LLM.
"""

import json
from pathlib import Path

import pytest

import jobfinder.apply.batch as batch
import jobfinder.apply.browser as browser
import jobfinder.apply.engine as engine
import jobfinder.apply.form as form
import jobfinder.apply.mapping as mapping
import jobfinder.apply.providers as providers
import jobfinder.apply.resolve as resolve

FIXTURES = Path(__file__).resolve().parent / "fixtures"
needs_browser = pytest.mark.skipif(
    not browser.session_available(), reason="playwright + chromium missing"
)


class _NullLog:
    def line(self, text):
        pass

    def section(self, title):
        pass


class _NoPage:
    """Any DOM access is a test failure: these fields must never be touched."""

    def query_selector(self, sel):  # pragma: no cover - must not be reached
        raise AssertionError(f"engine must not touch {sel!r}")

    def wait_for_timeout(self, ms):  # pragma: no cover
        raise AssertionError("engine must not wait on a field it may not fill")


# --- board recognition and apply URLs ---------------------------------------------


@pytest.mark.parametrize(
    "url,provider",
    [
        ("https://job-boards.greenhouse.io/acme/jobs/123", "greenhouse"),
        ("https://job-boards.eu.greenhouse.io/acme/jobs/123", "greenhouse"),
        ("https://boards.greenhouse.io/embed/job_app?for=acme&token=x", "greenhouse"),
        # both Lever shapes occur in jobs.csv: the aggregator listing and the
        # employer's own board, which is where an aggregator click-through lands
        ("https://jobs.lever.co/jobgether/9f2b", "lever"),
        ("https://overstory.lever.co/senior-engineer", "lever"),
        ("https://jobs.ashbyhq.com/acme/6c1d2e", "ashby"),
        ("https://1komma5grad.jobs.personio.de/job/2654539", "personio"),
        ("https://greenflux.recruitee.com/o/role", "recruitee"),
        ("https://jobs.smartrecruiters.com/Overstory/6cf", "smartrecruiters"),
        ("https://apply.workable.com/acme/j/ABC/", "workable"),
        ("https://hitachi.wd1.myworkdayjobs.com/en-US/careers/job/1", "workday"),
        ("https://careers-acme.icims.com/jobs/1/role/job", "icims"),
        ("https://app.jobvite.com/CompanyJobs/Job.aspx?c=1&j=2", "jobvite"),
        ("https://acme.bamboohr.com/careers/5", "bamboo"),
        ("https://acme.teamtailor.com/jobs/1", "teamtailor"),
        # an aggregator is not a board: it has to be escaped first
        ("https://www.adzuna.ch/details/5898912000", ""),
        ("https://jobs.example.com/apply", ""),
        ("", ""),
    ],
)
def test_provider_recognition(url, provider):
    assert providers.detect(url) == provider


def test_apply_url_derives_only_where_the_form_lives_elsewhere():
    assert providers.apply_url("https://acme.lever.co/role") == "https://acme.lever.co/role/apply"
    # Ashby's form is at <posting>/application — verified on a live posting, Dec 2026.
    # `/__apply__` answers 404, and deriving it once recorded a live job as deleted.
    assert (
        providers.apply_url("https://jobs.ashbyhq.com/acme/abc")
        == "https://jobs.ashbyhq.com/acme/abc/application"
    )
    # HiBob keeps the form behind an "Application" tab that rewrites the URL to /apply
    assert providers.apply_url("https://acme.careers.hibob.com/jobs/1") == (
        "https://acme.careers.hibob.com/jobs/1/apply"
    )
    # jobvite swaps the script name and keeps the query — the job id lives there
    assert providers.apply_url("https://app.jobvite.com/C/Job.aspx?c=1&j=2") == (
        "https://app.jobvite.com/C/ApplyJob.aspx?c=1&j=2"
    )
    # the rest show the form on the posting page itself
    assert providers.apply_url("https://jobs.personio.de/job/1") == "https://jobs.personio.de/job/1"


def test_workable_form_lives_at_apply_including_from_the_short_link():
    # the posting page hides the form behind a tab under a cookie modal; /apply/ is the form
    assert providers.apply_url("https://apply.workable.com/j/CB73BC1CCB") == (
        "https://apply.workable.com/j/CB73BC1CCB/apply/"
    )
    assert providers.apply_url("https://apply.workable.com/dsv/j/CB73BC1CCB/apply/") == (
        "https://apply.workable.com/dsv/j/CB73BC1CCB/apply/"
    )


def test_apply_url_is_idempotent_and_strips_stale_trackers():
    """Boards key the application session on query params, so feeding a tracking URL
    back in — or re-deriving an already-derived URL — must still land on the form."""
    assert providers.apply_url("https://acme.lever.co/role/apply") == (
        "https://acme.lever.co/role/apply"
    )
    assert providers.apply_url("https://acme.lever.co/role?utm_source=adzuna&lever-sc=x") == (
        "https://acme.lever.co/role/apply"
    )
    # gh_src is Greenhouse's own source tag; a stale one 404s the job
    assert providers.apply_url("https://x.greenhouse.io/j/1?gh_src=abc&utm_medium=api") == (
        "https://x.greenhouse.io/j/1"
    )
    assert providers.apply_url("https://x.example/j/1?keep=me") == "https://x.example/j/1?keep=me"


def test_every_known_provider_can_reveal_its_form():
    """`_reveal_form` falls back to a generic "Apply" click, but a board we know about
    should not need the fallback — and its selectors must be splittable (see
    `_selector_parts`), since Playwright rejects `:has-text()` in a comma list."""
    for provider in providers.known_providers():
        selector = providers.apply_button_selector(provider)
        assert selector, f"{provider}: no way to reveal the form"
        assert engine._selector_parts(selector), f"{provider}: empty selector list"


# --- reachability ------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,source",
    [
        ("https://www.adzuna.ch/details/1", "adzuna"),
        ("https://www.adzuna.nl/details/1", "adzuna"),
        ("https://www.arbeitnow.com/jobs/company/role/1", "arbeitnow"),
        ("https://www.arbeitnow.ch/jobs/company/role/1", "arbeitnow"),
        ("https://remoteok.com/remote-jobs/1", "remoteok"),
        ("https://jobs.lever.co/x/y", ""),
        ("https://careers.example.com/jobs/1", ""),
    ],
)
def test_aggregator_recognition(url, source):
    assert resolve.aggregator_of(url) == source


def test_queue_reachability_only_admits_pages_it_knows_how_to_leave():
    """A queue must not browse a hundred posting pages to discover that most have no
    form, so an unknown employer domain is excluded up front even though `resolve()`
    would open it for an explicitly named target."""
    assert resolve.is_supported_source({"url": "https://www.adzuna.ch/details/1"}) is True
    assert resolve.is_supported_source({"url": "https://x.greenhouse.io/j/1"}) is True
    assert resolve.is_supported_source({"url": "https://boards.example.com/j/1"}) is False
    for url in ("", "mailto:jobs@example.com", "javascript:void(0)", "/jobs/1"):
        assert resolve.is_supported_source({"url": url}) is False


def test_arbeitnow_is_not_queued_because_it_never_links_to_a_form():
    """The one source that is an aggregator in name only: it re-hosts the posting and
    links nothing but the company homepage (5 of 5 saved general roles, Dec 2026), so
    queueing it only spends a browser session to re-derive `unsupported`. An explicit
    target still goes through, which is what `reachable_url` is for."""
    for url in ("https://www.arbeitnow.com/jobs/company/role/1", "https://arbeitnow.ch/jobs/x/2"):
        assert resolve.is_supported_source({"url": url}) is False
        assert resolve.reachable_url({"url": url}) is True
        assert resolve.aggregator_of(url) == "arbeitnow"


def test_explicit_targets_are_attempted_on_any_web_page():
    """`--auto-apply <url>` says "try this one", so only a job with no openable page is
    refused; an unfamiliar employer site gets the generic treatment."""
    assert resolve.reachable_url({"url": "https://boards.example.com/j/1"}) is True
    assert resolve.reachable_url({"url": "https://x.greenhouse.io/j/1"}) is True
    for url in ("", "mailto:jobs@example.com", "tel:+31612345678"):
        assert resolve.reachable_url({"url": url}) is False


def test_arbeitnow_is_reported_unsupported_instead_of_inventing_a_url():
    """Arbeitnow hosts the posting itself and links only the company homepage. Guessing
    a careers URL would file an application against the wrong employer, so the honest
    answer is "apply by hand"."""

    class _Page:
        url = "https://www.arbeitnow.com/jobs/company/role/1"

        def goto(self, url, **kw):
            self.url = url

        def wait_for_timeout(self, ms):
            pass

        def query_selector_all(self, sel):
            return []

    result = resolve.resolve(_Page(), {"url": "https://www.arbeitnow.com/jobs/company/role/1"})
    assert result["status"] == "unsupported"
    assert result["url"] == "https://www.arbeitnow.com/jobs/company/role/1"
    assert "homepage" in result["reason"]


def test_an_external_apply_link_on_the_page_is_taken_as_ready():
    class _Link:
        def __init__(self, href, text):
            self._href, self._text = href, text

        def get_attribute(self, name):
            return self._href

        def inner_text(self):
            return self._text

    class _Page:
        url = "https://remoteok.com/remote-jobs/1"

        def goto(self, url, **kw):
            self.url = url

        def wait_for_timeout(self, ms):
            pass

        def query_selector_all(self, sel):
            return [
                _Link("https://remoteok.com/remote-jobs/2", "More jobs"),
                _Link("https://acme.recruitee.com/o/role/c/new", "Apply for this position"),
            ]

    result = resolve.resolve(_Page(), {"url": "https://remoteok.com/remote-jobs/1"})
    assert result["status"] == "ready"
    assert result["url"] == "https://acme.recruitee.com/o/role/c/new"
    assert result["provider"] == "recruitee" and result["via"] == "page-scan"


# --- press this button / never that one --------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Submit",
        "Submit application",
        "Submit your application",
        "Apply now",
        "Apply for this position",
        "Apply",
        "Send application",
        "Bewerben",
        "Jetzt bewerben",
        "Bewerbung absenden",
        "Solliciteren",
        "Solliciteer nu",
        "Postulez",
        "Einreichen",
        "Apply →",
    ],
)
def test_submit_labels_are_recognised(text):
    assert engine._SUBMIT_TEXT_RE.search(text), text


@pytest.mark.parametrize(
    "text",
    [
        "Next",
        "Continue",
        "Volgende",
        "Weiter",
        "Save and continue",
        "Back",
        "Send me job alerts",
        "Add another experience",
        "Next: Cover letter",
        "Create my profile",
        "",
    ],
)
def test_navigation_and_secondary_labels_are_never_submits(text):
    assert not engine._SUBMIT_TEXT_RE.search(text), text


@pytest.mark.parametrize("text", ["Next", "Continue", "Weiter", "Volgende", "Save and continue"])
def test_wizard_steps_are_recognised_as_steps(text):
    assert engine._NEXT_TEXT_RE.search(text), text


def test_an_invisible_captcha_never_blocks_a_board():
    """Lever and SmartRecruiters run hCaptcha in invisible mode: a zero-height div plus
    a hidden `h-captcha-response` input, scored without ever asking for a click.
    Refusing on its presence would block every single job on those boards."""

    class _Widget:
        def __init__(self, height):
            self._height = height

        def bounding_box(self):
            return {"x": 0, "y": 0, "width": 1306, "height": self._height}

        def is_visible(self):
            return True

    class _Page:
        def __init__(self, heights):
            self._nodes = [_Widget(h) for h in heights]

        def query_selector_all(self, sel):
            assert sel == browser._CAPTCHA_SEL
            return self._nodes

    assert browser._visible_captcha(_Page([0])) is False, "invisible hCaptcha"
    assert browser._visible_captcha(_Page([12])) is False, "a spinner-height stub"
    assert browser._visible_captcha(_Page([78])) is True, "an 'I'm not a robot' box"
    assert browser._visible_captcha(_Page([])) is False


def test_a_captcha_never_surfaces_as_an_unanswered_question():
    """`needs_input` means "add this to apply_identity.json and run again"; there is no
    answer a candidate could write for a captcha, so it must not be listed as a gap."""
    import jobfinder.apply.mapping as mapping

    captcha = form.normalize_field(
        {
            "tag": "div",
            "cls": "h-captcha",
            "label": "CAPTCHA / human verification challenge",
            "required": True,
        },
        index=0,
    )
    name = form.normalize_field(
        {"tag": "input", "type": "text", "label": "Full name", "required": True}, index=1
    )
    answers = {
        0: mapping._answer("skip", reason="captcha/SSO/password field — never automated"),
        1: mapping._answer("fill", value="Milo de Vries", reason="dossier"),
    }
    assert mapping.unresolved_required([captcha, name], answers) == []

    password = form.normalize_field(
        {"tag": "input", "type": "password", "label": "Password", "required": True}, index=2
    )
    gaps = mapping.unresolved_required([password, name], answers)
    assert gaps == [], "a password box is equally unanswerable"


def test_a_real_gap_still_surfaces_beside_a_captcha():

    captcha = form.normalize_field(
        {"tag": "div", "cls": "cf-turnstile", "label": "CAPTCHA", "required": True}, index=0
    )
    work_auth = form.normalize_field(
        {"tag": "input", "type": "text", "label": "Work permit number", "required": True},
        index=1,
    )
    answers = {0: mapping._answer("skip", reason="captcha/SSO/password field — never automated")}
    gaps = mapping.unresolved_required([captcha, work_auth], answers)
    assert [g["label"] for g in gaps] == ["Work permit number"]


@pytest.mark.parametrize("text", ["Next step: upload your CV", "Continue applying later", ""])
def test_longer_labels_are_not_wizard_steps(text):
    assert not engine._NEXT_TEXT_RE.search(text), text


# --- did the application actually go in? -------------------------------------------

CONFIRMS = [
    "Thank you for applying!",
    "Thanks for your application",
    "Your application has been submitted.",
    "Your application is in.",
    "Your application was received",
    "Successfully applied",
    "We have received your application",
    "Vielen Dank für Ihre Bewerbung",
    "Ihre Bewerbung wurde erfolgreich abgesendet",
    "Bedankt voor je sollicitatie",
    "Sollicitatie ontvangen",
]

NOT_CONFIRMED = [
    # the auto-acknowledgement every ATS sends *before* anything reached anyone
    "Thank you for your interest in Acme!",
    "Application received by our partner company",
    "Your profile has been submitted to our network",
    "We received your message about a different topic",
    "Apply now to be considered",
    "Your application is being reviewed",
    # a long line of job description that happens to contain the words
    "We are a 40-person company and our application process is short: "
    "your application is reviewed by the hiring team within a week, " + "x" * 300,
]


def test_confirmation_requires_the_page_to_our_say_our_application_went_in():
    for text in CONFIRMS:
        assert engine._confirmed(text), text


def test_confirmation_refuses_acknowledgements_and_boilerplate():
    """A wrong `applied` hides the job from every deck on every device and gets it
    filed with UWV, so anything short of proof must land on `unknown`."""
    for text in NOT_CONFIRMED:
        assert not engine._confirmed(text), text


def test_confirmation_scans_line_by_line_not_whole_page():
    """The dangerous page is one that says both things: a real confirmation anywhere
    still counts, but the boilerplate lines alone must not add up to one."""
    acknowledgement = (
        "Thanks for reaching out!\n"
        "Thank you for your interest in Acme.\n"
        "Your application is being reviewed.\n"
    )
    assert not engine._confirmed(acknowledgement)
    assert engine._confirmed(acknowledgement + "\nYour application has been submitted.\n")


@pytest.mark.parametrize(
    "text",
    [
        "This job is no longer available",
        "This job has been filled",
        "Position closed",
        "No longer accepting applications",
        "The application period for this role has expired",
        "Applications for this position have ended",
        "We are not accepting applications at this time.",
    ],
)
def test_closed_posting_is_recognised(text):
    assert engine._FAILURE_RE.search(text), text


def test_a_closed_posting_wording_is_not_invented_for_a_live_one():
    for text in ("Applications close on 12 December", "Open to applications"):
        assert not engine._FAILURE_RE.search(text), text


# --- fields nobody may touch --------------------------------------------------------


def test_password_and_captcha_fields_are_never_typed_into():
    fields = [
        form.normalize_field({"tag": "input", "type": "password", "name": "pwd", "required": True}),
        form.normalize_field({"tag": "div", "cls": "g-recaptcha", "required": True}),
        form.normalize_field({"tag": "div", "cls": "cf-turnstile", "required": True}),
    ]
    for field in fields:
        for action in ("fill", "check", "file"):
            ok = engine._apply(
                _NoPage(),
                field,
                {"action": action, "value": "guess", "options": [], "files": {}},
                _NullLog(),
            )
            assert ok is False, f"{field['type']}/{action} must be refused"


# --- uploads -----------------------------------------------------------------------

FILES = {
    "resume": "/tmp/Resume.pdf",
    "resume_docx": "/tmp/Resume.docx",
    "cover_letter": "/tmp/CL.pdf",
}


@pytest.mark.parametrize(
    "accept,kind,files,expected",
    [
        ("", "resume", FILES, "/tmp/Resume.pdf"),
        (".docx", "resume", FILES, "/tmp/Resume.docx"),
        (".doc,.docx", "resume", FILES, "/tmp/Resume.docx"),
        ("application/pdf", "resume", FILES, "/tmp/Resume.pdf"),
        ("application/pdf,.doc", "resume", FILES, "/tmp/Resume.pdf"),
        ("", "cover_letter", FILES, "/tmp/CL.pdf"),
        # a letter field with no letter on disk falls back to the CV, never to nothing
        ("", "cover_letter", {"resume": "/tmp/Resume.pdf"}, "/tmp/Resume.pdf"),
        # nothing on disk satisfies the field: send the best we have rather than fail
        (".txt", "resume", FILES, "/tmp/Resume.pdf"),
        (".pdf", "resume", {}, ""),
    ],
)
def test_upload_picks_the_document_the_field_accepts(accept, kind, files, expected):
    field = {"file_accept": accept, "type": "file"}
    assert engine._pick_upload(field, files, kind) == expected


def test_upload_uses_a_path_the_mapping_resolved_itself():
    """apply_identity.json's `documents` map can name an exact file; mapping passes it
    as the answer's value and the engine must honour it when the field accepts it."""
    real = __file__

    class _Input:
        seen = {}

        def set_input_files(self, path, timeout=None):
            _Input.seen["path"] = path

    class _Page:
        def query_selector(self, sel):
            return _Input()

        def wait_for_timeout(self, ms):
            pass

    field = form.normalize_field(
        {"tag": "input", "type": "file", "name": "cv", "file_accept": ".py"}
    )
    ok = engine._upload(
        _Page(),
        field,
        {"action": "file", "value": real, "document": "none", "files": {}},
        _NullLog(),
    )
    assert ok is True and _Input.seen["path"] == real


def test_upload_without_any_document_reports_and_fails():
    """Silently skipping a CV field would submit an application the employer discards."""

    class _Input:
        def set_input_files(self, path, timeout=None):  # pragma: no cover
            raise AssertionError("must not upload")

    class _Page:
        def query_selector(self, sel):
            return _Input()

        def wait_for_timeout(self, ms):
            pass

    logged = []

    class _Log(_NullLog):
        def line(self, text):
            logged.append(text)

    field = form.normalize_field({"tag": "input", "type": "file", "name": "cv"})
    ok = engine._upload(_Page(), field, {"action": "file", "value": "", "files": {}}, _Log())
    assert ok is False
    assert any("no upload file" in line for line in logged)


def test_selector_parts_splits_css_lists_around_has_text():
    """Playwright rejects `:has-text()` inside a comma-separated query, which is
    exactly how the provider table stores several candidates."""
    assert engine._selector_parts(
        'a:has-text("Apply now"), a[href*="/apply"], button:has-text("Apply")'
    ) == ['a:has-text("Apply now")', 'a[href*="/apply"]', 'button:has-text("Apply")']
    assert engine._selector_parts("") == []


# --- evidence capture --------------------------------------------------------------


def test_shape_reports_structure_never_content():
    """The API capture exists to re-discover an ATS endpoint after a redesign; it must
    not exfiltrate the candidate's answers."""
    shape = browser._shape(
        {"data": {"name": "Milo Doe", "apps": [{"id": 1, "note": "text"}]}, "n": 3, "ok": True}
    )
    assert shape == {
        "data": {"name": "str", "apps": ["len=1", {"id": "int", "note": "str"}]},
        "n": "int",
        "ok": "bool",
    }
    assert "Milo" not in json.dumps(shape)


def test_shape_stops_descending_at_its_depth_budget():
    deep = {"a": {"b": {"c": {"d": {"e": "secret"}}}}}
    assert browser._shape(deep)["a"]["b"]["c"] == "{…}"


# --- queue selection ---------------------------------------------------------------

# Scores as the general (non-climate) deck produces them: fit ≥ 4, climate < 2.
GENERAL = {"fit_score": "4", "startup_score": "3", "climate_score": "1"}
STRONGER = {"fit_score": "5", "startup_score": "4", "climate_score": "0"}
# A supermatch only exists outside the general deck (climate ≥ 4), i.e. --all-climate.
PEARL = {"fit_score": "5", "startup_score": "4", "climate_score": "4"}


def _row(title, company, url, scores, source="greenhouse", posted="2026-11-05"):
    return {
        "title": title,
        "company": company,
        "url": url,
        "source": source,
        "posted_date": posted,
        **scores,
    }


def _install(monkeypatch, rows, decisions=None):
    import jobfinder.documents.cover_letter as cover_letter
    from jobfinder.ui import tui

    monkeypatch.setattr(cover_letter, "load_jobs_from_csv", lambda *a, **k: rows)
    monkeypatch.setattr(tui, "load_decisions", lambda: decisions or {})


def test_rank_puts_pearls_first_then_fit_then_freshness():
    """Pearls cannot appear in the general deck (a pearl needs climate ≥ 4, the deck
    keeps climate < 2), so this ordering belongs to --all-climate runs."""
    rows = [
        _row("Plain", "A", "https://x.greenhouse.io/j/1", GENERAL, posted="2026-11-10"),
        _row("Pearl", "B", "https://x.greenhouse.io/j/2", PEARL, posted="2026-10-01"),
        _row("Strong", "C", "https://x.greenhouse.io/j/3", STRONGER, posted="2026-11-20"),
        _row("Stale", "D", "https://x.greenhouse.io/j/4", STRONGER, posted="2026-09-01"),
    ]
    ordered = sorted(rows, key=batch._rank, reverse=True)
    assert [r["title"] for r in ordered] == ["Pearl", "Strong", "Stale", "Plain"]


def test_general_queue_skips_decided_climate_roles_and_unreachable_urls(monkeypatch):
    rows = [
        _row("General", "A", "https://x.greenhouse.io/j/1", GENERAL),
        _row("Already applied", "B", "https://x.greenhouse.io/j/2", GENERAL),
        _row(
            "Climate role",
            "C",
            "https://x.greenhouse.io/j/3",
            {"fit_score": "5", "startup_score": "5", "climate_score": "5"},
        ),
        _row(
            "Weak fit",
            "D",
            "https://x.greenhouse.io/j/4",
            {"fit_score": "3", "startup_score": "4", "climate_score": "1"},
        ),
        _row("Unreachable", "E", "https://boards.example.com/j/5", GENERAL),
        _row("No url", "F", "", GENERAL),
    ]
    import jobfinder.ui.tui as tui

    _install(monkeypatch, rows, decisions={tui.job_key(rows[1]): {"decision": "applied"}})
    assert [j["title"] for j in batch.candidates(general_only=True, max_jobs=10)] == ["General"]


def test_queue_admits_any_decided_row_not_just_applied(monkeypatch):
    """The swipe store is the dedup: a pass on the phone must keep a job out of the
    unattended queue just as an application does."""
    rows = [_row("Passed", "A", "https://x.greenhouse.io/j/1", GENERAL)]
    import jobfinder.ui.tui as tui

    _install(monkeypatch, rows, decisions={tui.job_key(rows[0]): {"decision": "pass"}})
    assert batch.candidates(max_jobs=5) == []


def test_all_climate_queue_keeps_climate_roles(monkeypatch):
    rows = [
        _row(
            "Climate",
            "C",
            "https://x.greenhouse.io/j/3",
            {"fit_score": "5", "startup_score": "5", "climate_score": "5"},
        ),
    ]
    _install(monkeypatch, rows)
    assert [j["title"] for j in batch.candidates(general_only=False, max_jobs=5)] == ["Climate"]


def test_max_jobs_limits_the_queue_and_zero_means_all(monkeypatch):
    rows = [
        _row(
            f"Role {i}",
            f"C{i}",
            f"https://x.greenhouse.io/j/{i}",
            GENERAL,
            posted=f"2026-11-{i:02d}",
        )
        for i in range(1, 9)
    ]
    _install(monkeypatch, rows)
    assert len(batch.candidates(max_jobs=3)) == 3
    assert len(batch.candidates(max_jobs=0)) == 8


def test_source_support_report_explains_an_empty_queue(monkeypatch):
    rows = [
        _row("Reachable", "A", "https://www.adzuna.ch/details/1", GENERAL, source="adzuna"),
        _row("No url", "B", "", GENERAL, source="adzuna"),
        _row("Arbeitnow", "D", "https://www.arbeitnow.com/jobs/c/r/1", GENERAL, source="arbeitnow"),
        # a climate role is not part of this deck and must not be counted
        _row(
            "Climate",
            "C",
            "https://x.greenhouse.io/j/1",
            {"fit_score": "5", "startup_score": "5", "climate_score": "5"},
            source="greenhouse",
        ),
    ]
    _install(monkeypatch, rows)
    report = batch.describe_source_support()
    assert "adzuna" in report
    assert "1 automatable" in report and "1 not" in report
    assert "arbeitnow" in report and "apply-by-hand" in report
    assert "greenhouse" not in report


class _RecordingLog(_NullLog):
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


# --- board-mediated fields (Lever's location box and friends) -----------------------


@pytest.fixture(scope="module")
def chromium():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture()
def tab(chromium):
    page = chromium.new_page()
    yield page
    page.close()


def _open(tab, fixture: str) -> list:
    """Load a fixture and return its fields, in DOM order, as the engine sees them."""
    tab.goto((FIXTURES / fixture).resolve().as_uri())
    return form.extract_fields(tab)


def _field(tab, name: str, fixture: str = "apply_typeahead_form.html") -> dict:
    for field in _open(tab, fixture):
        if field["name"] == name:
            return field
    raise AssertionError(f"no field {name!r}")


@needs_browser
def test_a_typeahead_field_is_filled_by_picking_the_boards_own_suggestion(tab):
    """Lever's "Current location" is a search box: `fill()` writes the property and the
    page's own script clears it on blur, so the value the board accepts is the option it
    renders. A plain fill would have submitted an empty location."""
    field = _field(tab, "location")
    log = _RecordingLog()
    ok = engine._apply(
        tab, field, {"action": "fill", "value": "Zurich, Switzerland", "options": []}, log
    )
    assert ok is True, log.lines
    assert "zurich" in tab.locator('input[name="location"]').input_value().lower()
    # the hidden field is what the board really submits
    assert tab.locator('input[name="selectedLocation"]').input_value() != ""


@needs_browser
def test_a_field_the_board_only_reformats_is_left_alone(tab):
    """`+31639765259` comes back as `+31 6 3976 5259`. Re-typing over the page's own
    rewrite would put a worse value in, so any non-empty readback ends the attempt."""
    field = _field(tab, "phone")
    log = _RecordingLog()
    ok = engine._apply(tab, field, {"action": "fill", "value": "+31639765259", "options": []}, log)
    assert ok is True, log.lines
    assert tab.locator('input[name="phone"]').input_value().startswith("+31")
    assert not any("suggestion" in line for line in log.lines)


@needs_browser
def test_a_typeahead_with_nothing_to_choose_is_reported_unfilled_and_cleared(tab):
    """Submitting half a query, or an empty box, is worse than a logged gap: the run has
    to know the field is not filled."""
    field = _field(tab, "location")
    log = _RecordingLog()
    ok = engine._apply(tab, field, {"action": "fill", "value": "Nowhereville", "options": []}, log)
    assert ok is False
    assert tab.locator('input[name="location"]').input_value() == ""
    assert any("no suggestion" in line for line in log.lines)


@needs_browser
def test_a_suggestion_list_that_renders_under_us_still_resolves(tab):
    """Element handles go stale exactly when a board rebuilds its dropdown — which is
    the moment we are clicking in it — so the matcher must not depend on one."""
    _field(tab, "location")
    tab.locator('input[name="location"]').click()
    tab.keyboard.type("Zurich", delay=40)
    tab.wait_for_selector(".dropdown-results > *", timeout=5000)
    # scored against the query actually typed, which is what the engine passes in
    assert engine._visible_option(tab, "Zurich") is not None
    assert engine._visible_option(tab, "Nowhereville") is None


def test_typeahead_queries_shorten_for_a_picky_geocoder():
    """A geocoder rejects "Zürich, Switzerland" but answers "Zürich"; each retry is
    shorter and duplicates are dropped."""
    assert engine._typeahead_candidates("Zürich, Switzerland") == ["Zürich, Switzerland", "Zürich"]
    assert engine._typeahead_candidates("San Francisco, US") == [
        "San Francisco, US",
        "San Francisco",
        "San",
    ]
    assert engine._typeahead_candidates("Amsterdam") == ["Amsterdam"]
    assert engine._typeahead_candidates("   ") == []


# --- pressing submit and believing the page -----------------------------------------


def _submit_tab(tab, fragment: str = ""):
    """Open the intercepted-submit fixture and press its submit for real: the form's own
    handler preventDefaults, so the click never leaves the page."""
    tab.goto((FIXTURES / "apply_submit_form.html").resolve().as_uri() + fragment)
    tab.fill('input[name="name"]', "Milo de Vries")
    tab.fill('input[name="email"]', "milo@example.com")
    log = _RecordingLog()
    return engine._submit(tab, log), log


@needs_browser
def test_a_captcha_raised_by_submit_is_blocked_not_an_unconfirmed_send(tab, monkeypatch):
    """Nothing goes in while the human check waits; "unknown" would send the candidate to
    their mail for a confirmation that will never come."""
    monkeypatch.setattr(engine, "_CONFIRM_WAIT_S", 1)
    monkeypatch.setattr(engine.browser, "quiet", lambda page, seconds=1.5: None)
    verdict, log = _submit_tab(tab, "#captcha")
    assert verdict == "captcha", log.lines


@needs_browser
def test_submit_presses_the_submit_button_and_not_the_wizard_next(tab):
    """A page with both a "Next" and a "Submit application" is the dangerous shape: the
    wrong click drops the application without any error to notice."""
    verdict, log = _submit_tab(tab)
    assert verdict == "applied", log.lines
    assert not tab.evaluate("() => !!window.__decoyClicked"), "Next must stay unclicked"
    assert any("confirms" in line for line in log.lines)


@needs_browser
def test_a_closed_posting_is_read_as_rejected(tab):
    verdict, log = _submit_tab(tab, "#closed")
    assert verdict == "rejected"
    assert any("closed" in line for line in log.lines)


@needs_browser
def test_a_hidden_submit_button_is_not_mistaken_for_one(tab):
    """After the form is replaced by the confirmation, the old button still exists in
    the DOM; clicking it again would resubmit an application."""
    _submit_tab(tab)
    assert engine._submit_button(tab) is None


class _ClickableButton:
    def inner_text(self):
        return "Submit application"

    def get_attribute(self, name):
        return None

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def click(self, **kw):
        pass


class _StubPage:
    """A page whose body text never changes, so the confirmation never arrives."""

    def __init__(self, text, buttons=True):
        self._text = text
        self._buttons = buttons
        self.url = "https://acme.example/apply"
        self.pokes = 0

    def query_selector_all(self, sel):
        if not self._buttons or sel != "button[type=submit]":
            return []
        return [_ClickableButton()]

    def evaluate(self, script):
        return self._text

    def wait_for_timeout(self, ms):
        self.pokes += 1

    def wait_for_load_state(self, *a, **kw):
        pass


def test_an_unconfirmed_submit_is_never_reported_as_applied():
    page = _StubPage("Thank you for your interest in Acme.\nYour application is being reviewed.")
    log = _RecordingLog()
    assert engine._submit(page, log) == "unknown"
    assert page.pokes, "it waits for the late XHR confirmation before giving up"
    assert any("no confirmation" in line for line in log.lines)


def test_a_late_confirmation_is_believed_on_the_first_read():
    assert engine._submit(_StubPage("Your application has been submitted."), _NullLog()) == (
        "applied"
    )


def test_a_form_with_no_submit_button_is_reported_as_missing():
    assert engine._submit(_StubPage("anything", buttons=False), _NullLog()) == "missing"


def _field_named(fields: list, name: str) -> dict:
    return [f for f in fields if f["name"] == name][0]


def _plan_for(field: dict, **answer) -> dict:
    return {"fields": [field], "answers": {field["index"]: mapping._answer(**answer)}}


@needs_browser
def test_a_required_field_the_board_wiped_blocks_the_submit(tab):
    """We tried to fill it the way a person would, the geocoder refused every query, and
    the board still takes the POST — an application into the void that every device
    would then show as applied. That blank has to stop the run."""
    field = _field_named(_open(tab, "apply_readback_form.html"), "location")
    assert (
        engine._apply(tab, field, mapping._answer("fill", value="Nowhereville"), _NullLog())
        is False
    )  # nothing to pick
    plan = _plan_for(field, action="fill", value="Nowhereville", reason="dossier")
    gaps = engine._unfilled_required(tab, plan)
    assert [g["label"] for g in gaps] == ["Current location"]
    assert "empty" in gaps[0]["reason"]


@needs_browser
def test_an_optional_field_the_board_refuses_is_not_a_refusal(tab):
    """The same wipe on an optional box is none of our business; blocking the submit over
    it would lose good applications."""
    field = _field_named(_open(tab, "apply_readback_form.html"), "address")
    assert (
        engine._apply(tab, field, mapping._answer("fill", value="Nowhereville"), _NullLog())
        is False
    )
    plan = _plan_for(field, action="fill", value="Nowhereville", reason="dossier")
    assert engine._unfilled_required(tab, plan) == []


@needs_browser
def test_a_required_field_we_did_fill_is_not_reported(tab):
    """The guard must not turn into a wall: pick the board's own suggestion and the
    field counts as filled."""
    field = _field_named(_open(tab, "apply_readback_form.html"), "location")
    answer = mapping._answer("fill", value="Zurich, Switzerland", reason="dossier")
    assert engine._apply(tab, field, answer, _NullLog()) is True
    plan = {"fields": [field], "answers": {field["index"]: answer}}
    assert engine._unfilled_required(tab, plan) == []


@needs_browser
def test_a_required_choice_is_a_gap_until_it_is_clicked(tab):
    """A radio group answers nothing until it is clicked, so it needs the readback too."""
    field = _field_named(_open(tab, "apply_readback_form.html"), "work_permit")
    answer = mapping._answer("check", value="sponsor", reason="dossier")
    plan = _plan_for(field, action="check", value="sponsor", reason="dossier")
    assert [g["index"] for g in engine._unfilled_required(tab, plan)] == [field["index"]]
    assert engine._apply(tab, field, answer, _NullLog()) is True
    assert engine._unfilled_required(tab, plan) == []


@needs_browser
def test_a_required_upload_is_only_filled_once_the_file_lands(tab):
    field = _field_named(_open(tab, "apply_readback_form.html"), "cv")
    plan = _plan_for(field, action="file", reason="dossier")
    assert [g["index"] for g in engine._unfilled_required(tab, plan)] == [field["index"]]
    tab.locator('input[name="cv"]').set_input_files(str(FIXTURES / "apply_plain_form.html"))
    assert engine._unfilled_required(tab, plan) == []


def test_things_that_cannot_be_proved_are_never_checked():
    """`uncheck` wants emptiness and a skipped field was never promised, so neither may
    ever block a submit; everything the engine can type has a proof."""
    assert engine._readback_kind({"type": "text"}, "uncheck") == ""
    assert engine._readback_kind({"type": "text"}, "skip") == ""
    assert engine._readback_kind({"type": "text"}, None) == ""
    assert engine._readback_kind({"type": "radio"}, "check") == "radio"
    assert engine._readback_kind({"type": "checkbox"}, "check") == "check"
    assert engine._readback_kind({"type": "textarea"}, "fill") == "value"
    assert engine._readback_kind({"type": "contenteditable"}, "fill") == "editable"
    assert engine._readback_kind({"type": "file"}, "file") == "file"


# --- a posting the employer deleted ---------------------------------------------------


def test_a_deleted_posting_is_recognised_from_its_own_wording():
    """Each of these was copied from a board's not-found page rather than invented: a
    queue that cannot tell them apart keeps re-applying to jobs nobody can fill."""
    for text in (
        "The page you are looking for doesn't exist.",  # Workday (seen live)
        "The page you were looking for cannot be found.",
        "Job not found",
        "This job is no longer available.",
        "The posting you are looking for has been removed",
        "404 Not Found",
        "Pagina niet gevonden",
        "Die Stelle wurde nicht gefunden",
    ):
        assert engine._POSTING_GONE_RE.search(text), text


def test_a_deleted_posting_regex_never_eats_healthy_pages():
    """The expensive false positive: Lever prints "No location found" inside its
    location dropdown, and a regex that matched that would pass on a live job that is
    filling out perfectly."""
    for text in (
        "No location found. Try entering a different location",
        "Your application has been submitted.",
        "Thank you for applying! We'll be in touch.",
        "This job is accepting applications until further notice.",
        "Location not specified",
        "No jobs found matching your query",  # a search page, not our posting
    ):
        assert not engine._POSTING_GONE_RE.search(text), text


def _found(url: str, posting: str = "", derived: bool = False) -> dict:
    """A `resolve.resolve` result, as the engine consumes it."""
    return {
        "status": "ready",
        "url": url,
        "posting": posting or url,
        "derived": derived,
        "provider": "",
        "via": "test",
        "reason": "",
    }


@needs_browser
def test_a_deleted_posting_is_reported_gone_not_unsupported(tab):
    """The distinction the queue acts on: `gone` drops the job from every deck, while
    "no fillable form" leaves it queued to be retried (and re-generated) forever."""
    gone = (FIXTURES / "apply_gone_page.html").resolve().as_uri()
    tab.goto(gone)
    verdict, why = engine._apply_page_state(tab, _found(gone), _NullLog())
    assert verdict == "gone"
    assert "removed" in why


@needs_browser
def test_a_live_application_page_is_not_reported_gone(tab):
    """Same code path on a page that is up: the run must continue to the form."""
    live = (FIXTURES / "apply_lever_form.html").resolve().as_uri()
    tab.goto(live)
    assert engine._apply_page_state(tab, _found(live), _NullLog()) == ("", "")


@needs_browser
def test_a_bad_derived_apply_url_falls_back_to_the_live_posting(tab):
    """A 404 on a URL *we invented* is evidence about our guess, not about the posting.
    Acting on it deletes a live job from every deck — exactly what an Ashby `/__apply__`
    guess once did. The posting gets re-checked and the run continues on it."""
    posting = (FIXTURES / "apply_lever_form.html").resolve().as_uri()
    wrong = (FIXTURES / "apply_gone_page.html").resolve().as_uri()
    tab.goto(posting)
    log = _RecordingLog()
    found = _found(wrong, posting=posting, derived=True)
    verdict, _ = engine._apply_page_state(tab, found, log)
    assert verdict == "", log.lines
    assert found["url"] == posting, "the wrong guess is replaced by the live posting"
    assert found["derived"] is False
    assert any("re-checking" in line for line in log.lines)


@needs_browser
def test_a_derived_url_on_a_truly_deleted_posting_still_reports_gone(tab, tmp_path):
    """The fallback must not become a way to ignore real deletions: when the posting
    itself is gone too, `gone` still stands and the job is dropped."""
    gone_src = (FIXTURES / "apply_gone_page.html").read_text()
    posting = tmp_path / "posting.html"
    posting.write_text(gone_src)
    derived = tmp_path / "apply.html"
    derived.write_text(gone_src)
    tab.goto(posting.resolve().as_uri())
    found = _found(derived.resolve().as_uri(), posting=posting.resolve().as_uri(), derived=True)
    verdict, why = engine._apply_page_state(tab, found, _RecordingLog())
    assert verdict == "gone", why


@needs_browser
def test_a_gone_page_we_did_not_derive_is_not_rescued(tab):
    """The fallback applies only to URLs the engine built. When the board itself hands
    us the gone page, that is the posting's own answer and it stands."""
    gone = (FIXTURES / "apply_gone_page.html").resolve().as_uri()
    tab.goto(gone)
    found = _found(gone, posting=gone, derived=False)
    assert engine._apply_page_state(tab, found, _NullLog())[0] == "gone"


# --- revealing the form (boards that hide it behind a control) ----------------------


@needs_browser
def test_a_form_revealed_by_a_visible_tab_is_found(tab):
    """job-room.ch renders a 0×0 duplicate of its Apply link beside the real control and
    puts the form behind an "Application" tab. A first-match click lands on the decoy and
    the run reports "no fillable form" on a page that has one."""
    tab.goto((FIXTURES / "apply_reveal_form.html").resolve().as_uri())
    log = _RecordingLog()
    live = engine._reveal_form(tab, "", log)
    assert live is tab, "no popup here; the run stays on the same page"
    from jobfinder.apply.form import visible_fields

    labels = [f["label"] for f in visible_fields(form.extract_fields(live))]
    assert labels == ["First name", "Email"], labels


@needs_browser
def test_a_form_the_board_opens_in_a_new_tab_is_still_filled(tab):
    """`target="_blank"` hands the form to a new tab: the click succeeds, the old page
    still has no form, and the run gives up unless the popup is adopted. The hidden
    duplicate that comes first in the DOM points elsewhere, so this also pins the
    visibility filter — a decoy click would land on the wrong page entirely."""
    tab.goto((FIXTURES / "apply_popup_form.html").resolve().as_uri())
    log = _RecordingLog()
    live = engine._reveal_form(tab, "", log)
    from jobfinder.apply.form import visible_fields

    labels = [f["label"] for f in visible_fields(form.extract_fields(live))]
    assert any(line.startswith("Full name") for line in labels), labels
    assert live is not tab and live.url.endswith("apply_plain_form.html")
    assert any("new tab" in line for line in log.lines)
    live.close()


@needs_browser
def test_a_page_already_holding_a_form_is_never_clicked_away(tab):
    """Reveal must be a no-op when the form is already there: clicking a board's Apply
    control on its own form page re-renders the page and throws the typed answers out."""
    live = (FIXTURES / "apply_lever_form.html").resolve().as_uri()
    tab.goto(live)
    before = form.extract_fields(tab)
    log = _RecordingLog()
    assert engine._reveal_form(tab, "lever", log) is tab
    assert form.extract_fields(tab) == before
    assert log.lines == []


# --- Adzuna Easy Apply → the employer's own board -------------------------------------

_DSV_BOARD = [
    {
        "title": "Co-Founder/CSO, Pioneering a new magnetic fusion reactor architecture",
        "url": "https://apply.workable.com/j/FF620021AA",
        "location": "Berlin",
    },
    {
        "title": "Co-Founder/CTO, Pioneering a new magnetic fusion reactor architecture",
        "url": "https://apply.workable.com/j/CB73BC1CCB",
        "location": "Berlin",
    },
]


def _board(monkeypatch, postings):
    import jobfinder.sources.connections as connections

    monkeypatch.setattr(connections, "board_postings", lambda key, display, query: postings)


def test_employer_posting_takes_the_exact_title_never_a_sibling_role(monkeypatch):
    _board(monkeypatch, _DSV_BOARD)
    job = {
        "company": "Deep Science Ventures",
        "title": "Co-Founder/CTO, Pioneering a new magnetic fusion reactor architecture",
        "location": "Schweiz",
    }
    # CTO and CSO differ by one letter: a fuzzy match would file the wrong application
    assert resolve.employer_posting(job) == "https://apply.workable.com/j/CB73BC1CCB"
    assert resolve.employer_posting({**job, "title": "Co-Founder/CEO, fusion"}) == ""


def test_employer_posting_ignores_gender_tags_and_non_ats_links(monkeypatch):
    _board(
        monkeypatch,
        [
            {"title": "Senior Engineer (m/w/d)", "url": "https://acme.example/careers"},
            {"title": "Senior Engineer (all genders)", "url": "https://jobs.lever.co/acme/1"},
        ],
    )
    job = {"company": "Acme", "title": "Senior Engineer (f/m/d)"}
    assert resolve.employer_posting(job) == "https://jobs.lever.co/acme/1"


def test_adzuna_account_wall_is_recognised():
    wall = "https://www.adzuna.ch/authenticate/register?redirect_to=5971493844&source_id=1"
    assert resolve._ADZUNA_WALL_RE.search(wall)
    assert not resolve._ADZUNA_WALL_RE.search("https://www.adzuna.ch/details/5971493844")


def test_documents_are_written_from_the_employer_posting_not_the_aggregator(monkeypatch):
    import jobfinder.documents.cover_letter as cover_letter

    monkeypatch.setattr(cover_letter, "fetch_job_description", lambda url: "Berlin role text")
    job = {"company": "DSV", "title": "CTO", "location": "Schweiz", "source": "adzuna",
           "url": "https://www.adzuna.ch/details/1"}  # fmt: skip
    found = {"via": "employer-board", "posting": "https://apply.workable.com/j/X",
             "posting_location": "Berlin, Germany"}  # fmt: skip
    view = engine._employer_view(job, found, _NullLog())
    assert view["location"] == "Berlin, Germany" and view["_desc"] == "Berlin role text"
    assert view["source"] == "adzuna", "how-heard still answers from where it was found"
    assert job["location"] == "Schweiz", "the saved record is never rewritten"
    # a direct click-through keeps the job as saved
    assert engine._employer_view(job, {"via": "adzuna-clickthrough"}, _NullLog()) is job


# --- documents in the background ----------------------------------------------------


def test_background_returns_the_result_and_carries_the_error():
    assert engine._background(lambda a, b: a + b, 2, 3).result(timeout=5) == 5

    def boom():
        raise RuntimeError("rig down")

    with pytest.raises(RuntimeError):
        engine._background(boom).result(timeout=5)


def test_documents_are_collected_once_and_a_failure_is_not_fatal():
    import concurrent.futures

    log, result = _RecordingLog(), {}
    failed: concurrent.futures.Future = concurrent.futures.Future()
    failed.set_exception(RuntimeError("402"))
    docs = engine._collect_documents(failed, result, log, manual=True)
    assert docs["resume"] == "" and result["documents"] is docs
    assert any("FAILED" in line for line in log.lines)
    # a second call (an early exit after the wait) does not wait or log again
    assert engine._collect_documents(failed, result, log) is docs


@needs_browser
def test_a_turnstile_in_a_closed_shadow_root_is_still_seen(tab):
    """Turnstile's iframe lives in a closed shadow root: no selector finds it, the frame
    list does. Without this, a captcha raised on submit read as an unconfirmed send."""
    tab.route(
        "https://challenges.cloudflare.com/**",
        lambda route: route.fulfill(body="<p>Verify you are human</p>", content_type="text/html"),
    )
    tab.set_content(
        """<div id="host"></div><script>
        var root = document.getElementById('host').attachShadow({mode: 'closed'});
        var f = document.createElement('iframe');
        f.src = 'https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x';
        f.style.cssText = 'width:300px;height:65px;border:0';
        root.appendChild(f);
        </script>"""
    )
    tab.wait_for_timeout(500)
    assert tab.query_selector("iframe") is None, "the fixture must hide it from selectors"
    assert browser._visible_captcha(tab)


# --- reusing documents already written for the job --------------------------------


def _docs_dir(tmp_path, monkeypatch, letter_text="Dear team, …"):
    import jobfinder.documents.cover_letter as cover_letter
    import jobfinder.documents.doc_text as doc_text
    import jobfinder.documents.resume_tailor as resume_tailor

    monkeypatch.setattr(cover_letter, "_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(doc_text, "extract_text", lambda path: letter_text)
    made = []
    monkeypatch.setattr(
        cover_letter, "generate_cover_letter", lambda *a, **k: made.append("cl") or "new-cl.pdf"
    )
    monkeypatch.setattr(
        resume_tailor, "tailor_resume", lambda *a, **k: made.append("resume") or "new-cv.pdf"
    )
    job = {"company": "DSV", "title": "CTO", "_desc": "posting text", "url": ""}
    for prefix in ("CL", "Resume"):
        stem = cover_letter.make_output_stem(prefix, "DSV", "CTO")
        (tmp_path / f"{stem}.pdf").write_text("x")
    return job, made


def test_documents_already_written_are_reused(tmp_path, monkeypatch):
    job, made = _docs_dir(tmp_path, monkeypatch)
    docs = engine._generate_documents(job, "", verbose=False)
    assert made == [], "nothing is rewritten"
    assert docs["cover_letter"].startswith(str(tmp_path))
    assert docs["resume"].startswith(str(tmp_path))


def test_a_note_rewrites_the_letter_and_fresh_rewrites_both(tmp_path, monkeypatch):
    job, made = _docs_dir(tmp_path, monkeypatch)
    engine._generate_documents(job, "mention the referral", verbose=False, workers=1)
    assert made == ["cl"]
    made.clear()
    engine._generate_documents(job, "", verbose=False, workers=1, fresh=True)
    assert sorted(made) == ["cl", "resume"]


def test_a_drunk_draft_is_never_reused_for_an_application(tmp_path, monkeypatch):
    job, made = _docs_dir(tmp_path, monkeypatch, letter_text="I mean [or: honestly / really]")
    engine._generate_documents(job, "", verbose=False, workers=1)
    assert made == ["cl"]
