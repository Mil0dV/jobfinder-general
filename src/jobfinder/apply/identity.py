"""Who the applications are filed as: the candidate dossier auto-apply fills forms with.

Two layers, merged (the file wins):

1. ``derive_identity`` — parsed out of the structured resume (resume.json), which
   already carries name and the ``contact`` line. No LLM, no prompts.
2. ``apply_identity.json`` (project root, gitignored personal data) — the facts a
   resume does not have and every application form asks for: work-permit status,
   consent policy, demographics, and a bank of canned answers to the recurring
   screening questions. ``apply_identity.example.json`` is the documented template.

The consent block is the safety switch: it decides which boxes may be ticked
automatically. Privacy-policy acceptance defaults to true (an application is
impossible without it), marketing/data-sharing default to false, and
``allow_personal_data_sharing_with_affiliates`` additionally gates the
"share my data with partners" boxes some ATSes pre-check.
"""

import json
import os
import re

from jobfinder.config.paths import PROJECT_ROOT
from jobfinder.documents import resume_data

IDENTITY_PATH = os.path.join(str(PROJECT_ROOT), "apply_identity.json")
TEMPLATE_PATH = os.path.join(str(PROJECT_ROOT), "apply_identity.example.json")

# Consent decisions. Absent keys take these values; `apply_identity.json` overrides.
_CONSENT_DEFAULTS = {
    "privacy_policy": True,  # required by nearly every form
    "terms": True,
    "marketing": False,
    "create_account_receive_jobs": False,
    "data_sharing": False,  # "also share my data with partners/affiliates"
    "third_party_vendors": True,  # "process my data to handle this application"
}

# What the whole feature refuses to run without.
REQUIRED_KEYS = ("first_name", "last_name", "email")

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(r"(?<![\w.])\+?\d[\d\s()./-]{7,}\d")
_URL_RE = re.compile(r"https?://\S+|\b[\w.-]+\.(?:com|de|nl|ch|io|be|fr)\b\S*")
_LINKEDIN_RE = re.compile(r"linkedin\.com/in/[\w%.-]+", re.I)
_GITHUB_RE = re.compile(r"github\.com/[\w-]+", re.I)


def split_contact(contact: str) -> dict:
    """Split a resume ``contact`` line ("City, Country | +31 … | mail@x | LinkedIn: …").

    Returns the identity keys it recognised: location, phone, email, linkedin,
    github, website. Deliberately per-token so an unusual format loses one field
    instead of scrambling all of them.
    """
    out: dict = {}
    for raw in re.split(r"[|·•\n]+", contact or ""):
        token = raw.strip()
        if not token:
            continue
        low = token.lower()
        if m := _LINKEDIN_RE.search(token):
            out.setdefault(
                "linkedin", m.group(0) if m.group(0).startswith("http") else f"https://{m.group(0)}"
            )
            continue
        if m := _GITHUB_RE.search(token):
            out.setdefault(
                "github", m.group(0) if m.group(0).startswith("http") else f"https://{m.group(0)}"
            )
            continue
        if "@" in token:
            out["email"] = _EMAIL_RE.search(token).group(0)
            continue
        if _PHONE_RE.search(token) and not re.search(r"[a-z]{4,}", low.replace("+", "")):
            out["phone"] = _PHONE_RE.search(token).group(0).strip()
            continue
        if low.startswith(("http://", "https://")) or _URL_RE.fullmatch(token):
            out.setdefault("website", token)
            continue
        # What is left is the postal address / city.
        out.setdefault("location", token)
    return out


# Lower-case surname particles (tussenvoegsels and their neighbours). They belong to the
# last name: "Milo de Vries" is first "Milo", last "de Vries" — never last "Vries", which
# is what a form would otherwise receive in every application.
_SURNAME_PARTICLES = {
    "van", "de", "der", "den", "het", "ten", "ter", "te", "'t", "in", "op",
    "von", "zu", "zum", "zur", "vom", "am",
    "du", "des", "la", "le", "di", "da", "del", "della", "dos", "das", "do", "y", "bin", "al",
}  # fmt: skip


