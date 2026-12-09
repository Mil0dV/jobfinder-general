"""Decide what value goes into every application-form field.

One fast-tier LLM call proposes an answer per field from the candidate dossier
(``apply_identity.json`` + the resume + the generated cover letter); deterministic
rules in :func:`identity_overrides` then win over whatever the model proposed, so a
broken, rate-limited or absent LLM still produces a correct partial form. Nothing
here touches a browser: it consumes the flat field dicts from
:mod:`jobfinder.apply.form` and hands back ``{index: answer}``.

An answer is always the full dict ``{action, value, options, document, confidence,
reason, files}``. ``action`` is one of ``fill`` (free text), ``check``/``uncheck``
(booleans and radio groups), ``question`` (needs the human — blocks submission),
``skip`` (leave it alone) or ``file`` (upload: ``document`` names the kind and ``files``
carries every known document path, so the engine can pick one that ``file_accept``
takes). The engine refuses to submit while :func:`unresolved_required` finds gaps,
which makes the honest ``skip``/``question`` verdict more valuable than a guess.

Answer shapes are chosen so ``engine._apply`` can act on them: a select is selected by
label (``fill`` + ``options``), a radio group is ticked (``check`` + the label in
``value``, which is what its option matching reads).
"""

import json
import re

from jobfinder.apply.form import describe_fields

MAP_MODEL = "claude-haiku-4-5"  # fast + cheap; field mapping is a labelling task

_anthropic_client = None

ACTIONS = ("fill", "skip", "question", "file", "check", "uncheck")
DOCUMENTS = ("resume", "cover_letter", "none")
_MAX_VALUE = 5000  # a value longer than this is never a real form answer
_MAX_RESUME_CHARS = 6000  # prompt budget for the resume text
_MAX_LETTER_CHARS = 4000

# Structured-output schema for one form-mapping call.
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "action": {"enum": list(ACTIONS)},
                    "value": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                    "document": {"enum": list(DOCUMENTS)},
                    "confidence": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["index", "action", "confidence", "reason"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answers"],
    "additionalProperties": False,
}

# The instructions every mapping call carries. Ordered so the refusals come first:
# inventing a date of birth is far worse than leaving a field blank.
_RULES = """\
Rules — follow every one:
- Return one entry per field index listed above, and address every visible field.
- `fill` for free text, `check`/`uncheck` for checkboxes, `file` for uploads (set
  `document` to "resume" or "cover_letter"; only ever upload a document listed above).
- For a select or radio field use `fill` with `options` set to the EXACT option
  label(s) copied from the field list (an empty string means "leave the placeholder").
- Never invent facts. Dates of birth, salary numbers, work-permit / visa /
  sponsorship status, gender, nationality, race, references, start dates, "how many
  years" and anything else absent from the dossier: `action:"question"`, empty value.
- If a stored answer above (the answer bank or the stored-question list) is a
  distinctive substring match for the question, use that answer VERBATIM.
- Open free-text questions ("why this company", "what interests you", "anything
  else", "how do you meet the requirements") get a 2-5 sentence answer in the
  candidate's own voice, built only from resume facts. `confidence:2` only when
  specific resume evidence backs it, otherwise 1.
- `confidence:0` whenever you are guessing — an honest low score is useful, a
  confident guess is not.
- Captcha / "I'm not a robot" / sign-in-with (Google, LinkedIn, SSO, OAuth) /
  password / one-time-code fields: `skip` with a reason. Never answer them.
- A headline field (one line, at most 90 characters or the field's limit) is distilled
  from the candidate's professional statement and resume, positioned for THIS role: say
  what the candidate *is* that this employer wants (e.g. a technical founder for a
  founder/CTO role). Never lead with their current job title, never a "|"-separated
  list of skills. `confidence:1`.
- A summary / "about me" field that reaches you (the statement did not fit): condense
  the professional statement to the field's limit, keeping its facts and voice.
- Never put markdown, bullets or headings inside `value` — it goes into an `<input>`.
  One line only, unless the field is a textarea.
- Keep `reason` to one short line: where the value came from, or what is missing."""


# Short self-description fields. A summary is the resume's professional statement — the
# candidate's own words — unless the dossier has `answers.summary`. A headline is the
# dossier's `answers.headline`, else drafted per job by the model from the statement,
# under a rule in _RULES: left alone it wrote "Lead Product Analyst at South Pole |
# Product strategy, applied AI" — the current job title glued to a skill list, which
# undersells a founder applying for a CTO role. Matched on the whole (short) label, so
# "Summary of your experience with X" stays an ordinary open question.
_SELF_PITCH_LABELS = {
    "headline": "headline",
    "professional headline": "headline",
    "profile headline": "headline",
    "tagline": "headline",
    "summary": "summary",
    "professional summary": "summary",
    "profile summary": "summary",
    "about me": "summary",
    "about you": "summary",
}


def _self_pitch_answer(field: dict, identity: dict, multiline: bool, cap) -> dict | None:
    label = re.sub(r"[^a-z ]", "", _text(field.get("label")).lower()).strip()
    key = _SELF_PITCH_LABELS.get(re.sub(r"\s+", " ", label))
    if not key:
        return None
    own = _text((identity.get("answers") or {}).get(key)).strip()
    if own:
        return _answer("fill", value=_clean(own, multiline, cap), reason=f"identity answers.{key}")
    if key == "summary":
        statement = _professional_statement()
        if statement and (not cap or len(statement) <= int(cap)):
            return _answer(
                "fill",
                value=_clean(statement, multiline, cap),
                reason="resume: professional statement",
            )
    return None  # the model drafts it, under the headline/summary rules in _RULES


def _professional_statement() -> str:
    try:
        from jobfinder.documents.resume_data import get_resume_data

        return _text(get_resume_data().get("professional_statement")).strip()
    except (Exception, SystemExit):
        return ""


# --- answer helpers -----------------------------------------------------------------


