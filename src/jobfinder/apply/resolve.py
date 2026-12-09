"""From a saved job URL to the employer's actual application page.

Every source stores a different thing under ``url``, and only some of them are the
employer's own page:

* **Adzuna** (by far the biggest supplier of general roles) stores its
  ``redirect_url``. ``/details/<id>`` is a readable posting page whose green Apply
  button points at ``/land/ad/<id>?aztt=…`` — an AWS-WAF-gated click-through that
  403s or loops its JS challenge for plain HTTP clients and only resolves in a real
  browser. ``browser.follow_outbound`` rides it out and lands on e.g.
  ``jobs.lever.co/jobgether/…`` or ``www.job-room.ch/job-search/…``.
  Some postings are Adzuna **Easy Apply** instead: the button points at
  ``/details/<id>/apply``, which lands on ``/authenticate/register`` — Adzuna's own
  form behind an Adzuna account (seen Dec 2026 on Deep Science Ventures). Those, and a
  click-through that never leaves Adzuna, fall back to the same role on the employer's
  own ATS board (``employer_posting``), found the way the LinkedIn-network search
  finds a company's board.
* **Arbeitnow** stores its own Laravel page. The feed's ``how_to_apply`` field is
  empty for essentially every posting and the page exposes nothing but the company's
  homepage, so there is no apply URL to recover — reported as ``unsupported``.
* **RemoteOK / direct ATS links** already carry the apply link on the page, or *are*
  the posting.

So the resolver is one browser path with escalating strategies:

1. The URL is already a known ATS posting → derive the apply URL (``providers``).
2. Follow the aggregator click-through (Adzuna) out of its own hosts.
3. The aggregator dead-ends (Adzuna Easy Apply) → the same title on the employer's
   own ATS board, matched exactly — never a near-miss title.
4. Scan the page for the most apply-like external link.
5. Nothing credible → ``unsupported`` (never invent a URL).
"""

import re
from urllib.parse import urljoin, urlsplit

from jobfinder.apply import browser, providers

# Hosts that only ever redirect somewhere else, and what to exclude while escaping them.
_AGGREGATOR_HOSTS = {
    "adzuna.ch": ("adzuna", "adzuna.com"),
    "www.adzuna.ch": ("adzuna", "adzuna.com"),
    "adzuna.com": ("adzuna",),
    "www.adzuna.com": ("adzuna",),
    "adzuna.nl": ("adzuna",),
    "www.adzuna.nl": ("adzuna",),
    "adzuna.de": ("adzuna",),
    "www.adzuna.de": ("adzuna",),
    "adzuna.co.uk": ("adzuna",),
    "www.adzuna.co.uk": ("adzuna",),
    "arbeitnow.com": ("arbeitnow",),
    "www.arbeitnow.com": ("arbeitnow",),
    "arbeitnow.ch": ("arbeitnow",),
    "www.arbeitnow.ch": ("arbeitnow",),
    "arbeitnow.fr": ("arbeitnow",),
    "www.arbeitnow.fr": ("arbeitnow",),
    "arbeitnow.nl": ("arbeitnow",),
    "www.arbeitnow.nl": ("arbeitnow",),
    "remoteok.com": ("remoteok",),
}

# Text that makes a link an application, strongest first.
_APPLY_TEXT_RE = re.compile(
    r"^\s*(apply(?:\s+(?:now|online|directly|for\s+this\s+(?:job|position))?|)\b"
    r"|bewerb(?:en|ung(?:\s+abschicken)?)"
    r"|sollicite(r|ren)\b|postule[rt]\b|je\s+(?:postule|m'engage)"
    r"|apply\s*→|apply\s*$)\s*$",
    re.I,
)
_APPLY_HREF_RE = re.compile(
    r"/(apply|applicant|application|apply-now|applyforjob|bewerben|solliciter)(?:[/\b?#]|$)", re.I
)
# Careers-site noise that is never the application itself.
_DEAD_TEXT_RE = re.compile(
    r"privacy|cookie|terms|linkedin|twitter|facebook|instagram|google|review|donat|share|newsletter|jobs?\s*$|life[- ]at|benefit|culture|team\b",
    re.I,
)
_ADZUNA_APPLY_SEL = 'a[data-js="apply"], a:has-text("Apply")'
# Adzuna's own account wall: where an Easy Apply button (`/details/<id>/apply`) lands
# when not signed in. Nothing past it is reachable without an Adzuna account.
_ADZUNA_WALL_RE = re.compile(r"/authenticate(?:/|\?|$)", re.I)


def aggregator_of(url: str) -> str:
    """'adzuna' | 'arbeitnow' | 'remoteok' | '' for a saved job URL."""
    host = (urlsplit(url).netloc or "").lower()
    hit = _AGGREGATOR_HOSTS.get(host)
    if hit:
        return hit[0]
    for known, (name, *_) in _AGGREGATOR_HOSTS.items():
        if host.endswith(known):
            return name
    return ""


