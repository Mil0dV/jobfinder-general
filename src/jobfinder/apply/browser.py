"""One shared browser session for auto-apply, with the affordances career sites expect.

Auto-apply has to behave like a person at a keyboard: most employer boards sit behind
AWS-WAF/Cloudflare challenges that reject the default Playwright fingerprint outright
(Adzuna's click-through and half the ATS pages tested respond with a JS challenge or a
403 to the stock build). Hence the anti-detection args, a real Chrome UA, and a
persistent profile in `.jobfinder_apply_profile/` (like the UWV/WTTJ sources) so ATS
cookies and any one-time login survive between runs.

`open_context()` is the entry point; `follow_outbound()` rides a redirect chain whose
target only a JS engine can reach (WAF challenge → employer site); `detect_gate()`
names whatever is standing in the way so the caller can refuse instead of flailing.
"""

import contextlib
import json
import os
import re
import sys
import time
from urllib.parse import urlsplit

from jobfinder.config.paths import PROJECT_ROOT

PROFILE_DIR = str(PROJECT_ROOT / ".jobfinder_apply_profile")
CAPTURE_FILE = str(PROJECT_ROOT / ".jobfinder_apply_capture.jsonl")

# A real Chrome on a real Linux desktop. Keep in sync with the Chromium Playwright ships.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/153.0.0.0 Safari/537.36"
)
_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled", "--no-first-run"]
# The single biggest tell: navigator.webdriver === true.
_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en', 'de', 'nl']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""

# What stands between us and a fillable form, in the order worth checking.
_GATES = (
    ("captcha", re.compile(r"recaptcha|hcaptcha|cf-turnstile|geetest|perfekt\.me", re.I)),
    ("cloudflare", re.compile(r"challenge-platform|cf-chl|/cdn-cgi/l/chl|cf_clearance", re.I)),
    ("login", re.compile(r"/(login|signin|sign-in|sso|auth(o)?)\b", re.I)),
)
_STATIC_EXT = (".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".woff", ".woff2")
_NOISE_HOSTS = ("google", "gstatic", "doubleclick", "segment", "sentry", "datadog", "amplitude")


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit(
            "Playwright is not installed. Run:\n"
            "  uv sync --extra apply --extra dev && uv run playwright install chromium\n"
            "  (uv sync prunes extras you don't list — include the ones you need)"
        )
    return sync_playwright


def session_available() -> bool:
    """True when Playwright and its Chromium are importable/present."""
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


def _shape(value, depth=0):
    """Structure of a JSON value without its content — API reconnaissance, no personal data."""
    if isinstance(value, dict):
        if depth >= 3:
            return "{…}"
        return {k: _shape(v, depth + 1) for k, v in list(value.items())[:25]}
    if isinstance(value, list):
        return [f"len={len(value)}", _shape(value[0])] if value else []
    return type(value).__name__


def _request_body(req) -> str | None:
    """The request body as text, or a marker for a binary one — never an exception.

    Playwright's `post_data` decodes as UTF-8 and raises on a gzip-compressed body
    (Workable's telemetry, Dec 2026: `0x8b` is the gzip magic's second byte). Raised
    inside an event handler, that traceback printed straight over the TUI.
    """
    try:
        return (req.post_data or "")[:20000] or None
    except (UnicodeDecodeError, ValueError):
        pass
    try:
        raw = req.post_data_buffer or b""
    except Exception:
        return None
    return f"<binary {len(raw)} bytes>" if raw else None


def _log_response(response, out):
    """Append one XHR/fetch (URL, request body, response *shape*) — never headers/cookies.

    Same re-discovery trick as the UWV/WTTJ sources: if an ATS ever exposes a plain
    JSON apply endpoint, this file is how we find it without a man-in-the-middle.
    """
    req = response.request
    if req.resource_type not in ("xhr", "fetch"):
        return
    parts = urlsplit(req.url)
    if parts.path.lower().endswith(_STATIC_EXT) or any(n in parts.netloc for n in _NOISE_HOSTS):
        return
    entry = {
        "method": req.method,
        "url": f"{parts.scheme}://{parts.netloc}{parts.path}"
        + (f"?{parts.query}" if parts.query else ""),
        "status": response.status,
        "request_body": _request_body(req),
    }
    try:
        entry["response_shape"] = _shape(response.json())
    except Exception:
        entry["response_shape"] = None
    out.write(json.dumps(entry, ensure_ascii=False) + "\n")
    out.flush()


def _safe_log_response(response, out):
    """Capture is reconnaissance: a failure must never surface. Playwright prints an
    event handler's exception as a traceback — straight over the TUI."""
    try:
        _log_response(response, out)
    except Exception:
        pass


@contextlib.contextmanager
def open_context(headless: bool = True, capture: bool = False, slow_mo: int = 0):
    """A Chromium context with the persistent apply profile; yields the context.

    `slow_mo` and `headless=False` exist for the iteration loop: watching a fill go
    wrong on a new ATS is faster than reading a screenshot afterwards.
    """
    sync_playwright = _require_playwright()
    os.makedirs(PROFILE_DIR, exist_ok=True)
    with sync_playwright() as p:
        browser = None
        try:
            browser = p.chromium.launch(
                channel="chromium",
                headless=headless,
                slow_mo=slow_mo,
                args=_LAUNCH_ARGS,
                ignore_default_args=["--enable-automation"],
            )
        except Exception:
            # Only the headless-shell build can be missing; the headed channel always works.
            browser = p.chromium.launch(
                headless=headless,
                slow_mo=slow_mo,
                args=_LAUNCH_ARGS,
                ignore_default_args=["--enable-automation"],
            )
        ctx = browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            timezone_id=os.getenv("JOBFINDER_TZ", "Europe/Zurich"),
            viewport={"width": 1366, "height": 900},
            accept_downloads=True,
            # Persistent-ish: ATS cookies (Greenhouse session, Lever tokens) survive
            # via storage_state, so a board that once accepted us keeps accepting us.
            storage_state=_storage_state() or None,
        )
        ctx.set_default_timeout(20000)
        ctx.set_default_navigation_timeout(60000)
        ctx.add_init_script(_INIT_SCRIPT)
        out = open(CAPTURE_FILE, "a", encoding="utf-8") if capture else None
        if out:
            ctx.on("response", lambda r: _safe_log_response(r, out))
        try:
            yield ctx
        finally:
            if out:
                out.close()
            try:
                _save_storage_state(ctx)
            except Exception:
                pass
            ctx.close()
            browser.close()