def _answer(
    action: str = "skip",
    value: str = "",
    options: list | None = None,
    document: str = "none",
    confidence: int = 2,
    reason: str = "",
    files: dict | None = None,
) -> dict:
    """A complete answer dict — every key always present.

    A caller that builds an answer itself and omits `confidence` is asserting confidence
    (our rules only fire on facts we hold); an incoming answer whose `confidence` is
    present but unusable — the shape the LLM seam and merge see — scores 0, because an
    answer that did not state a score is not a confident one.

    ``files`` is carried on upload answers only: the engine picks the concrete path out
    of it (it also knows the tailored .docx siblings, which ``file_accept`` may prefer).
    """
    if action not in ACTIONS:
        action = "skip"
    if document not in DOCUMENTS:
        document = "none"
    try:
        confidence = max(0, min(2, int(confidence)))
    except (TypeError, ValueError):
        confidence = 0
    return {
        "action": action,
        "value": "" if value is None else str(value),
        "options": [str(o) for o in (options or [])],
        "document": document,
        "confidence": confidence,
        "reason": "" if reason is None else str(reason),
        "files": dict(files or {}),
    }


def _text(value) -> str:
    return "" if value is None else str(value)


def _own_hay(field: dict) -> str:
    """The field's own words: what it is called, not the section around it.

    LinkedIn's sign-up wall labels its email box "Email" under a "Join LinkedIn"
    heading; matched against the whole haystack, the LinkedIn rule won and the plan put
    a profile URL in the email box (Cotierra, Dec 2026).
    """
    parts = [
        field.get("autocomplete"),
        field.get("name"),
        field.get("id"),
        field.get("label"),
        field.get("placeholder"),
    ]
    return " ".join(p for p in (_text(p).lower() for p in parts) if p)


def _hay(field: dict) -> str:
    """Everything we can match keywords against, lowercased, one line."""
    parts = [
        field.get("autocomplete"),
        field.get("name"),
        field.get("id"),
        field.get("label"),
        field.get("placeholder"),
        field.get("hint"),
        field.get("group"),
    ]
    return " ".join(p for p in (_text(p).lower() for p in parts) if p)


_KEY_CACHE: dict = {}


def _key(needle: str) -> "re.Pattern":
    """A compiled whole-word match pattern, cached. ``a * b`` = both with a gap."""
    if needle in _KEY_CACHE:
        return _KEY_CACHE[needle]
    chunks = []
    for part in needle.split("*"):
        words = [re.escape(w) for w in part.split() if w]
        if words:
            chunks.append(r"\W+".join(words))
    body = r"\W+.*?\W+".join(chunks)
    edge = needle.strip()
    head = r"\b" if edge[:1].isalnum() else ""
    tail = "" if edge.endswith("*") else (r"\b" if edge[-1:].isalnum() else "")
    pattern = re.compile(f"{head}{body}{tail}" if body else r"(?!x)x", re.I)
    _KEY_CACHE[needle] = pattern
    return pattern


def _matches(hay: str, *needles: str) -> bool:
    """Whether any keyword occurs in `hay` as a whole word (``a * b`` = with a gap).

    Substring matching here caused real damage: "land" inside "mainland", "terms"
    inside "terms of reference", "sex" inside "sexton". Word boundaries keep the
    keyword lists readable instead of making every caller spell out the context.
    """
    return any(_key(n).search(hay) for n in needles)


def _clean(text: str, multiline: bool = False, max_length: int | None = None) -> str:
    """Make a value safe for a form control: no markdown, no stray newlines, capped.

    The cap never cuts mid-word — the last space before the limit wins, so a long
    answer degrades into a shorter readable one instead of "…enginee".
    """
    value = _text(text)
    value = re.sub(r"\*\*(.+?)\*\*", r"\1", value)  # **bold**
    value = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", value)  # __bold__
    value = re.sub(r"`([^`]*)`", r"\1", value)  # `code`
    if not multiline:
        value = re.sub(r"[ \t]*\n[ \t]*", " ", value)
        value = re.sub(r"^\s*[-*+]\s+", "", value, flags=re.M)
        value = re.sub(r"^#+\s+", "", value, flags=re.M)
        value = re.sub(r"\s{2,}", " ", value)
    value = value.strip()
    cap = max_length or _MAX_VALUE
    if len(value) > cap:
        head = value[:cap]
        cut = head.rfind(" ")
        value = head[:cut] if cut > cap * 0.5 else head
    return value.strip()


def _is_multiline(field: dict) -> bool:
    return field.get("tag") == "textarea" or field.get("type") == "textarea"


def _is_option_field(field: dict) -> bool:
    return field.get("type") in ("select-one", "select-multiple", "radio")


def _is_boolean_field(field: dict) -> bool:
    return field.get("type") == "checkbox"


def _is_text_input(field: dict) -> bool:
    """A free-text-ish control we may type a value into."""
    if field.get("tag") == "textarea":
        return True
    return field.get("type") in (
        "text",
        "email",
        "tel",
        "url",
        "number",
        "date",
        "time",
        "search",
        "",
    )


def _option_labels(field: dict) -> list:
    return [_text(o.get("label")) for o in (field.get("options") or [])]


def _norm_opt(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _text(text).lower()).strip()


# Options like "Select an option…" are never an answer.
_PLACEOPTION = re.compile(r"^(?:select|choose|please|type|search|none of|n/?a)\b")


def _match_option(field: dict, wanted: list) -> str:
    """The field's option label that best matches one of `wanted` texts, else "".

    Exact-normalised first, then containment either way — boards write "Switzerland",
    "CH" and "Switzerland (Zürich)" for the same country. Placeholder options
    ("Select…", "—") and short substrings are skipped: "no" must not be claimed by a
    value that merely contains it ("know", "Antwerp").
    """
    labels = [lab for lab in _option_labels(field) if lab]
    keys = [_norm_opt(w) for w in wanted if _text(w).strip()]
    keys = [k for k in keys if k]
    if not labels or not keys:
        return ""
    norms = [_norm_opt(lab) for lab in labels]
    for k in keys:
        for label, norm in zip(labels, norms):
            if norm and norm == k:
                return label
    for k in keys:
        for label, norm in zip(labels, norms):
            if not norm or _PLACEOPTION.match(norm):
                continue
            short, long_ = sorted((norm, k), key=len)
            if len(short) >= 3 and long_.startswith(short):
                return label
    return ""