def split_name(name: str) -> dict:
    """first/last from a display name; the middle tokens go to ``middle_name``.

    Lower-case particles directly before the last token join the last name
    ("Anna van der Berg" → last "van der Berg").
    """
    parts = [p for p in (name or "").split() if p]
    if not parts:
        return {"first_name": "", "last_name": ""}
    if len(parts) == 1:
        return {"first_name": parts[0], "last_name": ""}
    start = len(parts) - 1
    while start > 1 and parts[start - 1] in _SURNAME_PARTICLES:
        start -= 1
    return {
        "first_name": parts[0],
        "last_name": " ".join(parts[start:]),
        "middle_name": " ".join(parts[1:start]),
    }


def derive_identity(resume: dict | None = None) -> dict:
    """Identity fields derivable from resume.json — the no-config floor."""
    resume = resume if resume is not None else resume_data.get_resume_data()
    out = {"full_name": (resume.get("name") or "").strip()}
    out.update(split_name(out["full_name"]))
    out.update(split_contact(resume.get("contact", "")))
    out.setdefault("pronouns", "")
    out.setdefault("nationality", "")
    out["languages"] = resume.get("languages", "")
    return out


def load_identity(path: str = "") -> dict:
    """The merged dossier: derived resume fields + ``apply_identity.json`` overrides.

    The file may hold flat fields, a nested ``identity`` block, plus the
    ``consent`` / ``answers`` / ``demographics`` / ``custom_answers`` /
    ``documents`` blocks that only matter to auto-apply. Everything is passed
    through: an unknown key the mapping layer can use is never dropped here.
    """
    data = derive_identity()
    file = _load_file(path or IDENTITY_PATH)
    consent = dict(_CONSENT_DEFAULTS)
    for block in ("identity", "profile"):
        nested = file.pop(block, None)
        if isinstance(nested, dict):
            data.update({k: v for k, v in nested.items() if v != ""})
    consent.update({k: bool(v) for k, v in (file.pop("consent", {}) or {}).items()})
    data.update({k: v for k, v in file.items() if v != ""})
    data["consent"] = consent
    data["answers"] = _norm_answers(file.get("answers"))
    data["custom_answers"] = _norm_answers(file.get("custom_answers"))
    data["demographics"] = {
        k: v
        for k, v in (file.get("demographics") or {}).items()
        if isinstance(v, str) and v.strip()
    }
    data["documents"] = {
        k: v for k, v in (file.get("documents") or {}).items() if isinstance(v, str) and v.strip()
    }
    data.setdefault("documents", {})
    return data


def _load_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as e:
        print(f"   Warning: could not read {path}: {e}")
        return {}


def _norm_answers(block) -> dict:
    """Question → answer pairs, keys lowercased for substring matching."""
    if not isinstance(block, dict):
        return {}
    return {
        str(q).strip().lower(): str(a).strip()
        for q, a in block.items()
        if isinstance(a, str) and a.strip() and str(q).strip()
    }


def remember_answer(question: str, answer: str, path: str = "") -> None:
    """Store a reviewed answer under ``custom_answers`` (question → answer).

    Written into the file as-is, everything else in it untouched: this is the review
    step teaching the dossier, and `mapping` then answers that exact question itself.
    """
    path = path or IDENTITY_PATH
    question = " ".join(str(question).lower().split())
    if not question:
        return
    data = _load_file(path)
    custom = data.get("custom_answers")
    custom = dict(custom) if isinstance(custom, dict) else {}
    custom[question] = str(answer).strip()
    data["custom_answers"] = custom
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def missing_required(identity: dict) -> list:
    """Which REQUIRED_KEYS have no value — the run must stop when this is non-empty."""
    return [k for k in REQUIRED_KEYS if not (identity.get(k) or "").strip()]