def is_supported_source(job: dict) -> bool:
    """Would auto-apply know how to reach a form for this job *without looking*?

    Queue policy, deliberately conservative: a known ATS board, or a known aggregator
    whose click-through/link-out `resolve()` can follow. An arbitrary employer domain
    might well have a fillable form, but the queue must not browse a hundred posting
    pages to find out. For a job the candidate named, see `reachable_url`.
    """
    url = job.get("url") or ""
    if not url.startswith("http"):
        return False
    if providers.detect(url):
        return True
    source = aggregator_of(url)
    # Arbeitnow is an aggregator in name only: it re-hosts the posting and links
    # nothing but the company homepage, so `resolve()` can only ever answer
    # `unsupported` there. Measured on the saved general roles (Dec 2026): 5 of 5
    # postings had no external apply link. Keeping it queued costs a browser session
    # per job to reach a verdict we already have; `/autoapply <job>` still tries it.
    return source != "" and source not in _NO_FORM_AGGREGATORS


# Aggregators we have tried and know end in `unsupported`.
_NO_FORM_AGGREGATORS = ("arbeitnow",)


def reachable_url(job: dict) -> bool:
    """Is there a page we can open at all? The per-job gate: `resolve()` has a generic
    path that treats any other host as the employer's own posting page, so only a
    missing or non-web URL (a `mailto:` posting, a saved row with no link) is hopeless.
    """
    return (job.get("url") or "").startswith("http")


def resolve(page, job: dict, timeout_s: int = 45) -> dict:
    """Open `job`'s URL in `page` and return what we found.

    ``{"status": "ready"|"unsupported", "url": str, "posting": str, "derived": bool,
    "provider": str, "via": str, "reason": str}`` — ``url`` is the page holding the
    application form (possibly a derived apply URL the engine navigates to), ``posting``
    is the employer's posting page we actually reached, and ``derived`` says whether
    ``url`` was *built* from it. The engine needs that distinction: a 404 on a URL we
    invented is evidence about our guess, never about the posting — and treating it as
    evidence deletes a live job from every deck.
    """
    url = job.get("url") or ""
    host = (urlsplit(url).netloc or "").lower()

    def ready(landing: str, final: str, provider: str, via: str) -> dict:
        return {
            "status": "ready",
            "url": final,
            "posting": landing,
            "derived": final.rstrip("/") != landing.rstrip("/"),
            "provider": provider,
            "via": via,
            "reason": "",
        }

    # 1. The stored URL is already the employer's posting.
    provider = providers.detect(url)
    if provider:
        return ready(url, providers.apply_url(url, provider), provider, "direct")

    source = aggregator_of(url)
    if not source:
        # Unknown host: treat it as the employer's own page and let the generic
        # engine look for a form — half of them will have one.
        browser.goto(page, url)
        return ready(page.url, page.url, providers.detect(page.url), "unknown-host")

    if source == "adzuna":
        landed = _follow_adzuna(page, url, host)
        provider = providers.detect(landed)
        if landed and not aggregator_of(landed):
            final = providers.apply_url(landed, provider) if provider else landed
            return ready(landed, final, provider, "adzuna-clickthrough")
        # Still on Adzuna: an Easy Apply posting (Adzuna's own form, behind an Adzuna
        # account) or a click-through that went nowhere. The employer usually posts the
        # same role on its own board, where the application goes in directly.
        easy_apply = bool(landed and _ADZUNA_WALL_RE.search(landed))
        hit = employer_posting_hit(job)
        if hit:
            own = hit["url"]
            provider = providers.detect(own)
            browser.goto(page, own)
            found = ready(own, providers.apply_url(own, provider), provider, "employer-board")
            # The board's own location beats the aggregator's: Adzuna filed this DSV
            # role under "Schweiz", the posting says Berlin — and the letter believed Adzuna.
            found["posting_location"] = hit["location"]
            return found
        company = job.get("company") or "the employer"
        reason = (
            "Adzuna Easy Apply posting (Adzuna's own form, behind an Adzuna account) and "
            f"no matching posting on {company}'s own job board — apply by hand"
            if easy_apply
            else "Adzuna click-through never left adzuna (expired posting or bot wall), "
            f"and no matching posting on {company}'s own job board"
        )
        return {
            "status": "unsupported",
            "url": landed or url,
            "posting": landed or url,
            "derived": False,
            "provider": "",
            "via": "adzuna-easy-apply" if easy_apply else "adzuna-clickthrough",
            "reason": reason,
        }

    if source == "arbeitnow":
        link = _best_apply_link(page, url, host)
        if link:
            return ready(link, link, providers.detect(link), "page-scan")
        return {
            "status": "unsupported",
            "url": url,
            "posting": url,
            "derived": False,
            "provider": "",
            "via": "arbeitnow",
            "reason": "arbeitnow hosts the posting itself and links only the company "
            "homepage — no application page to automate (apply by hand)",
        }

    # remoteok and any other aggregator: apply link on the page.
    link = _best_apply_link(page, url, host)
    if link:
        return ready(link, link, providers.detect(link), "page-scan")
    return {
        "status": "unsupported",
        "url": url,
        "posting": url,
        "derived": False,
        "provider": "",
        "via": source,
        "reason": f"{source}: no external application link found on the posting",
    }