def _identity_value(identity: dict, *keys: str) -> str:
    """First non-empty flat identity value for any of `keys`.

    ``location`` doubles as locality/country for the address keys, because that is all
    a resume contact line carries ("Zürich, Switzerland").
    """
    for key in keys:
        value = _text(identity.get(key)).strip()
        if value:
            return value
    location = _text(identity.get("location")).strip()
    if location and any(k in ("locality", "city", "country", "region") for k in keys):
        parts = [p.strip() for p in location.split(",") if p.strip()]
        if "country" in keys:
            return parts[-1]
        if len(parts) > 1:
            return parts[0]
    return ""


def _answer_bank(identity: dict) -> dict:
    """The stored question→answer pools (``answers`` + ``custom_answers``)."""
    bank = {}
    bank.update(identity.get("answers") or {})
    bank.update(identity.get("custom_answers") or {})
    return {k.lower(): v for k, v in bank.items()}


REMEMBERED = "remembered from a review"


def question_key(field: dict) -> str:
    """How a remembered answer is keyed: the question as asked, normalised."""
    return " ".join(_text(field.get("label") or field.get("name")).lower().split())


def _remembered_answer(field: dict, identity: dict) -> dict | None:
    """A stored answer whose question is exactly this field's (any length — "Email" is
    a five-letter question too). Text boxes take it as is, choices as an option."""
    key = question_key(field)
    stored = _text((identity.get("custom_answers") or {}).get(key)).strip() if key else ""
    if not stored:
        return None
    if _is_option_field(field):
        option = _match_option(field, [stored])
        return _option_answer(field, option, REMEMBERED) if option else None
    if _is_text_input(field):
        return _answer(
            "fill",
            value=_clean(stored, _is_multiline(field), field.get("max_length")),
            reason=REMEMBERED,
        )
    return None


def _bank_hit(identity: dict, field: dict) -> str:
    """A stored answer whose question key is a distinctive substring of this field.

    Both directions match (the bank key can be longer than a terse form label); the
    length floor keeps a key like "why" from claiming every field on the page.
    """
    bank = _answer_bank(identity)
    hay = _hay(field)
    best = ""
    for key in bank:
        key = key.strip()
        if len(key) < 6:
            continue
        if key in hay or (len(hay) >= 6 and hay in key):
            if len(key) > len(best):  # the most specific key wins
                best = key
    return bank.get(best, "")


# --- deterministic overrides --------------------------------------------------------

# HTML autocomplete tokens → identity keys (the form told us exactly what it wants).
_AUTOCOMPLETE = {
    "given-name": ("first_name",),
    "additional-name": ("middle_name",),
    "family-name": ("last_name",),
    "name": ("full_name",),
    "email": ("email",),
    "tel": ("phone",),
    "tel-national": ("phone",),
    "url": ("website",),
    "street-address": ("address1",),
    "address-line1": ("address1",),
    "address-line2": ("address2",),
    "address-line3": ("address3",),
    "postal-code": ("postal_code",),
    "address-level1": ("region",),
    "address-level2": ("locality",),
    "country": ("country",),
    "country-name": ("country",),
}

# Checked in order, most specific phrasing first: "last name" and "first name" both
# contain "name", so the bare-name rule at the bottom must not get there first.
_FIELD_RULES = (
    ("last_name", ("last name", "family name", "surname", "last_name", "nachname")),
    ("first_name", ("first name", "given name", "first_name", "voornaam", "vorname")),
    ("middle_name", ("middle name", "second name")),
    (
        "full_name",
        ("full name", "your name", "complete name", "applicant name", "name of applicant"),
    ),
    ("website", ("website", "portfolio", "personal website", "homepage", "personal site")),
    ("linkedin", ("linkedin",)),
    ("github", ("github",)),
    ("pronouns", ("pronoun", "pronouns")),
    ("phone", ("phone", "mobile", "telephone", "handy", "telefoonnummer", "tel", "mobile number")),
    ("email", ("email", "e-mail", "mail address")),
    ("postal_code", ("postal code", "zip code", "postcode", "postleitzahl", "zipcode")),
    ("address1", ("address", "street", "strasse", "straße", "adres")),
    ("locality", ("city", "town", "locality", "ort", "plaats", "gemeente")),
    ("region", ("state", "province", "region", "cantone", "bundesland")),
    ("country", ("country", "land")),
    # Last resort: a bare "Name" field is the full name (the halves are matched above).
    ("full_name", ("name",)),
)

_CAPTCHA_RULES = (
    "captcha",
    "recaptcha",
    "i'm not a robot",
    "not a robot",
    "human verification",
    "sign in with",
    "log in with",
    "continue with",
    "oauth",
    "sso",
    "single sign",
    "one-time",
    "verification code",
    "security code",
    "authenticator",
)

# Honeypots: a hidden/off-screen field a human never sees, filled by bots as a trap.
# Answering one marks the submission as automated, so it is skipped deterministically —
# never left to the LLM to guess at.
_HONEYPOT_RULES = (
    "honeypot",
    "honey-pot",
    "honey_pot",
    "do not fill",
    "dont fill",
    "leave this blank",
    "leave blank",
    "leave empty",
    "if you are human",
    "do not complete this field",
    "do not fill this field",
)

_CONSENT_PRIVACY = (
    "privacy",
    "privacy policy",
    "datenschutz",
    "datenschutzerklärung",
    "terms",
    "agb",
    "general terms",
    "algemene voorwaarden",
    "i consent",
    "i accept",
    "i agree to the",
    "consent",
    "personal data",
    "personal information",
    "process my personal data",
    "handle my application",
    "electronic submission",
)
_CONSENT_MARKETING = (
    "marketing",
    "newsletter",
    "news letter",
    "subscribe",
    "job alert*",
    "similar jobs",
    "other roles",
    "other positions",
    "promotional",
    "advertis*",
    "opportunities by email",
    "create an account",
    "create account",
    "talent network",
    "keep me posted",
    "keep me informed",
    "future opportunit*",
    "receive job*",
    "receive update*",
    "receive communication*",
    "hear about other",
)
_CONSENT_SHARING = (
    "share my data",
    "share your data",
    "share your personal",
    "partners",
    "affiliates",
    "third part*",
    "third-party",
    "other companies",
    "our brands",
)