def describe(identity: dict) -> str:
    """Human-readable dossier summary (also the prompt block mapping.py renders)."""
    lines = []
    for key in (
        "full_name",
        "first_name",
        "last_name",
        "email",
        "phone",
        "location",
        "linkedin",
        "github",
        "website",
        "pronouns",
        "nationality",
        "languages",
    ):
        value = identity.get(key)
        if value:
            lines.append(f"{key}: {value}")
    for key in (
        "work_authorization",
        "needs_sponsorship",
        "salary_expectation",
        "how_heard",
        "notice_period",
        "availability",
        "current_employer",
        "years_experience",
    ):
        value = (identity.get("answers") or {}).get(key)
        if value:
            lines.append(f"{key}: {value}")
    for q, a in (identity.get("custom_answers") or {}).items():
        lines.append(f'custom answer — "{q}": {a}')
    if identity.get("demographics"):
        lines.append(
            "demographics (only for optional forms): "
            + ", ".join(f"{k}={v}" for k, v in identity["demographics"].items())
        )
    consent = identity.get("consent") or _CONSENT_DEFAULTS
    lines.append("consent: " + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in consent.items()))
    return "\n".join(lines)


def setup(path: str = "") -> dict:
    """Interactive one-off: keep what was parsed from the resume, add the rest.

    Writes ``apply_identity.json`` (gitignored). Empty input keeps the current
    value, so re-running only patches what changed.
    """
    path = path or IDENTITY_PATH
    current = _load_file(path)
    derived = derive_identity()
    merged = {**derived, **{k: v for k, v in current.items() if isinstance(v, str)}}

    print("\nAuto-apply identity (saved to apply_identity.json — stays on this machine)")
    if missing_required({**derived, **current}):
        print(f"   parsed from the resume: {missing_required(merged) or 'nothing'} missing\n")
    for key, prompt in (
        ("full_name", "Full name"),
        ("email", "Email"),
        ("phone", "Phone"),
        ("location", "Location (city, country)"),
        ("linkedin", "LinkedIn URL"),
        ("work_authorization", "Work authorisation for the countries you apply to (e.g. EU, CH)"),
        ("needs_sponsorship", "Do you need visa sponsorship? (yes/no)"),
        ("how_heard", "Default answer to 'How did you hear about us?'"),
    ):
        old = merged.get(key) or derived.get(key) or ""
        got = input(f"   {prompt}{f' [{old}]' if old else ''}: ").strip()
        if got:
            merged[key] = got

    consent = dict(_CONSENT_DEFAULTS)
    consent.update({k: bool(v) for k, v in (current.get("consent") or {}).items()})
    print("\n   Which boxes may be ticked automatically? (Y/n)")
    for key, prompt in (
        ("privacy_policy", "Accept the privacy policy"),
        ("terms", "Accept the terms & conditions"),
        ("third_party_vendors", "Consent to data processing to handle this application"),
        ("marketing", "Sign up for marketing / job alerts"),
        ("create_account_receive_jobs", "Create an account + receive similar jobs"),
        ("data_sharing", "Share my data with partners/affiliates"),
    ):
        got = input(f"   {prompt} [{'Y' if consent[key] else 'n'}]: ").strip().lower()
        if got:
            consent[key] = got.startswith("y")

    answers = {
        k: v for k, v in (current.get("answers") or {}).items() if isinstance(v, str) and v.strip()
    }
    for key in (
        "work_authorization",
        "needs_sponsorship",
        "salary_expectation",
        "how_heard",
        "notice_period",
        "availability",
    ):
        val = merged.pop(key, None)
        if val:
            answers[key] = val
    payload = {
        "identity": {
            k: merged[k]
            for k in (
                "full_name",
                "first_name",
                "last_name",
                "email",
                "phone",
                "location",
                "linkedin",
                "nationality",
            )
            if merged.get(k)
        },
        "consent": consent,
        "answers": answers,
        "custom_answers": current.get("custom_answers") or {},
        "demographics": current.get("demographics") or {},
        "documents": current.get("documents") or {},
    }
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    print(f"   Saved {path}")
    return load_identity(path)


if __name__ == "__main__":
    setup()
