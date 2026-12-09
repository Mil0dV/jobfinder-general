"""Per-ATS knowledge: recognise a board from its URL and build the apply URL.

Deliberately tiny — this layer is only URL arithmetic. Everything that needs the DOM
stays in the engine, which drives the generic form filler on every provider. Two
boards need an explicit apply path (Lever's ``/apply``, Ashby's ``/__apply__``); the
others show their form on the posting page itself or behind an in-page button the
engine clicks.

Verified against live postings from jobs.csv (2026-11).
"""

import re
from urllib.parse import urlsplit, urlunsplit

# name → matcher over the whole URL. Order matters only for readability: each board's
# host pattern is disjoint from the others'.
_PROVIDERS = (
    ("greenhouse", re.compile(r"(?:^|\.)greenhouse\.io$", re.I)),
    # Both Lever shapes: `jobs.lever.co/<company>/<role>` (the aggregator listing)
    # and `<company>.lever.co/<role>` (the employer's own board, where an aggregator
    # click-through actually lands).
    ("lever", re.compile(r"(?:^|\.)lever\.co$", re.I)),
    ("ashby", re.compile(r"(?:^|\.)jobs?\.ashbyhq\.com$", re.I)),
    ("personio", re.compile(r"(?:^|\.)jobs\.personio\.(?:de|com)$", re.I)),
    ("recruitee", re.compile(r"(?:^|\.)recruitee\.com$", re.I)),
    ("smartrecruiters", re.compile(r"(?:^|\.)smartrecruiters\.com$", re.I)),
    ("workable", re.compile(r"(?:^|\.)apply\.workable\.com$", re.I)),
    # HiBob careers sites: `<company>.careers.hibob.com` (seen live Dec 2026).
    ("hibob", re.compile(r"(?:^|\.)careers\.hibob\.com$", re.I)),
    ("jobvite", re.compile(r"(?:^|\.)app\.jobvite\.com$", re.I)),
    ("teamtailor", re.compile(r"(?:^|\.)teamtailor\.com$", re.I)),
    ("breezy", re.compile(r"(?:^|\.)breezy\.hr$", re.I)),
    ("bamboo", re.compile(r"(?:^|\.)bamboohr\.com$", re.I)),
    ("join", re.compile(r"(?:^|\.)join\.com$", re.I)),
    ("workday", re.compile(r"(?:^|\.)myworkdayjobs\.com$|(?:^|\.)myworkday\.com$", re.I)),
    ("icims", re.compile(r"(?:^|\.)icims\.com$|(?:^|\.)careers-\w+\.icims\.com$", re.I)),
    ("sapsf", re.compile(r"(?:^|\.)sapsf\.com$|(?:^|\.)careersearch\.sap\.com$", re.I)),
)

# Boards whose application form lives on a derived URL rather than the posting page.
# Both verified against live postings (Dec 2026): Lever serves the form at
# `<posting>/apply`; Ashby's is `<posting>/application` — **not** `/__apply__`, which
# answers 404 and once got a live posting recorded as deleted because of it.
# Workable's posting page hides its form behind an "Application" tab under a cookie
# modal; `<posting>/apply/` serves the form itself (also from the short `/j/<code>`
# form, which redirects to `/<company>/j/<code>/apply`) — verified Dec 2026.
_APPLY_SUFFIX = {
    "lever": "/apply",
    "ashby": "/application",
    "hibob": "/apply",
    "workable": "/apply/",
}