_DEMOGRAPHIC_RULES = (
    ("gender", ("gender", "sex")),
    ("race", ("race", "ethnic*", "race/ethnicity")),
    ("veteran", ("veteran", "military status", "armed forces")),
    ("disability", ("disabilit*", "disabled")),
    (
        "date_of_birth",
        (
            "date of birth",
            "birth date",
            "birthday",
            "dob",
            "year of birth",
            "birth year",
            "geboortejaar",
            "geboren",
        ),
    ),
    ("nationality", ("nationality", "citizen", "citizenship")),
    ("marital_status", ("marital", "marriage", "civil status")),
)

_WORK_AUTH_RULES = (
    "work authoriz*",
    "authorization to work",
    "legally authorized",
    "legally eligible",
    "authorized to work",
    "legally entitled",
    "right to work",
    "eligible to work",
    "have the right to work",
    "permission to work",
    "work permit",
    "work visa",
    "visa status",
    "visa sponsorship",
    "sponsor",
    "sponsorship",
    "require a visa",
    "require visa",
)
_SPONSOR_ASK = ("sponsor", "sponsorship", "requi*", "need", "will you need")
_SALARY_RULES = (
    "salary",
    "compensation",
    "remuneration",
    "gehalt",
    "salaris",
    "lohn",
    "pay expectation",
    "desired pay",
    "vacation pay",
    "expected pay",
)
_HOW_HEARD_RULES = (
    "how did you hear",
    "where did you hear",
    "how you hear",
    "referral source",
    "where did you find",
    "how did you find",
    "wie sind sie auf",
    "hoe heb je",
)
# "Please specify (e.g. who referred you … which job post …)" — the free-text follow-up
# to a how-heard choice. Needs both halves, so an unrelated "please specify" is left alone.
_HOW_HEARD_SPECIFY = ("please specify", "if other", "specify")
_HOW_HEARD_SPECIFY_TOPIC = (
    "referred",
    "referral",
    "hear",
    "heard",
    "found",
    "source",
    "job post",
    "advert",
)

# Where each search source found a job, in words an employer recognises. A job the
# candidate found on a board is a fact the job record holds, so "how did you hear about
# us" needs no guess. Sources missing here ("shared", a pasted URL) stay a question.
FOUND_VIA = {
    "adzuna": "Adzuna",
    "arbeitnow": "Arbeitnow",
    "remoteok": "RemoteOK",
    "climatebase": "Climatebase",
    "climatetechlist": "ClimateTechList",
    "jobsincarbon": "Jobs in Carbon",
    "remoteimpact": "Remote Impact",
    "climatejobs": "climate.jobs",
    "cdrjobs": "CDRjobs",
    "wttj": "Welcome to the Jungle",
    "greenhouse": "your careers page",
    "lever": "your careers page",
    "connections": "your careers page",
}
# Option wording for "a job board", then the catch-all, in the order worth trying.
_JOB_BOARD_OPTIONS = (
    "job board",
    "online job board",
    "job portal",
    "job site",
    "job website",
    "online job posting",
    "jobbörse",
    "vacaturesite",
)
_OTHER_OPTIONS = ("other", "other source", "others", "sonstige", "andere", "anders", "autre")


def found_via(job: dict) -> str:
    """'Adzuna' etc. for a job's source, or '' when the record does not say."""
    return FOUND_VIA.get(_text((job or {}).get("source")).strip().lower(), "")


def _found_via_text(name: str) -> str:
    return name if name.startswith("your ") else f"{name} job board"


_RESUME_DOC_WORDS = ("resume", "cv", "lebenslauf", "curriculum vitae", "vit", "cv upload")
_LETTER_DOC_WORDS = ("cover letter", "coverletter", "cover-note", "motivation", "anschreiben")


def _files(docs: dict) -> dict:
    """Known document paths: ``docs["resume_files"]`` first, ``identity["documents"]`` fallback."""
    files = docs.get("resume_files") or docs.get("documents") or {}
    return {k: _text(v).strip() for k, v in files.items() if _text(v).strip()}


def _document_for_field(field: dict, files: dict) -> str:
    """Which document a file control wants, per its label, falling back to the resume."""
    hay = _hay(field) + " " + " ".join(_text(o) for o in (field.get("options") or []))
    hay += " " + _text(field.get("file_accept")).lower()
    if _matches(hay, *_LETTER_DOC_WORDS) and files.get("cover_letter"):
        return "cover_letter"
    if _matches(hay, *_RESUME_DOC_WORDS) and files.get("resume"):
        return "resume"
    if files.get("resume"):
        return "resume"
    if files.get("cover_letter"):
        return "cover_letter"
    return "resume"


def _option_answer(field: dict, option: str, reason: str) -> dict:
    """A chosen option label, in the shape the engine can actually apply.

    A select is selected by label (`fill` + `options`). A radio group is a set of
    inputs, not a control that takes text, so it goes through the engine's tick path:
    `check` with the label also in `value`, which is what its option matching reads.
    """
    if field.get("type") == "radio":
        return _answer("check", value=option, options=[option], reason=reason)
    return _answer("fill", options=[option], reason=reason)


def _date_part(iso: str, hay: str) -> str:
    """The year/month/day the field asks for out of an ISO date."""
    parts = re.findall(r"\d+", _text(iso))
    if len(parts) < 3:
        return _text(iso)
    year, month, day = parts[0], parts[1], parts[2]
    if re.search(r"\byear\b|jahres|geboortejaar", hay):
        return year
    if re.search(r"\bmonth\b|monat|maand", hay):
        return month
    if re.search(r"\bday\b|\bdom|tag\b|dag\b", hay):
        return day
    return _text(iso)