def _follow_adzuna(page, url: str, host: str) -> str:
    """Adzuna ``/details/<id>`` → click-through → the employer's page."""
    landing = url
    if "/details/" in url:
        browser.goto(page, url)
        try:
            link = page.wait_for_selector(_ADZUNA_APPLY_SEL, timeout=10000)
            href = link.get_attribute("href") if link else None
            landing = urljoin(url, href) if href else url
        except Exception:
            landing = url
    elif "/land/ad/" not in url:
        browser.goto(page, url)
    # Keep the aggregator's own hosts out of the result; the WAF challenge resolves
    # only in the browser, so this needs a couple of seconds and a poke or two.
    keep = [h for h in (host, *(host.split(".")[-2:])) if h]
    keep = list(
        dict.fromkeys(
            [
                "adzuna.com",
                "adzuna.ch",
                "adzuna.nl",
                "adzuna.de",
                "adzuna.co.uk",
                "adzuna.fr",
                "adzuna.es",
                "adzuna.it",
                "adzuna.be",
                "adzuna.at",
                host,
            ]
        )
    )
    return browser.follow_outbound(
        page, landing, [h for h in keep if h], timeout_s=45, stop_re=_ADZUNA_WALL_RE
    )


# Gender/inclusion tags that boards append inconsistently to the same title.
_TITLE_TAG_RE = re.compile(
    r"\((?:[mwfdx]\s*/\s*){1,3}[mwfdx]\*?\)|\((?:all\s+genders?|gn|w/m/d|m/w/d|f/m/d|m/f/d)\)",
    re.I,
)


def _norm_title(title: str) -> str:
    title = _TITLE_TAG_RE.sub(" ", (title or "").lower())
    return " ".join(re.sub(r"[^\w]+", " ", title).split())


def employer_posting(job: dict) -> str:
    """The URL of the same role on the employer's own ATS board, or ''."""
    hit = employer_posting_hit(job)
    return hit["url"] if hit else ""


def employer_posting_hit(job: dict) -> dict | None:
    """``{"url", "location"}`` of the same role on the employer's own ATS board, or None.

    The title must match exactly once normalized (case, punctuation, gender tags):
    one employer often posts sibling roles that differ by a single word — Deep Science
    Ventures lists "Co-Founder/CTO" and "Co-Founder/CSO" for the same venture — and a
    fuzzy match would file the application for the wrong one. Only a URL on a known
    ATS counts, so a careers-page scrape that could only offer the careers index is
    never mistaken for the posting.
    """
    company, title = (job.get("company") or "").strip(), _norm_title(job.get("title", ""))
    if not company or not title:
        return None
    try:
        from jobfinder.sources import connections

        postings = connections.board_postings(
            connections.company_key(company), company, job.get("title", "")
        )
    except Exception:
        return None
    hits = []
    for p in postings or []:
        link = p.get("url") or ""
        if _norm_title(p.get("title", "")) == title and providers.detect(link):
            if link not in [h["url"] for h in hits]:
                hits.append({"url": link, "location": (p.get("location") or "").strip()})
    if not hits:
        return None
    # Same title in several cities: the one in the saved job's location, else the first.
    where = (job.get("location") or "").lower()
    for h in hits:
        loc = h["location"].lower()
        if where and loc and (loc in where or where in loc):
            return h
    return hits[0]


def _best_apply_link(page, page_url: str, host: str) -> str:
    """The most application-looking external link on an aggregator's posting page."""
    browser.goto(page, page_url)
    candidates = []
    try:
        anchors = page.query_selector_all("a[href^='http']")
    except Exception:
        return ""
    for a in anchors[:250]:
        try:
            href = a.get_attribute("href") or ""
            text = (a.inner_text() or "").strip()[:80]
        except Exception:
            continue
        target = (urlsplit(href).netloc or "").lower()
        if not target or host in target or _DEAD_TEXT_RE.search(text):
            continue
        score = 3 if _APPLY_TEXT_RE.search(text) else (2 if _APPLY_HREF_RE.search(href) else 0)
        if score:
            candidates.append((score, href))
    if not candidates:
        return ""
    candidates.sort(key=lambda c: -c[0])
    return candidates[0][1]