def state_path() -> str:
    return os.path.join(PROFILE_DIR, "storage_state.json")


def _storage_state() -> dict | None:
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _save_storage_state(ctx):
    os.makedirs(PROFILE_DIR, exist_ok=True)
    ctx.storage_state(path=state_path())


def watch_status(page):
    """Start recording main-document statuses on `page`, once. Idempotent, because a
    popup handed over by `_reveal_form` is a fresh page that was never hooked.

    The closure is created per page (not late-binding a shared variable), so a later
    rebind of the engine's `page` cannot make one page report another's status.
    """
    if getattr(page, "_jobfinder_hooked", False):
        return page
    page.on("response", lambda r: note_status(page, r))
    page._jobfinder_hooked = True
    return page


def new_page(ctx):
    """A page with the noise blocked (analytics/fonts) — faster, fewer 5xx hangs."""
    page = ctx.new_page()
    page.set_default_timeout(20000)
    page.set_default_navigation_timeout(60000)
    return page


def goto(page, url: str, wait: float = 1.5) -> str:
    """Navigate with the settle a JS board needs; never raises on a slow ad script."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        if "net::ERR_" not in str(e) and "Timeout" not in type(e).__name__:
            raise
    quiet(page, wait)
    return page.url


def quiet(page, seconds: float = 1.5):
    """Wait out JS, then idle network activity for a moment (best effort)."""
    page.wait_for_timeout(int(seconds * 1000))
    try:
        page.wait_for_load_state("networkidle", timeout=int(seconds * 1500))
    except Exception:
        pass


def follow_outbound(
    page, url: str, keep_hosts: list[str], timeout_s: int = 45, stop_re=None
) -> str:
    """Ride a JS/WAF-gated redirect out of `keep_hosts` and return the URL we landed on.

    Adzuna's click-through answers 202 with an AWS-WAF challenge page that only a real
    browser solves — a plain HTTP client just sees the challenge forever. The chain
    settles in 3-8s; poll until the URL leaves the aggregator's own hosts.

    `stop_re` names a dead end on the aggregator itself (Adzuna's account wall): once the
    URL matches it, waiting longer cannot help, so the URL is returned at once.
    """
    deadline = time.time() + timeout_s
    goto(page, url, wait=2.0)
    while time.time() < deadline:
        host = (urlsplit(page.url).netloc or "").lower()
        if not any(host == h or host.endswith("." + h) for h in keep_hosts):
            quiet(page, 1.5)
            return page.url
        if stop_re is not None and stop_re.search(page.url):
            return page.url
        # A challenge page reloads itself; keep poking it until it lets us through.
        # query_selector raises when the page navigates mid-evaluation (WAF reload,
        # a redirect chain) — losing the moment is not a failure, keep polling.
        try:
            if page.query_selector("#challenge-container, .cf-turnstile, input[type=submit]"):
                try:
                    btn = page.query_selector("input[type=submit], button[type=submit]")
                    if btn:
                        btn.click(timeout=3000)
                except Exception:
                    pass
        except Exception:
            pass
        page.wait_for_timeout(2000)
    return page.url


# Consent banners: decline, never accept — nothing in an application needs tracking
# cookies, and a modal left open intercepts every click the fill makes (Workable's
# covers the whole page). Known vendor controls first, then button text.
_COOKIE_DECLINE_SEL = (
    '[data-ui="cookie-consent-decline"], #onetrust-reject-all-handler, '
    "#CybotCookiebotDialogBodyButtonDecline, .cky-btn-reject, "
    "button[data-testid='uc-deny-all-button'], #didomi-notice-disagree-button"
)
_COOKIE_DECLINE_TEXT = re.compile(
    r"^\s*(decline|reject)(\s+all)?(\s+(optional\s+)?cookies)?\s*$"
    r"|^\s*(only\s+)?(strictly\s+)?necessary(\s+cookies)?(\s+only)?\s*$"
    r"|^\s*alle\s+ablehnen\s*$|^\s*ablehnen\s*$|^\s*nur\s+notwendige(\s+cookies)?\s*$"
    r"|^\s*(alles\s+)?weigeren\s*$|^\s*tout\s+refuser\s*$|^\s*refuser\s*$",
    re.I,
)


# A bare "Decline" may be the application's own data-processing consent, which must
# never be refused on the candidate's behalf: the text fallback only fires inside a
# banner that talks about cookies.
_IN_COOKIE_BANNER_JS = """(el) => {
  for (let n = el.parentElement, i = 0; n && i < 6; n = n.parentElement, i++) {
    if (/cookie/i.test(n.innerText || '')) return true;
  }
  return false;
}"""


def dismiss_cookies(page) -> bool:
    """Close a cookie-consent banner by declining it. True when something was clicked."""
    try:
        for node in page.query_selector_all(_COOKIE_DECLINE_SEL):
            if node.is_visible():
                node.click(timeout=3000)
                page.wait_for_timeout(500)
                return True
        for node in page.query_selector_all("button, a[role=button]")[:120]:
            if (
                node.is_visible()
                and _COOKIE_DECLINE_TEXT.search(node.inner_text() or "")
                and node.evaluate(_IN_COOKIE_BANNER_JS)
            ):
                node.click(timeout=3000)
                page.wait_for_timeout(500)
                return True
    except Exception:
        pass
    return False


def detect_gate(page) -> str:
    """What is blocking us: 'captcha' | 'cloudflare' | 'login' | 'blocked' | ''."""
    try:
        url = (page.url or "").lower()
        blob = url + " " + (page.title() or "")
        if _visible_captcha(page):
            return "captcha"
        if _GATES[1][1].search(blob):
            return "cloudflare"
        if _GATES[2][1].search(url):
            return "login"
        status = getattr(page, "_jobfinder_status", None)
        if status in (401, 403, 429):
            return "blocked"
    except Exception:
        pass
    return ""


_CAPTCHA_SEL = (
    ".g-recaptcha, .h-captcha, .cf-turnstile, iframe[src*='recaptcha'], "
    "iframe[src*='hcaptcha'], iframe[src*='challenges.cloudflare']"
)
# An invisible-widget captcha (Lever/SmartRecruiters use hCaptcha in invisible mode: a
# zero-height div plus a hidden `h-captcha-response` input) scores us silently and never
# asks for a human, so refusing on its presence would block every job on that board.
# Only a widget with real pixels — the "I'm not a robot" box, a turnstile card — means
# a person has to click it.
_CAPTCHA_MIN_HEIGHT = 25


# Hosts that serve a human-check widget's frame.
_CAPTCHA_FRAME_HOSTS = ("challenges.cloudflare.com", "hcaptcha.com", "google.com/recaptcha",
                        "recaptcha.net")  # fmt: skip


def _visible_captcha(page) -> bool:
    for node in page.query_selector_all(_CAPTCHA_SEL):
        try:
            box = node.bounding_box() or {}
            if node.is_visible() and (box.get("height") or 0) >= _CAPTCHA_MIN_HEIGHT:
                return True
        except Exception:
            continue
    # Cloudflare's Turnstile mounts its iframe in a *closed* shadow root, which no CSS
    # selector reaches (Workable raises one on submit, Dec 2026). Playwright tracks every
    # frame regardless, so look at the frames themselves.
    for frame in getattr(page, "frames", []) or []:
        try:
            if not any(h in (frame.url or "") for h in _CAPTCHA_FRAME_HOSTS):
                continue
            el = frame.frame_element()
            box = el.bounding_box() or {}
            if el.is_visible() and (box.get("height") or 0) >= _CAPTCHA_MIN_HEIGHT:
                return True
        except Exception:
            continue
    return False


def note_status(page, response):
    """Remember the main-document status for detect_gate()."""
    if response and response.request.resource_type == "document":
        try:
            page._jobfinder_status = response.status
        except Exception:
            pass


def screenshot(page, path: str) -> str:
    """Evidence for the iteration loop; never fatal."""
    try:
        page.screenshot(path=path, full_page=False)
        return path
    except Exception:
        return ""