def _consent_decision(field: dict, identity: dict) -> tuple | None:
    """(check, reason) for a consent control, or None when it is not one.

    Checkboxes always go through the consent policy. A select/radio only does when its
    options are yes/no-shaped — otherwise a "how would you like to hear from us"
    dropdown would read as a marketing opt-in and get refused.
    """
    checkbox = _is_boolean_field(field)
    if not (checkbox or _is_option_field(field)):
        return None
    hay = _hay(field)
    if not hay or _matches(hay, *_CAPTCHA_RULES):
        return None
    if not checkbox and not _match_option(field, ["yes", "no", "true", "false"]):
        return None
    consent = identity.get("consent") or {}

    def allowed(*keys: str) -> bool:
        return any(bool(consent.get(k)) for k in keys)

    if _matches(hay, *_CONSENT_MARKETING):
        return (False, "consent policy: marketing/newsletter refused")
    if _matches(hay, *_CONSENT_SHARING):
        ok = allowed("data_sharing")
        return (
            ok,
            (
                "consent policy: data sharing allowed by apply_identity.json"
                if ok
                else "consent policy: data sharing refused"
            ),
        )
    if _matches(hay, *_CONSENT_PRIVACY):
        ok = allowed("privacy_policy", "terms", "third_party_vendors")
        return (ok, "consent policy: privacy accepted" if ok else "consent policy: privacy refused")
    return None


def _override_for_field(field: dict, identity: dict, files: dict) -> dict | None:
    """The deterministic answer for one field, or None to leave it to the LLM."""
    index = field.get("index")
    hay = _hay(field)
    ftype = _text(field.get("type"))
    label = _text(field.get("label")).strip() or _text(field.get("name")) or f"#{index}"
    multiline = _is_multiline(field)
    cap = field.get("max_length")

    # Refused / unanswerable controls first — no rule below may touch them. The
    # extractor's own vendor detection counts too: the engine refuses to type into these,
    # so proposing a value for one would only hide the refusal from the fill log.
    if field.get("is_captcha") or _matches(hay, *_CAPTCHA_RULES) or ftype == "password":
        return _answer("skip", reason="captcha/SSO/password field — never automated")
    if _matches(hay, *_HONEYPOT_RULES):
        return _answer(
            "skip", reason="honeypot trap — answering it marks the application as bot-made"
        )

    # Something already in the control is left alone — except an unchecked box or an
    # untouched radio group: the extractor records "on" for both (what Playwright reads
    # back once ticked), which is not an answer anybody gave.
    pre = _text(field.get("value")).strip()
    toggled = ftype in ("checkbox", "radio") and field.get("checked") is not True
    if pre and ftype != "file" and not toggled:
        improved = _identity_answer(field, identity, hay) if field.get("required") else None
        if improved and improved["value"] and improved["value"] != pre:
            answer = dict(improved)
            answer["reason"] = f"identity: overwrote the pre-filled value ({label})"
            return answer
        return _answer("skip", reason="pre-filled")

    # Uploads: always answered — a required CV dropzone must never stay empty. The whole
    # known-document map travels with the answer (`files`), because the engine also knows
    # the tailored .docx siblings and matches them against file_accept.
    if ftype == "file":
        document = _document_for_field(field, files)
        path = files.get(document) or files.get("resume") or ""
        return _answer(
            "file",
            value=path,
            document=document,
            reason=f"upload: {document}" + ("" if path else " (no document path in the dossier)"),
            files=files,
        )

    # Consent checkboxes (before the identity rules: "email me about jobs" is not an
    # email field, and a refused consent is a decision rather than a gap).
    decision = _consent_decision(field, identity)
    if decision is not None:
        check, reason = decision
        if _is_boolean_field(field):
            return _answer("check" if check else "uncheck", reason=reason)
        option = _match_option(field, ["yes" if check else "no", "true" if check else "false"])
        if option:
            return _option_answer(field, option, reason)
        return _answer("check" if check else "uncheck", reason=reason)

    # An answer the candidate gave in a review and asked us to remember, for exactly this
    # question: it outranks every rule below, which only infer.
    remembered = _remembered_answer(field, identity)
    if remembered is not None:
        return remembered

    pitch = _self_pitch_answer(field, identity, multiline, cap)
    if pitch is not None:
        return pitch

    # Demographics: fill only from what the candidate chose to record, else skip (a
    # skip on a required field surfaces via unresolved_required without stalling).
    demo = identity.get("demographics") or {}
    for key, needles in _DEMOGRAPHIC_RULES:
        if not _matches(hay, *needles):
            continue
        if ftype == "date" and key == "date_of_birth":
            continue  # a native date input is handled by its own rule below
        value = _text(demo.get(key)).strip()
        if not value:
            return _answer("skip", reason="demographic: not answered in apply_identity.json")
        if key == "date_of_birth":
            value = _date_part(value, hay)  # "year of birth" wants 1990, not 1990-05-04
        if _is_option_field(field):
            option = _match_option(field, [value])
            if option:
                return _option_answer(field, option, f"demographics.{key}")
            return _answer(
                "skip",
                reason=f"demographic: no option matches {value!r} in apply_identity.json",
            )
        return _answer("fill", value=_clean(value, multiline, cap), reason=f"demographics.{key}")
    if ftype == "date" and _matches(hay, "birth", "dob"):
        value = _text(demo.get("date_of_birth")).strip()
        if not value:
            return _answer("skip", reason="demographic: not answered in apply_identity.json")
        return _answer(
            "fill",
            value=_clean(_date_part(value, hay), multiline, cap),
            reason="demographics.date_of_birth",
        )

    # Work authorisation / visa / sponsorship: never guessed, but answered when on file.
    if _matches(hay, *_WORK_AUTH_RULES):
        answers = identity.get("answers") or {}
        needs = _text(answers.get("needs_sponsorship")).strip()
        auth = _text(answers.get("work_authorization")).strip()
        asking = _matches(hay, *_SPONSOR_ASK) and _matches(hay, "sponsor", "visa", "work authoriz")
        value = needs if asking else (auth or needs)
        if not value:
            return _answer(
                "question", reason="work authorization/sponsorship: not in apply_identity.json"
            )
        if _is_option_field(field):
            option = _match_option(field, [value])
            if option:
                return _option_answer(field, option, "identity answers")
            return _answer("question", reason=f"no option matches {value!r} for work authorization")
        return _answer("fill", value=_clean(value, multiline, cap), reason="identity answers")

    # Salary expectation: a number we do not have is never worth inventing.
    if _matches(hay, *_SALARY_RULES) and not multiline:
        salary = _text((identity.get("answers") or {}).get("salary_expectation")).strip()
        if salary and re.search(r"\d", salary):
            if _is_option_field(field):
                option = _match_option(field, [salary])
                if option:
                    return _option_answer(field, option, "identity salary_expectation")
            else:
                value = re.sub(r"[^\d.,]", "", salary) if field.get("type") == "number" else salary
                return _answer("fill", value=value or salary, reason="identity salary_expectation")
        return _answer("question", reason="salary expectation: not in apply_identity.json")

    # How did you hear about us — what the candidate recorded, else where the job was
    # found (the engine passes the job's source as `_found_via`; a fact, not a guess).
    if _matches(hay, *_HOW_HEARD_RULES):
        how = _text((identity.get("answers") or {}).get("how_heard")).strip()
        if how:
            if _is_option_field(field):
                option = _match_option(field, [how])
                if option:
                    return _option_answer(field, option, "identity how_heard")
            else:
                return _answer(
                    "fill", value=_clean(how, multiline, cap), reason="identity how_heard"
                )
        via = _text(identity.get("_found_via")).strip()
        if via and not how:
            if _is_option_field(field):
                option = (
                    _match_option(field, [via])
                    or _match_option(field, list(_JOB_BOARD_OPTIONS))
                    or _match_option(field, list(_OTHER_OPTIONS))
                )
                if option:
                    return _option_answer(field, option, f"found via {via}")
            else:
                return _answer(
                    "fill",
                    value=_clean(_found_via_text(via), multiline, cap),
                    reason=f"found via {via}",
                )
    via = _text(identity.get("_found_via")).strip()
    if (
        via
        and _is_text_input(field)
        and _matches(hay, *_HOW_HEARD_SPECIFY)
        and _matches(hay, *_HOW_HEARD_SPECIFY_TOPIC)
        and not _text((identity.get("answers") or {}).get("how_heard")).strip()
    ):
        return _answer(
            "fill", value=_clean(_found_via_text(via), multiline, cap), reason=f"found via {via}"
        )

    # Stored question→answer bank (a distinctive substring of the question).
    stored = _bank_hit(identity, field)
    if stored and _is_text_input(field):
        return _answer(
            "fill",
            value=_clean(stored, multiline, cap),
            reason="stored answer from apply_identity.json",
        )

    return _identity_answer(field, identity, hay)