# Text the engine clicks to reveal a form when the URL alone is not enough.
_APPLY_BUTTON = {
    # Lever renders its form at <posting>/apply and Ashby's at <posting>/application;
    # on both, the posting page's button is an <a> whose href is exactly that, so the
    # same table entry doubles as the reveal click.
    "lever": 'a:has-text("Apply"), a[data-qa="submit-application-button"], '
    'a[href$="/apply"], button:has-text("Apply")',
    "ashby": 'a:has-text("Apply for this Job"), a[href$="/application"], '
    'div[data-testid="apply-button"] button, button:has-text("Apply")',
    "greenhouse": 'a[data-type="greenhouse-job-board-apply"], a[href*="greenhouse.io/job_applications"], '
    'a:has-text("Apply now"), a:has-text("Apply for this position"), button:has-text("Apply")',
    "personio": 'a:has-text("Apply now"), a[href*="#apply"], button:has-text("Apply"), '
    'a.apply-link, a[href*="/application/start"]',
    "recruitee": 'a:has-text("Apply"), a[href$="/c/new"], button:has-text("Apply")',
    "smartrecruiters": 'a:has-text("Apply now"), button:has-text("Apply"), a[href*="/apply"]',
    "workable": 'button:has-text("Apply now"), a:has-text("Apply now"), '
    '[data-ui="application-form-tab"], a:has-text("Application")',
    "workday": 'button:has-text("Apply"), a:has-text("Apply"), a[href*="apply"]',
    "teamtailor": 'a:has-text("Apply"), a[data-track-action="apply"]',
    "join": 'a:has-text("Apply"), button:has-text("Apply")',
    "bamboo": 'a:has-text("Apply now"), a[href*="/apply"]',
    "breezy": 'a:has-text("Apply"), a[href*="/apply"]',
    "icims": 'a:has-text("Apply for this job online"), a:has-text("Apply"), button:has-text("Apply for")',
    "sapsf": 'a:has-text("Apply"), button:has-text("Apply")',
    "jobvite": 'a:has-text("Apply"), a[href*="ApplyJob"]',
    # the tab is the reveal: it swaps in the form and rewrites the URL to <posting>/apply
    "hibob": '[role="tab"]:has-text("Application"), a:has-text("Application"), '
    'a:has-text("Apply"), button:has-text("Apply")',
}

_APPLY_PATH_RE = re.compile(r"/(apply|__apply__|job_applications/new|application)\b", re.I)
# Jobvite's posting page and its form are different query strings on the same script.
_JOBVITE_FORM = "ApplyJob.aspx"


def detect(url: str) -> str:
    """Provider name for a URL ('' when the host is not a known board)."""
    host = (urlsplit(url).netloc or "").lower()
    if not host:
        return ""
    for name, rx in _PROVIDERS:
        if rx.search(host):
            return name
    if "myworkday" in host or "wd" in host.split(".")[0][:4] and "workday" in host:
        return "workday"
    return ""


def known_providers() -> tuple:
    return tuple(name for name, _ in _PROVIDERS)


def apply_url(url: str, provider: str = "") -> str:
    """The URL holding the application form for a posting URL.

    Idempotent: feeding it an already-derived apply URL returns it unchanged. Unknown
    providers and query-string boards (Jobvite) come back untouched for the engine to
    drive by clicking.
    """
    provider = provider or detect(url)
    if not provider:
        return url
    if provider == "jobvite":
        # …/CompanyJobs/Job.aspx?c=…&j=… → …/CompanyJobs/ApplyJob.aspx?c=…&j=…
        parts = urlsplit(url)
        if _JOBVITE_FORM in parts.path:
            return url
        if parts.path.rstrip("/").endswith(".aspx"):
            head = parts.path.rsplit("/", 1)[0]
            return urlunsplit(
                (parts.scheme, parts.netloc, f"{head}/{_JOBVITE_FORM}", parts.query, "")
            )
        return url
    suffix = _APPLY_SUFFIX.get(provider)
    if not suffix:
        return _strip_trackers(url)
    if _APPLY_PATH_RE.search(urlsplit(url).path):
        return _strip_trackers(url)
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, path + suffix, "", ""))


def apply_button_selector(provider: str) -> str:
    """CSS/`:has-text` selector for the button that reveals the form ('' = none known)."""
    return _APPLY_BUTTON.get(provider or "", "")


def _strip_trackers(url: str) -> str:
    """Drop utm/source params: boards key sessions on them and a stale one can 404 the form."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    kept = [
        kv
        for kv in parts.query.split("&")
        if kv
        and not re.match(
            r"(utm_|ga_|gclid|ref|referral|gh_src|src=|lever-|workday_ctx|_hs|fbclid|source)",
            kv,
            re.I,
        )
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(kept), ""))