def _identity_answer(field: dict, identity: dict, hay: str = "") -> dict | None:
    """Fill a plain identity control (name/email/phone/address/links) from the dossier."""
    ftype = _text(field.get("type"))
    if not (_is_text_input(field) or _is_option_field(field)):
        return None
    hay = hay or _hay(field)
    multiline = _is_multiline(field)
    cap = field.get("max_length")

    keys = _AUTOCOMPLETE.get(_text(field.get("autocomplete")).strip().lower())
    if not keys:
        if ftype == "email":
            keys = ("email",)
        elif ftype == "tel":
            keys = ("phone",)
        elif ftype == "url":
            keys = ("website",)
    if not keys:
        # What the field says it is first (its label), then the rest of its own words
        # (name, id, placeholder — LinkedIn names its "Email" box `email-or-phone`), and
        # its hint and section heading only as a fallback.
        label_hay = _text(field.get("label")).lower()
        for haystack in (label_hay, _own_hay(field), hay):
            for key, needles in _FIELD_RULES:
                if _matches(haystack, *needles):
                    keys = (key,)
                    break
            if keys:
                break
    if not keys:
        return None

    # "country" wants an option; "email" wants the address.
    value = _identity_value(identity, *keys)
    if not value and keys == ("full_name",):
        first = _identity_value(identity, "first_name")
        last = _identity_value(identity, "last_name")
        value = " ".join(p for p in (first, last) if p)
    if not value:
        return None
    if _is_option_field(field):
        option = _match_option(field, [value])
        if not option:
            return None
        return _option_answer(field, option, f"identity: {'/'.join(keys)}")
    return _answer(
        "fill",
        value=_clean(value, multiline, cap),
        reason=f"identity: {'/'.join(keys)}",
    )


# A text box that *is* the cover letter. Matched on the short label only: a long
# question that merely mentions "your motivation" (DSV's "Briefly elaborate … your
# motivation and insights …") is a question to answer, not a place for the letter.
_LETTER_BOX_LABELS = (
    "cover letter",
    "coverletter",
    "cover note",
    "motivation letter",
    "motivational letter",
    "letter of motivation",
    "anschreiben",
    "motivationsschreiben",
    "motivatiebrief",
    "sollicitatiebrief",
    "lettre de motivation",
)
_LETTER_BOX_MAX_LABEL = 60


def _letter_box_answer(field: dict, letter: str) -> dict | None:
    """The generated letter, verbatim, for a cover-letter text box (never the model's)."""
    label = _text(field.get("label")).strip()
    if not letter or not label or len(label) > _LETTER_BOX_MAX_LABEL:
        return None
    if not _is_text_input(field) or not _matches(label, *_LETTER_BOX_LABELS):
        return None
    cap = field.get("max_length")
    return _answer(
        "fill",
        value=_clean(letter, _is_multiline(field), cap),
        document="cover_letter",
        reason="the generated cover letter",
    )


def identity_overrides(fields, identity: dict, docs: dict) -> dict[int, dict]:
    """Deterministic answers — no LLM. These win over anything the model proposed."""
    identity = identity or {}
    docs = docs or {}
    files = _files(docs)
    letter = _text(docs.get("cover_letter")).strip()
    forced: dict[int, dict] = {}
    for field in fields:
        if not isinstance(field, dict) or field.get("index") is None:
            continue
        answer = _letter_box_answer(field, letter) or _override_for_field(field, identity, files)
        if answer is not None:
            forced[int(field["index"])] = answer
    return forced


# --- the fast-tier LLM call ---------------------------------------------------------


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        import jobfinder.llm.client as llm

        _anthropic_client = llm.get_client()
    return _anthropic_client


def _resume_text() -> str:
    """The resume as plain text (lazy import: tests replace this seam)."""
    try:
        from jobfinder.documents.resume_data import resume_as_text

        return _text(resume_as_text())
    except Exception as e:
        print(f"   Apply mapping: resume text unavailable ({e})")
        return ""


def _render_identity(identity: dict) -> str:
    """The dossier as ``key: value`` lines — the only facts the model may use."""
    lines: list[str] = []
    nested = ("consent", "answers", "custom_answers", "demographics", "documents")
    for key, value in identity.items():
        if key in nested or isinstance(value, (dict, list)):
            continue
        if _text(value).strip():
            lines.append(f"{key}: {value}")
    answers = identity.get("answers") or {}
    if answers:
        lines.append("answer bank (reuse verbatim when the question matches):")
        lines.extend(f"  {q}: {a}" for q, a in answers.items() if _text(a).strip())
    custom = identity.get("custom_answers") or {}
    if custom:
        lines.append(
            "stored answers to specific questions (use verbatim when the key is a substring):"
        )
        lines.extend(f'  "{q}": {a}' for q, a in custom.items() if _text(a).strip())
    demo = identity.get("demographics") or {}
    if demo:
        lines.append(
            "demographics (optional self-ID forms only): "
            + ", ".join(f"{k}={v}" for k, v in demo.items() if _text(v).strip())
        )
    consent = identity.get("consent") or {}
    if consent:
        lines.append(
            "consent: " + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in consent.items())
        )
    return "\n".join(lines) or "(no dossier — everything must be a question)"


def _render_job(job: dict) -> str:
    lines = []
    for key, name in (
        ("title", "title"),
        ("company", "company"),
        ("location", "location"),
        ("url", "url"),
    ):
        if _text(job.get(key)).strip():
            lines.append(f"{name}: {job[key]}")
    via = found_via(job)
    if via:
        lines.append(f"candidate found this posting via: {_found_via_text(via)}")
    snippet = _text(job.get("snippet")).strip()
    if snippet:
        lines.append(f"posting excerpt: {snippet[:1200]}")
    return "\n".join(lines) or "(unknown job)"


def build_answer_prompt(fields, job: dict, identity: dict, docs: dict, extra: str = "") -> str:
    """The mapping prompt: dossier + documents + numbered fields + job + rules."""
    job = job or {}
    identity = identity or {}
    docs = docs or {}
    files = _files(docs) or _files(identity)
    resume = _text(docs.get("resume")).strip() or _resume_text()
    letter = _text(docs.get("cover_letter")).strip()

    parts = [
        "You fill online job-application forms on the candidate's behalf. Answer every",
        "field below from the dossier; when the dossier is silent, say so with",
        '`action:"question"` instead of guessing. Return JSON matching the schema only.',
        "",
        "== CANDIDATE DOSSIER (the only facts you may use) ==",
        _render_identity(identity),
        "",
        "== CANDIDATE DOCUMENTS (the only files you may upload) ==",
        f"resume file: {files.get('resume') or '(none)'}",
        f"cover_letter file: {files.get('cover_letter') or '(none)'}",
        "resume text:",
        (resume[:_MAX_RESUME_CHARS] or "(unavailable)"),
        "",
        "cover letter text:",
        (
            letter[:_MAX_LETTER_CHARS]
            or "(being written in parallel — a cover-letter text box is filled with it "
            "automatically: answer that field `skip`, and do not write a letter yourself)"
        ),
        "",
        "== JOB ==",
        _render_job(job),
        "",
        "== FIELDS ==",
        describe_fields(fields),
    ]
    if _text(extra).strip():
        parts += ["", "== EXTRA NOTES FROM THE CANDIDATE ==", _text(extra).strip()]
    parts += ["", "== RULES ==", _RULES, "", "JSON:"]
    return "\n".join(parts)


def _salvage_answers(text: str) -> dict | None:
    """Recover the complete answers from a truncated mapping reply.

    A reply cut off mid-write fails ``json.loads`` outright, and the whole form would
    lose every answer. This trims to the last complete answer object and closes the
    structure, so only the genuinely missing tail is lost.
    """
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    last_close = -1
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError:
                    return None
            if depth == 1:
                last_close = i + 1
    if last_close <= start:
        return None
    try:
        data = json.loads(text[start:last_close] + "]}")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("answers"), list) else None


def _map_json(prompt: str) -> dict | None:
    """One fast-tier call with a JSON-schema-constrained reply; None on any failure."""
    import jobfinder.llm.client as llm

    if not llm.api_key():
        return None
    try:
        response = _get_anthropic_client().messages.create(
            model=MAP_MODEL,
            max_tokens=6000,  # a 40-field form with reasons ≈ 3-4k tokens
            output_config={"format": {"type": "json_schema", "schema": ANSWER_SCHEMA}},
            messages=[{"role": "user", "content": prompt}],
        )
        text = next(b.text for b in response.content if b.type == "text")
    except Exception as e:
        print(f"   Apply mapping error ({MAP_MODEL}): {e}")
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = _salvage_answers(text)
        if data is None:
            print(f"   Apply mapping reply unparseable ({MAP_MODEL}) — no LLM answers")
            return None
        print(
            f"   Apply mapping reply truncated — salvaged {len(data.get('answers', []))} "
            f"complete answer(s)"
        )
    return data if isinstance(data, dict) else None


def parse_answer_map(data: dict | None, fields) -> dict[int, dict]:
    """The model's answers, coerced to the answer shape and keyed by field index.

    Unknown indices are dropped: a field number the model invented must not steer the
    engine. Anything missing falls back to a safe default (empty ``value``/``options``,
    ``document`` ``none``) rather than raising.
    """
    if not isinstance(data, dict):
        return {}
    items = data.get("answers")
    if not isinstance(items, list):
        return {}
    valid = {int(f["index"]) for f in fields if isinstance(f, dict) and f.get("index") is not None}
    by_index = {
        int(f["index"]): f for f in fields if isinstance(f, dict) and f.get("index") is not None
    }
    answers: dict[int, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        if index not in valid:
            continue
        action = _text(item.get("action")).strip().lower()
        reason = _text(item.get("reason")).strip()
        if action not in ACTIONS:
            reason = (reason + " " if reason else "") + f"unknown action {item.get('action')!r}"
            action = "skip"
        field = by_index[index]
        options = item.get("options")
        if not isinstance(options, list):
            options = []
        value = _clean(_text(item.get("value")), _is_multiline(field), field.get("max_length"))
        if field.get("type") == "radio" and action == "fill" and options and not value:
            # The model says "pick this option"; the engine ticks a radio by `check`,
            # reading the label from `value`. Emit the shape it can apply.
            action = "check"
            value = str(options[0])
        answers[index] = _answer(
            action,
            value=value,
            options=[str(o) for o in options],
            document=_text(item.get("document")).strip().lower() or "none",
            confidence=item.get("confidence"),
            reason=reason,
        )
    return answers


def merge_answers(llm: dict[int, dict], forced: dict[int, dict]) -> dict[int, dict]:
    """Deterministic answers win; every surviving answer gets the full key set."""
    merged: dict[int, dict] = {}
    for source in (llm or {}, forced or {}):
        for index, answer in source.items():
            if not isinstance(answer, dict):
                continue
            try:
                merged[int(index)] = _answer(
                    action=answer.get("action"),
                    value=answer.get("value"),
                    options=answer.get("options"),
                    document=answer.get("document"),
                    confidence=answer.get("confidence"),
                    reason=answer.get("reason"),
                    files=answer.get("files"),
                )
            except TypeError:  # not answer-shaped at all: treat it as a skip
                merged[int(index)] = _answer("skip", reason="discarded malformed answer")
    return merged


_SKIP_EXEMPT = ("consent policy", "pre-filled")
# A field we may never automate is reported as a refusal, not a gap: the candidate
# cannot fill a captcha or a password box from apply_identity.json either.
_NEVER_ANSWERED = ("never automated",)


def _unclosable(field: dict) -> bool:
    """A field no answer can satisfy — captcha/SSO/password widgets."""
    return bool(field.get("is_captcha")) or _text(field.get("type")) == "password"


def unresolved_required(fields, answers: dict[int, dict]) -> list[dict]:
    """Required fields still empty after merging — the reason not to submit.

    A refused consent checkbox and a pre-filled value are decisions, not gaps, so they
    never appear here; demographics left unanswered do (that is how a US EEOC field
    that the board insists on surfaces instead of silently submitting a blank).

    Captcha/password fields are excluded on purpose. `detect_gate` already refused the
    run when a captcha asked for a click; one that reaches here is the invisible kind
    the browser solves by itself. Listing it as an unanswered question would tell the
    candidate to add something to apply_identity.json that could never work.
    """
    gaps = []
    for field in fields:
        if not isinstance(field, dict) or not field.get("required"):
            continue
        if _unclosable(field):
            continue
        index = field.get("index")
        if index is None:
            continue
        index = int(index)
        answer = (answers or {}).get(index)
        if answer is None:
            reason = "no answer produced"
        else:
            action = answer.get("action")
            reason = _text(answer.get("reason")).strip()
            if action in ("file", "check", "uncheck"):
                continue
            if action == "skip" and reason.startswith((*_SKIP_EXEMPT, *_NEVER_ANSWERED)):
                continue
            if action == "fill" and (_text(answer.get("value")).strip() or answer.get("options")):
                continue
        label = _text(field.get("label")).strip() or _text(field.get("name")) or f"field {index}"
        gaps.append(
            {
                "index": index,
                "label": label,
                "reason": reason or "no answer produced",
                "question": f"{label} — {reason or 'no answer produced'}",
            }
        )
    return gaps


def needs_human(answers: dict[int, dict]) -> bool:
    """True when any field needs the candidate before we can go on."""
    return any(
        isinstance(answer, dict) and answer.get("action") == "question"
        for answer in (answers or {}).values()
    )


def summarize_answers(fields, answers, width: int | None = 70) -> str:
    """A human-readable fill log: ``[i] LABEL -> value (action)``.

    `width` truncates each value for the console; the run log passes None, so the file
    holds every word that would be typed — that file is what a dry run is reviewed by.
    """
    answers = answers or {}
    lines = []
    for field in fields:
        if not isinstance(field, dict) or field.get("index") is None:
            continue
        index = int(field["index"])
        label = _text(field.get("label")).strip() or _text(field.get("name")) or f"field {index}"
        answer = answers.get(index)
        if not isinstance(answer, dict):
            lines.append(f"[{index}] {label} -> ? (unanswered)")
            continue
        action = _text(answer.get("action")) or "skip"
        if action == "file":
            shown = f"file:{answer.get('document')}"
        elif action in ("check", "uncheck"):
            # a radio is ticked by option: say which one, not just "check"
            picked = " | ".join(_text(o) for o in answer.get("options") or [])
            shown = f"{action}: {picked}" if picked else action
        elif answer.get("options"):
            shown = " | ".join(_text(o) for o in answer["options"])
        else:
            shown = " ".join(_text(answer.get("value")).split())
        if width and len(shown) > width:
            shown = shown[: width - 1].rstrip() + "…"
        extra = ""
        if action == "question":
            extra = f" — {answer.get('reason')}" if answer.get("reason") else ""
        elif (
            action == "skip"
            and answer.get("reason")
            and not answer["reason"].startswith(_SKIP_EXEMPT)
        ):
            extra = f" ({answer['reason']})"
        lines.append(f"[{index}] {label} -> {shown or '(empty)'} ({action}){extra}")
    return "\n".join(lines)
