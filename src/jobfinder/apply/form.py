"""Turn an open application page into a flat list of fillable fields.

`extract_fields(page)` runs `JS_EXTRACT` in every frame of a Playwright page and
normalizes the raw DOM descriptors it returns into one flat dict per field
(`FIELD_KEYS` is the contract every consumer — `apply.mapping`, `apply.engine`, the
log — agrees on). Field dicts are plain JSON-serializable values, so they can be
dumped straight into a log line or an LLM prompt.

Deliberate extras beyond `FIELD_KEYS` (the contract keys are the floor):

``label_src``  which labelling technique produced ``label`` — 'for' | 'wrapped' |
               'labelledby' | 'aria' | 'placeholder' | 'text' | 'name'. The first
               three are trustworthy; 'name' means "we only have the field name".
``raw_label``  the label text *before* the trailing ``*``/``:`` was stripped, so the
               required flag can still be derived from typography.
``cls`` / ``src`` / ``inputmode`` / ``aria_input`` / ``in_frame``: raw page facts.
``dropzone``   the file input is really a drag-and-drop dropzone (the visible UI is
               the wrapper, not the ``<input>``).
``is_captcha``  the element is a bot check. The field stays in the list on purpose:
               the engine must be able to refuse the form instead of filling a
               puzzle or submitting around it. ``captcha_kind`` says which vendor.
``checked_by_default``  checkbox/radio pre-ticked by the server — a pre-checked
               consent box we must not silently sign for the candidate.
``options[][selector]``  per-option selector, so a radio group can be filled exactly.

`normalize_field`, `describe_fields` and the detectors are pure — no browser, no
LLM — which is what makes the whole layer testable from fixture HTML.
"""

import re

# The contract: every field dict carries exactly these, in this order.
FIELD_KEYS = (
    "index",
    "tag",
    "type",
    "name",
    "id",
    "label",
    "hint",
    "required",
    "options",
    "multiple",
    "placeholder",
    "max_length",
    "autocomplete",
    "group",
    "visible",
    "value",
    "checked",
    "file_accept",
    "selector",
    "in_iframe",
)

# Raw keys a descriptor may carry on top of FIELD_KEYS, with their defaults. Any
# other raw key is copied through unchanged, so `JS_EXTRACT` and the fixture-based
# tests can agree on extra information freely.
_EXTRA_DEFAULTS = {
    "label_src": "",
    "raw_label": "",
    "cls": "",
    "src": "",
    "inputmode": "",
    "aria_input": "",
    "in_frame": False,
    "dropzone": False,
    "is_captcha": False,
    "captcha_kind": "",
    "checked_by_default": False,
}

# `contenteditable` is not an element type, so the contract's type vocabulary needs
# a name for it (a rich-text "Additional information" box is otherwise invisible).
CONTENTEDITABLE = "contenteditable"

# Element/attribute spellings -> the contract's `type` vocabulary. Anything not
# listed passes through lowercased: a genuinely exotic input type (`color`,
# `range`, …) is still worth reporting to the mapper.
_TYPE_MAP = {
    "textarea": "textarea",
    "select": "select-one",
    "select-one": "select-one",
    "select-multiple": "select-multiple",
    "selectmultiple": "select-multiple",
    "text": "text",
    "email": "email",
    "tel": "tel",
    "phone": "tel",
    "url": "url",
    "number": "number",
    "date": "date",
    "datetime": "date",
    "datetime-local": "date",
    "month": "date",
    "time": "time",
    "search": "search",
    "password": "password",
    "hidden": "hidden",
    "checkbox": "checkbox",
    "radio": "radio",
    "file": "file",
    "button": "button",
    "submit": "submit",
    "reset": "button",
    "image": "button",
    "contenteditable": CONTENTEDITABLE,
    "edit": CONTENTEDITABLE,
}

# Types that are never fillable data (and therefore never in the prompt).
_BUTTON_TYPES = {"button", "submit"}

# Option values that are not real answers — a select's empty "Choose…" entry.
# `none` is deliberately absent: `<option value="none">None</option>` is a genuine
# choice ("no benefit plan"), while `<option value="">None</option>` folds via the
# empty value plus `_PLACEHOLDER_LABELS`.
_EMPTYISH = {"", "-", "--", "---", "n/a", "na", "null", "undefined", "select", "choose"}

# Option labels that carry no information ("Select one…").
_PLACEHOLDER_LABELS = {
    "select",
    "select one",
    "select an option",
    "select option",
    "please select",
    "please select an option",
    "choose",
    "choose one",
    "choose an option",
    "pick one",
    "make a selection",
    "make your selection",
    "none",
    "n/a",
    "-",
    "--",
    "---",
    "…",
    "...",
}

# Headings/badges that read as a label but are not one.
_NON_LABEL_TEXT = {
    "required",
    "optional",
    "mandatory",
    "required field",
    "optional field",
    "(required)",
    "(optional)",
    "*",
    "**",
    "answer",
    "answers",
    "question",
    "questions",
    "field",
    "verplicht",
    "freiwillig",
}

# Bot checks: class / id / name / src / element markers of the usual vendors.
_CAPTCHA_MARKERS = re.compile(
    r"recaptcha|re-captcha|g-recaptcha|rc-anchor|rc-button|rc-widget|challenge-widget"
    r"|hcaptcha|h-captcha|cf-turnstile|turnstile|geetest|gt-captcha|captcha"
    r"|arkose|px-captcha|perfekt|verify-human|human-verification|bot-check",
    re.I,
)

# Drag-and-drop upload wrappers.
_DROPZONE_MARKERS = re.compile(
    r"drop-?zone|file-?upload|fileinput|file-input|upload-?(field|area|zone)"
    r"|drag-?(and-?)?drop|dragdrop|file-selector",
    re.I,
)

# The `*` / `(required)` typographic convention. Boards do not agree on the glyph:
# plain `*`, the fullwidth `＊`, and the "heavy asterisk" Lever/Jobgether print inside
# <span class="required">✱</span> all mean the same thing. Both layers use this set.
_STAR_GLYPHS = "*＊✱✲✳✴✻✼❋⁎∗"
_REQUIRED_MARK = re.compile(
    r"\(\s*(required|mandatory|verplicht|pflichtfeld|obligatoire|obbligatorio)\s*\)", re.I
)
# A required mark written at the end of a label, optionally followed by the label's
# colon: `First name *`, `Email✱`, `Surname **`, `Name*:`.
_TRAILING_STAR = re.compile(rf"[{_STAR_GLYPHS}]+\s*[:：]?\s*$")
# What comes off the *end* of a label when it is cleaned for display/matching: a
# colon, a required mark, or both (`Name*: `). A bare colon is *not* a required mark.
_TRAILING_MARK = re.compile(rf"\s*[:：{_STAR_GLYPHS}]+\s*$")


def _text(value) -> str:
    """Whitespace-collapsed text, never None."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _flag(value) -> bool:
    """Truthiness for values that arrive from JSON *and* from Python dicts."""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "checked", "required"}
    return bool(value)


def _norm_type(raw: dict) -> str:
    """The contract's `type` string for a raw tag/type pair."""
    tag = _text(raw.get("tag")).lower()
    explicit = _text(raw.get("type")).lower()
    if explicit.startswith("contentedit"):
        return CONTENTEDITABLE
    if not explicit and tag == "input":
        explicit = "text"  # an <input> without a type attribute is a text box
    mapped = _TYPE_MAP.get(explicit) if explicit else _TYPE_MAP.get(tag)
    if mapped:
        return mapped
    return explicit or {"select": "select-one", "textarea": "textarea", "input": "text"}.get(
        tag, tag
    )


def _humanize(name: str) -> str:
    """`custom_field_2` -> `Custom field 2` (last-resort label for a nameless input).

    Sentence case, not Title Case: that is how boards write their own labels, and the
    page script's `humanize` does the same, so both layers guess identically.
    """
    words = re.split(r"[\s_\-.:/\\|]+", _text(name))
    sentence = " ".join(words)
    return (sentence[:1].upper() + sentence[1:]) if sentence else ""


def _looks_required(text) -> bool:
    """Does a label/legend read as required by typography (`First name *`, `(required)`)"""
    text = _text(text)
    if not text:
        return False
    # One or more trailing marks (`First name *`, `Email✱`, `Surname **`): the page
    # script's regex is equally permissive, and the two layers must agree — otherwise
    # the same field is required on the page and optional in a hand-written descriptor.
    if _TRAILING_STAR.search(text):
        return True
    return bool(_REQUIRED_MARK.search(text))


def _clean_label(text) -> str:
    """A label without its trailing `:` or required glyph.

    `raw_label` keeps the untouched text so required-ness stays derivable, but the
    label the log shows and the mapper matches against the dossier is the words a
    person reads: `Email✱` -> `Email`, `Work authorization *` -> `Work authorization`.
    """
    return _text(_TRAILING_MARK.sub("", _text(text)))


def _probe(raw: dict) -> str:
    """Everything a raw descriptor says about the element, for pattern matching."""
    bits = [
        raw.get("id"),
        raw.get("name"),
        raw.get("cls"),
        raw.get("class"),
        raw.get("src"),
        raw.get("label"),
        raw.get("raw_label"),
        raw.get("group"),
        raw.get("placeholder"),
    ]
    return " ".join(_text(b) for b in bits if b)


def _detect_captcha(raw: dict) -> bool:
    """Python-side captcha check: the page script flags them, and so do we."""
    return bool(_CAPTCHA_MARKERS.search(_probe(raw)))


def _detect_dropzone(raw: dict) -> bool:
    """Python-side dropzone check for a file input (wrapper class/wording)."""
    return bool(_DROPZONE_MARKERS.search(_probe(raw)))


def _captcha_kind(raw: dict) -> str:
    """Which bot-check vendor, for the log (`recaptcha` / `hcaptcha` / …)."""
    probe = _probe(raw) + " " + _text(raw.get("value"))
    for pattern, kind in (
        (r"recaptcha|rc-anchor|rc-widget|g-recaptcha", "recaptcha"),
        (r"hcaptcha|h-captcha", "hcaptcha"),
        (r"turnstile|cf-turnstile|challenges\.cloudflare", "turnstile"),
        (r"geetest|gt-captcha", "geetest"),
        (r"arkose|px-captcha", "arkose"),
        (r"perfekt|verify-human|human-verification", "perfekt"),
    ):
        if re.search(pattern, probe, re.I):
            return kind
    return "captcha"


def _coerce_options(raw) -> list:
    """Raw option descriptors -> [{'value','label'}] (plus src/index/selector if known)."""
    out = []
    for i, opt in enumerate(raw or []):
        if not isinstance(opt, dict):  # a bare string list
            text = _text(opt)
            opt = {"value": text, "label": text}
        value = _text(opt.get("value"))
        label = _text(opt.get("label")) or value
        option = {"value": value, "label": label}
        for key in ("src", "index", "selector"):
            if opt.get(key) is not None and _text(opt.get(key)) != "":
                option[key] = opt[key]
        if "index" not in option:
            option["index"] = i
        out.append(option)
    return out


def _is_placeholder_caption(caption: str) -> bool:
    """Does an option caption mean "nothing chosen yet"?

    Boards write the same emptiness as `Select…`, `— Choose —` or `-- choose --`, so
    the caption is compared after its surrounding punctuation is stripped; a real
    value (`value="none"`) still survives, because `_placeholder_options` only ever
    folds entries whose value is empty-ish.
    """
    core = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", _text(caption).lower())
    return not core or core in _PLACEHOLDER_LABELS


def _placeholder_options(options: list, placeholder: str) -> tuple:
    """Fold uninformative option entries into `placeholder`; return (options, placeholder).

    An entry folds only when BOTH sides say it is the prompt: an empty-ish `value`
    *and* a caption meaning "nothing chosen yet". `value="0"` or `value="none"` keeps
    its slot, because that is an answer an employer may genuinely expect.
    """
    keep, notes = [], []
    for opt in options:
        value = _text(opt.get("value")).lower()
        caption = _text(opt.get("label")).lower().strip()
        if (value in _EMPTYISH or not value) and (_is_placeholder_caption(caption) or not caption):
            if caption:
                notes.append(_text(opt.get("label")))
        else:
            keep.append(opt)
    if not keep and notes:
        notes, keep = [], options  # every option looks like a placeholder: keep them all
    if not placeholder and notes:
        placeholder = notes[0]
    return keep, placeholder


# --- the pure layer ----------------------------------------------------------------


def normalize_field(raw: dict, index: int = 0) -> dict:
    """One raw DOM descriptor -> the flat contract field dict (defaults + coercion).

    Pure: no browser, no LLM, no globals. Unknown raw keys are kept, so the extras
    `JS_EXTRACT` emits (see the module docstring) survive normalization.
    """
    field = {}
    for key, default in _EXTRA_DEFAULTS.items():
        value = raw.get(key, default)
        field[key] = _flag(value) if isinstance(default, bool) else _text(value)

    ftype = _norm_type(raw)
    tag = _text(raw.get("tag")).lower() or {
        "textarea": "textarea",
        "select-one": "select",
        "select-multiple": "select",
        CONTENTEDITABLE: "div",
    }.get(ftype, "input")

    field["tag"] = tag
    field["type"] = ftype
    field["name"] = _text(raw.get("name"))
    field["id"] = _text(raw.get("id"))
    field["group"] = _text(raw.get("group"))
    field["hint"] = _text(raw.get("hint"))
    field["autocomplete"] = _text(raw.get("autocomplete"))
    field["file_accept"] = _text(raw.get("file_accept")) or _text(raw.get("accept"))

    # value / checked
    value = raw.get("value")
    field["value"] = "" if value is None else _text(value)
    if raw.get("checked") is not None:
        field["checked"] = _flag(raw.get("checked"))
    else:
        field["checked"] = None
    if ftype in ("checkbox", "radio") and field["value"] == "" and field["checked"] is not True:
        # A checked box with no `value` attribute reports "on" — what Playwright
        # will read back after we tick it, so record it as the value up front.
        field["value"] = "on"
    if "checked_by_default" in raw:
        field["checked_by_default"] = _flag(raw.get("checked_by_default"))
    else:
        field["checked_by_default"] = _flag(raw.get("default_checked")) or bool(
            field["checked"] and ftype in ("checkbox", "radio") and _text(raw.get("value"))
        )

    # label: a real label beats a name-guess, but only the *known* guesses are
    # ever replaced — a caller-supplied label is never clobbered. The trailing
    # `:`/`✱` comes off: `raw_label` still carries it for required-ness, while the
    # label itself has to match how a person (and the dossier) words the question.
    src = field["label_src"]
    label = _clean_label(raw.get("label"))
    guess = _humanize(field["name"]) or (_humanize(field["id"]) if field["id"] else "")
    if guess and (not label or label == field["name"] or label == field["name"].replace("_", " ")):
        if src in ("", "name", "placeholder", "text") or not label:
            label, src = guess, "name"
    field["label"] = label
    field["label_src"] = src or ("name" if label else "")

    placeholder = _text(raw.get("placeholder"))
    if src == "placeholder" and not placeholder:
        placeholder = label

    # options
    options = _coerce_options(raw.get("options"))
    if ftype in ("select-one", "select-multiple"):
        options, placeholder = _placeholder_options(options, placeholder)
        if not placeholder:
            for opt in raw_options_raw(raw):
                if _text(opt.get("value")) == "" and _text(opt.get("label")):
                    placeholder = _text(opt.get("label"))
                    break
    field["options"] = options
    # Assigned after the option pass: a select's empty "-- choose --" entry *is* its
    # placeholder, and the mapper needs to be told the field is still unchosen.
    field["placeholder"] = placeholder

    field["multiple"] = ftype == "select-multiple" or _flag(raw.get("multiple"))

    raw_max = raw.get("max_length", raw.get("maxlength"))
    if isinstance(raw_max, str):
        raw_max = re.sub(r"\D", "", raw_max)
    field["max_length"] = int(raw_max) if str(raw_max or "").strip().isdigit() else None

    # required: the attributes first, then the `*` / `(required)` convention as
    # written on the label or on the section legend.
    required = _flag(raw.get("required")) or _flag(raw.get("aria_required"))
    if not required:
        required = _looks_required(field["raw_label"] or raw.get("label"))
    if not required:
        required = _looks_required(raw.get("group"))
    field["required"] = required

    # visible
    if raw.get("visible") is not None:
        visible = _flag(raw.get("visible"))
    else:
        visible = ftype != "hidden"
    if ftype == "hidden":
        visible = False
    field["dropzone"] = _flag(raw.get("dropzone")) or (ftype == "file" and _detect_dropzone(raw))
    if field["dropzone"] and ftype == "file" and raw.get("visible") is None:
        visible = True  # the visible UI is the dropzone wrapper, not the <input>
    field["visible"] = visible

    selector = _text(raw.get("selector"))
    field["selector"] = selector or _css_selector(field)

    in_iframe = raw.get("in_iframe")
    field["in_iframe"] = None if in_iframe in ("", None) else _text(in_iframe)

    # Captcha detection runs on both sides: the page script knows the DOM, this
    # layer can still catch one from a hand-written or partial descriptor.
    field["is_captcha"] = _flag(raw.get("is_captcha")) or _detect_captcha(raw)
    if field["is_captcha"] and not field["captcha_kind"]:
        field["captcha_kind"] = _captcha_kind(raw)

    field["index"] = int(raw.get("index") or 0) if raw.get("index") is not None else int(index)
    for key, val in raw.items():
        if key not in field:
            field[key] = val  # keep whatever the page script discovered
    # Contract keys first, in FIELD_KEYS order: the run log and the prompt render a
    # field by iterating it, so a stable prefix keeps those diffs readable.
    ordered = {key: field[key] for key in FIELD_KEYS if key in field}
    ordered.update({key: val for key, val in field.items() if key not in ordered})
    return ordered


def raw_options_raw(raw: dict) -> list:
    """The untouched option list of a raw descriptor (for placeholder sniffing)."""
    opts = raw.get("options")
    return [o for o in opts if isinstance(o, dict)] if isinstance(opts, list) else []


def _css_selector(field: dict) -> str:
    """Best-effort Playwright selector for a field that arrived without one.

    `JS_EXTRACT` builds the authoritative selector (it knows the DOM position);
    this is the fallback for hand-written descriptors and partial page probes.
    """
    if field["id"]:
        escaped = re.sub(r"[^A-Za-z0-9_-]", lambda m: "\\" + m.group(), field["id"])
        return f"#{escaped}"
    if field["name"]:
        attr = field["name"].replace("\\", "").replace('"', "")
        tag = (
            "input"
            if field["type"]
            in (
                "text",
                "email",
                "tel",
                "url",
                "number",
                "date",
                "time",
                "search",
                "password",
                "checkbox",
                "radio",
                "file",
                "hidden",
            )
            else (field["tag"] or "input")
        )
        return f'{tag}[name="{attr}"]'
    if field["type"] == CONTENTEDITABLE:
        return '[contenteditable="true"]'
    tag = field["tag"] or "input"
    if tag == "input":
        return f'input[type="{field["type"]}"]'
    return tag


# --- the views ---------------------------------------------------------------------


def visible_fields(fields: list) -> list:
    """Fields a human can see and the engine should fill."""
    return [f for f in fields if f.get("visible") and f.get("type") not in _BUTTON_TYPES]


def required_fields(fields: list) -> list:
    """The fields that must be filled for the submission to be accepted."""
    return [
        f
        for f in fields
        if f.get("required") and f.get("type") not in _BUTTON_TYPES and f.get("type") != "hidden"
    ]


def describe_one(field: dict) -> str:
    """One prompt line for a field; '' for a field that is not fillable.

    `[3] text* "First name" (name=first_name, autocomplete=given-name,
    group=Personal details, max=50)` — the `[i]` prefix is what the engine logs.
    """
    ftype = field.get("type", "text")
    if ftype in _BUTTON_TYPES or ftype == "hidden":
        return ""
    idx = field.get("index", 0)
    label = _text(field.get("label")) or _text(field.get("placeholder")) or "(unlabeled)"
    if len(label) > 120:
        label = f"{label[:117]}..."
    head = f'[{idx}] {ftype}{"*" if field.get("required") else ""} "{label}"'

    bits = []
    if field.get("name"):
        bits.append(f"name={field['name']}")
    if field.get("autocomplete"):
        bits.append(f"autocomplete={field['autocomplete']}")
    if field.get("group"):
        bits.append(f"group={field['group']}")
    if field.get("max_length"):
        bits.append(f"max={field['max_length']}")
    if field.get("inputmode"):
        bits.append(f"inputmode={field['inputmode']}")
    if field.get("multiple") and ftype in ("select-one", "select-multiple"):
        bits.append("multiple")
    if field.get("hint"):
        hint = _text(field["hint"])
        bits.append(f'hint="{hint[:60]}..."' if len(hint) > 60 else f'hint="{hint}"')

    options = [opt for opt in (field.get("options") or []) if isinstance(opt, dict)]
    if options:
        rendered = "; ".join(
            _text(opt.get("label")) or _text(opt.get("value")) or "?" for opt in options[:20]
        )
        if len(options) > 20:
            rendered += f"; ... (+{len(options) - 20} more)"
        bits.append(f"options: {rendered}")
    if field.get("file_accept"):
        bits.append(f"accept={field['file_accept']}")
    if not field.get("required") and ftype != "checkbox":
        bits.append("optional")

    line = f"{head} ({', '.join(bits)})" if bits else head
    extras = []
    if field.get("dropzone"):
        extras.append("[dropzone]")
    if field.get("is_captcha"):
        extras.append(
            f"[captcha:{field['captcha_kind']}]" if field.get("captcha_kind") else "[captcha]"
        )
    if extras:
        line = f"{line}  {' '.join(extras)}"
    return line


def describe_fields(fields: list) -> str:
    """Compact numbered field list for the LLM prompt (and for the human log)."""
    lines = []
    for field in fields:
        line = describe_one(field)
        if line:
            lines.append(line)
    return "\n".join(lines)


# --- the page layer ----------------------------------------------------------------

# Page-side field discovery: ES5 syntax with ES2015 built-ins, no imports, returns
# an array of raw descriptors. `page.evaluate(JS_EXTRACT)` once per frame — a field
# never needs to know which frame it lives in, `extract_fields` tags that.
JS_EXTRACT = r"""
(function () {
  var CONTROL = 'input,select,textarea,[contenteditable],[role="textbox"],[role="combobox"],'
    + '[role="listbox"],[role="checkbox"],[role="switch"]';
  var SKIP = { submit: 1, reset: 1, image: 1, button: 1 };
  var CAPTCHA_MARK = /recaptcha|re-captcha|g-recaptcha|rc-anchor|rc-button|rc-widget|challenge-widget|hcaptcha|h-captcha|cf-turnstile|turnstile|geetest|gt-captcha|captcha|arkose|px-captcha|perfekt|verify-human|human-verification|bot-check|recaptcha-anchor/i;
  var CAPTCHA_TAGS = { 'RE-CAPTCHA': 1, 'G-RECAPTCHA': 1, 'GCAPTCHA': 1, 'H-CAPTCHA': 1, 'TURNSTILE': 1, 'CF-TURNSTILE': 1 };
  var DROPZONE_MARK = /(^|[-_\s])(drop-?zone|dropzone|file-?upload|fileinput|file-input|upload-?(field|area|zone)|drag-?(and-?)?drop|dragdrop|file-selector)([-_\s]|$)/i;
  var PLACEHOLDER_LABEL = /^(select( one| an option| option)?|choose( one| an option)?|pick one|make (a|your) selection|please select.*|none|n\/a|-+|…|\.\.\.)$/i;
  var NON_LABEL = /^(required|optional|mandatory|answer|answers|question|questions|field|verplicht|freiwillig|[*＊✱✲✳✴✻✼❋⁎∗]+)$/i;
  var WIDGETS = '.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],[data-turnstile-sitekey],'
    + 're-captcha,g-recaptcha,iframe[src*="recaptcha"],iframe[src*="hcaptcha"],'
    + 'iframe[src*="challenges.cloudflare.com"],iframe[src*="geetest"]';

  function txt(s) {
    return (s == null ? '' : String(s)).replace(/\s+/g, ' ').replace(/^\s+|\s+$/g, '');
  }
  // What a person reads in a node: textContent minus what never renders as text.
  // Workable draws each radio's circle as an <svg> whose <desc> says "SVGs not
  // supported by this browser." — textContent glued that onto every option.
  var NO_TEXT = { SVG: 1, SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1 };
  function textOf(node) {
    if (!node) return '';
    if (node.nodeType === 3) return node.nodeValue;
    if (node.nodeType !== 1 && node.nodeType !== 11) return '';
    if (node.nodeType === 1 && NO_TEXT[String(node.tagName).toUpperCase()]) return '';
    if (node.nodeType === 1 && !node.querySelector('svg,script,style,noscript,template')) {
      return node.textContent;
    }
    var out = '', kids = node.childNodes || [];
    for (var i = 0; i < kids.length; i++) out += ' ' + textOf(kids[i]);
    return out;
  }
  // Strip a label's trailing colon / required mark, identically to _clean_label.
  // The glyph set is shared with the Python layer's _STAR_GLYPHS: plain *, fullwidth
  // ＊, and the heavy asterisk Lever prints in <span class="required">✱</span>.
  function stripMark(text) {
    return txt(String(text).replace(/\s*[:：*＊✱✲✳✴✻✼❋⁎∗]+\s*$/, ''));
  }
  function attr(el, name) {
    if (!el || !el.getAttribute) return '';
    var v = el.getAttribute(name);
    return v == null ? '' : String(v);
  }
  function cls(el) {
    if (!el) return '';
    if (typeof el.className === 'string') return txt(el.className);
    if (el.className && el.className.baseVal != null) return txt(el.className.baseVal);
    return attr(el, 'class');
  }
  function esc(value) {
    return String(value == null ? '' : value).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  }
  function humanize(s) {
    s = txt(s).replace(/[\s_\-.:\/\\|]+/g, ' ');
    return s.charAt(0).toUpperCase() + s.slice(1);
  }
  function looksRequired(text) {
    text = txt(text);
    if (!text) return false;
    // Same rule as Python's _TRAILING_STAR: the mark, then maybe the label's colon.
    if (/[*＊✱✲✳✴✻✼❋⁎∗]+\s*[:：]?\s*$/.test(text) || /\([^)]*[*＊✱✲✳✴✻✼❋⁎∗]+\)/.test(text)) return true;
    return /\((required|mandatory|verplicht|pflichtfeld|obligatoire|obbligatorio)\)/i.test(text);
  }
  function matches(el, sel) {
    try { return !!(el && el.matches && el.matches(sel)); } catch (e) { return false; }
  }
  function isControlish(el) {
    try {
      if (/^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName)) return true;
      return !!(el.querySelector && el.querySelector(CONTROL));
    } catch (e) { return false; }
  }
  function docOf(el) {
    return (el && el.ownerDocument) || document;
  }
  function rootOf(el) {
    try {
      if (el.getRootNode) {
        var r = el.getRootNode();
        if (r && r.querySelectorAll) return r;
      }
    } catch (e) {}
    return docOf(el);
  }
  function byId(el, id) {
    var root = rootOf(el);
    try {
      if (root.getElementById) {
        var hit = root.getElementById(id);
        if (hit) return hit;
      }
    } catch (e) {}
    try { return docOf(el).getElementById(id); } catch (e) { return null; }
  }
  function visible(el) {
    if (!el) return false;
    // A dropzone's <input> is display:none by design (the wrapper is the UI) yet is
    // completely fillable, so the wrapper check comes before the style bail-out:
    // reporting it invisible would drop the CV upload from the plan entirely.
    if (dropzoneLike(el)) return true;
    var win = docOf(el).defaultView || window;
    try {
      var cs = win.getComputedStyle(el);
      if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
    } catch (e) {}
    try {
      var rect = el.getBoundingClientRect();
      if (rect && (rect.width > 0 || rect.height > 0)) return true;
    } catch (e) {}
    try {
      if (el.getClientRects && el.getClientRects().length > 0) return true;
    } catch (e) {}
    if (el.getClientRects && el.getClientRects().length) return true;
    // A scripted dropzone or a visually-hidden-but-fillable control is still UI.
    if (matches(el, '[data-dropzone],.dz-clickable,.fileinput,.dropzone')) return true;
    if (el.closest && el.closest('[data-dropzone],.dz-clickable,.fileinput,.dropzone')) return true;
    if (el.offsetTop > 0 || el.offsetLeft > 0) return true;
    if (el.offsetWidth > 0 || el.offsetHeight > 0) return true;
    return false;
  }
  function ownsText(el) {
    var out = '';
    var kids = el.childNodes || [];
    for (var i = 0; i < kids.length; i++) if (kids[i].nodeType === 3) out += kids[i].nodeValue;
    return txt(out);
  }

  // ---- flattened tree order, shadow roots one level deep -------------------------
  function collect(root, out, depth) {
    var kids = root.querySelectorAll ? root.querySelectorAll('*') : [];
    // querySelectorAll('*') is already document order for this root; walk it and
    // splice each shadow root's contents in right after its host.
    for (var i = 0; i < kids.length; i++) {
      var el = kids[i];
      out.push(el);
      if (depth < 1 && el.shadowRoot) collect(el.shadowRoot, out, depth + 1);
    }
    return out;
  }

  // ---- accessible name: first hit wins; the winner is reported as label_src ------
  function labelNodes(el) {
    var out = [];
    var id = attr(el, 'id');
    if (id) {
      var scope = rootOf(el).querySelectorAll('label[for]');
      for (var i = 0; i < scope.length; i++) if (attr(scope[i], 'for') === id) out.push(scope[i]);
    }
    try {
      if (el.labels) for (var j = 0; j < el.labels.length; j++) if (el.labels[j]) out.push(el.labels[j]);
    } catch (e) {}
    var wrap = el.closest ? el.closest('label') : null;
    if (wrap) out.push(wrap);
    return out;
  }
  // The question a label asks, ignoring everything the label wraps *around* the
  // control. A `<label>` that contains the input also contains the field's own UI:
  // Lever's rows read "Current location" + input + "No location found. Try entering
  // a different location" + "Loading", and taking the whole textContent handed the
  // mapper a question that is not one. Nodes outside the control's own container are
  // the caption; everything inside it belongs to the widget.
  function captionOf(labelEl, el) {
    var out = '';
    var kids = labelEl.childNodes || [];
    for (var i = 0; i < kids.length; i++) {
      var node = kids[i];
      if (node === el) continue;
      if (node.nodeType === 3) { out += ' ' + node.nodeValue; continue; }
      if (node.nodeType !== 1) continue;
      if (matches(node, CONTROL)) continue;
      if (node.contains && node.contains(el)) continue;
      if (node.querySelector && node.querySelector(CONTROL)) continue;
      out += ' ' + textOf(node);
    }
    return txt(out);
  }
  function labelFor(el, skipOwn) {
    // skipOwn (radio groups): the member's own label is its option caption ("Yes"),
    // not the group question — a collapsed radio field needs the question.
    function hit(text, src) {
      text = txt(text);
      if (!text) return null;
      return { text: stripMark(text), raw: text, src: src };
    }
    var lby = attr(el, 'aria-labelledby');
    // A role=checkbox/switch/radio's accessible name is the thing you agree to, and
    // these widgets spell it out as their own text ("I consent to … my data"); the
    // node they point at with aria-labelledby is usually just the section heading.
    var widget = matches(el, '[role="checkbox"],[role="switch"],[role="radio"]');
    if (widget) {
      var own = hit(ownsText(el), 'aria');
      if (own) return own;
    }
    if (lby) {
      var parts = [], ids = lby.split(/\s+/);
      for (var m = 0; m < ids.length; m++) {
        if (!ids[m]) continue;
        var ref = byId(el, ids[m]);
        if (ref && txt(textOf(ref))) parts.push(txt(textOf(ref)));
      }
      var l = hit(parts.join(' '), 'labelledby');
      if (l) return l;
    }
    if (skipOwn) {
      // The group names its question the accessible way first (Workable: a
      // `fieldset role=radiogroup aria-labelledby=…` with no <legend>), then by legend.
      var grp = el.closest ? el.closest('[role="radiogroup"], fieldset') : null;
      var glby = grp ? attr(grp, 'aria-labelledby') : '';
      if (glby) {
        var gparts = [], gids = glby.split(/\s+/);
        for (var g = 0; g < gids.length; g++) {
          var gref = gids[g] ? byId(grp, gids[g]) : null;
          if (gref && txt(textOf(gref))) gparts.push(txt(textOf(gref)));
        }
        var gl = hit(gparts.join(' '), 'labelledby');
        if (gl) return gl;
      }
      var ga = grp ? hit(attr(grp, 'aria-label'), 'aria') : null;
      if (ga) return ga;
      var fs = el.closest ? el.closest('fieldset') : null;
      var lg = fs && fs.querySelector ? fs.querySelector('legend') : null;
      if (lg && txt(textOf(lg))) return hit(textOf(lg), 'text');
    } else {
      var nodes = labelNodes(el);
      if (nodes.length) {
        for (var i = 0; i < nodes.length; i++) {
          var t = hit(ownsText(nodes[i]) || captionOf(nodes[i], el), 'for');
          if (t) return t;
        }
      }
      if (el.closest && el.closest('label')) {
        var w = hit(captionOf(el.closest('label'), el), 'wrapped');
        if (w) return w;
      }
    }
    var a = hit(attr(el, 'aria-label'), 'aria');
    if (a) return a;
    if (matches(el, '[role="checkbox"],[role="switch"],[role="radio"]')) {
      var own = hit(ownsText(el), 'aria');
      if (own) return own;
    }
    var ph = hit(attr(el, 'placeholder'), 'placeholder');
    if (ph) return ph;
    var near = nearbyText(el);
    if (near) return near;
    if (el.name && humanize(el.name)) return { text: humanize(el.name), raw: el.name, src: 'name' };
    if (attr(el, 'id') && humanize(attr(el, 'id'))) {
      return { text: humanize(attr(el, 'id')), raw: attr(el, 'id'), src: 'name' };
    }
    return null;
  }
  function plausibleLabel(t, loose) {
    if (!t || t.length > 180) return false;
    if (PLACEHOLDER_LABEL.test(t) || NON_LABEL.test(t)) return false;
    if (!loose) return true;
    return t.length < 80 || /[*:]$/.test(t);
  }
  function nearbyText(el) {
    var node = el, guard = 0;
    while (node && node.parentNode && node.tagName !== 'BODY' && guard < 4) {
      var parent = node.parentNode;
      // A container of several controls is a section, not this control's row: past
      // that point the walk invents labels, and an unlabeled field ends up wearing
      // the form's "Please complete every required field" paragraph as its question —
      // which the mapper then answers with the wrong thing in mind.
      try {
        if (parent.querySelectorAll && parent.querySelectorAll(CONTROL).length > 1) return null;
      } catch (e) { return null; }
      var kids = parent.children ? Array.prototype.slice.call(parent.children) : [];
      var at = kids.indexOf(node);
      for (var i = at - 1; i >= 0; i--) {
        var cand = kids[i];
        if (cand.contains && cand.contains(el)) continue;
        var structured = /^(H[1-6]|LEGEND|TH|LABEL|STRONG|B|SUMMARY|DT)$/.test(cand.tagName);
        // A sibling that holds a control is the previous field, not this one's
        // caption: unguarded, an unlabeled input inherits its neighbour's question.
        if (!structured && isControlish(cand)) continue;
        var t = txt(cand.textContent);
        if (!plausibleLabel(t, !structured)) continue;
        return {
          text: t.replace(/[:*]+\s*$/, ''),
          raw: t,
          src: 'text'
        };
      }
      node = parent;
      guard += 1;
    }
    var heads = [], hs = docOf(el).querySelectorAll('h1,h2,h3,h4,h5,h6,legend,th,caption');
    for (var h = 0; h < hs.length; h++) {
      try {
        if (hs[h].compareDocumentPosition(el) & 4) heads.push(hs[h]);
      } catch (e) {}
    }
    if (heads.length) {
      var last = txt(heads[heads.length - 1].textContent);
      if (plausibleLabel(last, false)) {
        return { text: last.replace(/[:*]+\s*$/, ''), raw: last, src: 'text' };
      }
    }
    return null;
  }
  function describedBy(el) {
    var ids = attr(el, 'aria-describedby') || attr(el, 'aria-description');
    if (ids) {
      var out = [], list = ids.split(/\s+/);
      for (var i = 0; i < list.length; i++) {
        if (!list[i]) continue;
        var ref = byId(el, list[i]);
        if (ref && txt(ref.textContent)) out.push(txt(ref.textContent));
      }
      if (out.length) return out.join(' ');
    }
    var node = el.parentNode;
    if (!node || !node.children) return '';
    var kids = Array.prototype.slice.call(node.children);
    var at = kids.indexOf(el);
    for (var j = at + 1; j < Math.min(kids.length, at + 4); j++) {
      var sib = kids[j];
      if (sib.contains && sib.contains(el)) continue;
      if (!/^(SMALL|P|SPAN|DIV|SECTION|FIGCAPTION)$/.test(sib.tagName)) continue;
      var c = (cls(sib) + ' ' + attr(sib, 'id') + ' ' + attr(sib, 'role')).toLowerCase();
      var t = txt(sib.textContent);
      if (t && t.length < 400 && (sib.tagName === 'SMALL' || /help|hint|error|desc|note|tip|guid|instruct/.test(c))) {
        return t;
      }
    }
    var lab = el.closest ? el.closest('label') : null;
    if (lab) {
      for (var q = 0; q < lab.children.length; q++) {
        var ch = lab.children[q];
        if (ch === el || (ch.contains && ch.contains(el))) continue;
        var ct = txt(ch.textContent);
        if (ct && /help|hint|desc|note|tip|guid|instruct/i.test(cls(ch) + ' ' + attr(ch, 'id'))) return ct;
      }
    }
    return '';
  }
  function groupFor(el) {
    var fs = el.closest ? el.closest('fieldset') : null;
    if (fs && fs.querySelector) {
      var lg = fs.querySelector('legend');
      if (lg && txt(lg.textContent)) return txt(lg.textContent);
    }
    var node = el, guard = 0;
    while (node && node.parentNode && node.tagName !== 'BODY' && guard < 8) {
      var parent = node.parentNode;
      var kids = parent.children ? Array.prototype.slice.call(parent.children) : [];
      var at = kids.indexOf(node);
      for (var i = at - 1; i >= 0; i--) {
        var cand = kids[i];
        if (/^H[1-4]$/.test(cand.tagName) && txt(cand.textContent)) return txt(cand.textContent);
        var inner = cand.querySelector ? cand.querySelector('h1,h2,h3,h4') : null;
        if (inner && txt(inner.textContent) && !(inner.contains && inner.contains(el))) {
          return txt(inner.textContent);
        }
      }
      node = parent;
      guard += 1;
    }
    var heads = docOf(el).querySelectorAll('h1,h2,h3,h4'), last = '';
    for (var h = 0; h < heads.length; h++) {
      try {
        if (heads[h].compareDocumentPosition(el) & 4) last = txt(heads[h].textContent);
      } catch (e) {}
    }
    return last;
  }
  function isCaptcha(el) {
    var probe = [el.id, el.name, cls(el), el.tagName, attr(el, 'class'), attr(el, 'src'),
      attr(el, 'name'), attr(el, 'id'), attr(el, 'data-sitekey'),
      attr(el, 'data-turnstile-sitekey'), el.src || ''].join(' ');
    if (CAPTCHA_MARK.test(probe)) return true;
    if (CAPTCHA_TAGS[el.tagName]) return true;
    if (el.closest && el.closest('[g-recaptcha],.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey],[data-turnstile-sitekey]')) {
      return true;
    }
    try {
      if (el.querySelector && el.querySelector('.g-recaptcha,.h-captcha,.cf-turnstile,.grecaptcha-badge,[data-sitekey]')) {
        return true;
      }
    } catch (e) {}
    return false;
  }
  function captchaKind(el) {
    var probe = [el.id, el.name, cls(el), el.tagName, attr(el, 'src'), el.src || ''].join(' ');
    if (/recaptcha|rc-anchor|rc-widget|g-recaptcha/i.test(probe)) return 'recaptcha';
    if (/hcaptcha|h-captcha/i.test(probe)) return 'hcaptcha';
    if (/turnstile|cloudflare/i.test(probe)) return 'turnstile';
    if (/geetest/i.test(probe)) return 'geetest';
    if (/arkose|px-captcha/i.test(probe)) return 'arkose';
    if (/perfekt|verify-human|human-verification/i.test(probe)) return 'perfekt';
    return 'captcha';
  }
  // The cheap wrapper test `visible()` needs before it gives up on display:none.
  function dropzoneLike(el) {
    if (!el || !el.closest) return false;
    if (attr(el, 'data-dropzone')) return true;
    try {
      return !!el.closest('[data-dropzone],' + '.dropzone,.dz-clickable,.fileinput,.file-dropzone');
    } catch (e) { return false; }
  }
  function dropzoneFor(el) {
    if (attr(el, 'data-dropzone')) return true;
    if (dropzoneLike(el)) return true;
    var node = el, guard = 0;
    while (node && node.nodeType === 1 && guard < 6) {
      var probe = [node.id, node.tagName, cls(node), attr(node, 'class'),
        attr(node, 'data-dropzone'), attr(node, 'data-accepts')].join(' ');
      if (DROPZONE_MARK.test(probe)) return true;
      if (node.children && node.children.length <= 3) {
        var t = txt(node.textContent);
        if (t && /drag(\s+and\s+)?drop|hierherziehen|datei\s+hier/i.test(t)) return true;
      }
      node = node.parentElement;
      guard += 1;
    }
    return false;
  }

  // ---- selectors (unique if at all possible) ------------------------------------
  function pathOf(el) {
    var out = [], node = el, guard = 0;
    while (node && node.nodeType === 1 && node.tagName !== 'HTML' && guard < 12) {
      var seg = node.tagName.toLowerCase();
      if (node.id) {
        out.unshift('#' + node.id);
        break;
      }
      var names = cls(node).split(/\s+/).filter(function (c) {
        return c && c.length < 30 && !/^[0-9]/.test(c) && !/[[\]().%]/.test(c);
      });
      if (names.length) seg += '.' + names[names.length - 1];
      var par = node.parentElement;
      if (par) {
        var same = 0, idx = 0, kids = par.children;
        for (var i = 0; i < kids.length; i++) {
          if (kids[i].tagName === node.tagName) {
            same += 1;
            if (kids[i] === node) idx = same;
          }
        }
        if (same > 1) seg += ':nth-of-type(' + idx + ')';
      }
      out.unshift(seg);
      node = par;
      guard += 1;
    }
    return out.join(' > ');
  }
  function unique(root, sel) {
    try { return root.querySelectorAll(sel).length === 1; } catch (e) { return false; }
  }
  function selectorFor(el, value) {
    var root = rootOf(el), name = attr(el, 'name'), id = attr(el, 'id'), tag = el.tagName.toLowerCase();
    var cands = [];
    if (name && value && tag === 'input') {
      cands.push('input[name="' + esc(name) + '"][value="' + esc(value) + '"]');
    }
    if (id) {
      cands.push('#' + id);
      if (tag === 'input') cands.push('input#' + id);
    }
    if (name) {
      cands.push(tag + '[name="' + esc(name) + '"]');
      if (tag === 'input') {
        cands.push('input[type="' + (attr(el, 'type') || 'text') + '"][name="' + esc(name) + '"]');
      }
    }
    if (tag === 'iframe' || tag === 'frame') {
      if (name) cands.push('iframe[name="' + esc(name) + '"]');
      var src = attr(el, 'src').replace(/[?#].*$/, '');
      if (src) cands.push('iframe[src="' + esc(src) + '"]');
    }
    if (matches(el, '[contenteditable]')) cands.push('[contenteditable="true"]');
    cands.push(pathOf(el));
    for (var i = 0; i < cands.length; i++) if (unique(root, cands[i])) return cands[i];
    return pathOf(el) || (name ? '[name="' + esc(name) + '"]' : tag);
  }

  // ---- per-control detail -------------------------------------------------------
  function optionsOf(sel) {
    var opts = sel.querySelectorAll ? sel.querySelectorAll('option') : [];
    if (!opts.length && !/^(select|datalist)$/i.test(sel.tagName)) {
      // A custom dropdown (div[role=listbox], a ul of buttons): options are elements.
      var alt = sel.querySelectorAll('[role="option"],li,[data-value],button');
      var custom = [];
      for (var a = 0; a < alt.length; a++) {
        var t = txt(alt[a].textContent);
        if (!t || t.length > 120) continue;
        custom.push({
          value: attr(alt[a], 'data-value') || t, label: t,
          src: attr(alt[a], 'data-testid') || '', index: custom.length,
          selector: selectorFor(alt[a], null)
        });
      }
      return custom;
    }
    var out = [], seen = {};
    for (var i = 0; i < opts.length; i++) {
      var o = opts[i];
      var value = o.value == null ? '' : String(o.value);
      var label = txt(o.textContent) || value;
      var key = value + ' ' + label;
      if (seen[key]) continue;
      seen[key] = 1;
      out.push({
        value: value, label: label, src: attr(o, 'value'), index: i,
        selected: !!o.selected, selector: selectorFor(o, null)
      });
    }
    return out;
  }
  // A custom dropdown's "nothing chosen yet" caption (`<span role="placeholder">`
  // or an unselected empty-value first option): a native select shows its empty
  // option, and a mapper that cannot see the prompt might think the first real
  // choice is already taken.
  function comboPlaceholder(el) {
    try {
      var ph = el.querySelector('[role="placeholder"],.placeholder,.select__placeholder');
      if (ph && txt(ph.textContent)) return txt(ph.textContent);
      var first = el.querySelector('[role="option"],option,li');
      if (first && !first.selected && !attr(first, 'data-value') && !attr(first, 'value')) {
        var t = txt(first.textContent);
        if (t && PLACEHOLDER_LABEL.test(t)) return t;
      }
    } catch (e) {}
    return '';
  }
  function requiredOf(el, label) {
    if (el.required) return true;
    if (attr(el, 'aria-required').toLowerCase() === 'true') return true;
    if (el.hasAttribute && el.hasAttribute('data-required')) return true;
    if (label && looksRequired(label.raw)) return true;
    var nodes = labelNodes(el);
    for (var i = 0; i < nodes.length; i++) if (looksRequired(nodes[i].textContent)) return true;
    var box = el.closest ? el.closest('[data-required="true"],[aria-required="true"]') : null;
    if (box && box !== el) return true;
    var fs = el.closest ? el.closest('fieldset') : null;
    if (fs && fs.querySelector) {
      var lg = fs.querySelector('legend');
      if (lg && looksRequired(lg.textContent)) return true;
    }
    return false;
  }
  function isCombo(el) {
    if (!matches(el, '[role="combobox"],[role="listbox"]')) return false;
    try {
      return !el.querySelector('input,textarea,select');
    } catch (e) { return true; }
  }
  function isEditable(el) {
    return matches(el, '[contenteditable="true"],[contenteditable=""],[contenteditable]:not([contenteditable="false"])');
  }
  function hasNativeControl(el) {
    try { return !!el.querySelector('input,textarea,select'); } catch (e) { return false; }
  }
  function classify(el) {
    var tag = el.tagName.toLowerCase();
    if (tag === 'select') return 'select';
    if (tag === 'textarea') return 'textarea';
    if (isEditable(el)) return 'contenteditable';
    if (tag === 'input') return (attr(el, 'type') || 'text').toLowerCase();
    if (isCombo(el)) return 'select';
    // Workday/Ashby render consent as <div role="checkbox">: unseen, the engine
    // submits without the box the board insists on.
    if (matches(el, '[role="checkbox"],[role="switch"]') && !hasNativeControl(el)) return 'checkbox';
    return '';
  }
  function build(el, kind, skipOwn) {
    var label = labelFor(el, skipOwn);
    var labelText = label ? label.text : '';
    var d = {
      tag: el.tagName.toLowerCase(),
      type: kind,
      name: attr(el, 'name'),
      id: attr(el, 'id'),
      label: labelText,
      raw_label: label ? label.raw : '',
      label_src: label ? label.src : '',
      hint: describedBy(el),
      group: groupFor(el),
      autocomplete: attr(el, 'autocomplete'),
      required: requiredOf(el, label),
      multiple: !!el.multiple || matches(el, '[multiple]') || matches(el, '[aria-multiselectable="true"]'),
      placeholder: attr(el, 'placeholder'),
      visible: kind !== 'hidden' && visible(el),
      in_frame: (function () { try { return window !== window.top; } catch (e) { return false; } })(),
      is_captcha: isCaptcha(el),
      captcha_kind: '',
      dropzone: false,
      cls: cls(el),
      src: attr(el, 'src') || el.src || '',
      options: [],
      value: '',
      checked: null,
      checked_by_default: false,
      selector: ''
    };
    if (d.is_captcha) d.captcha_kind = captchaKind(el);
    try { d.value = el.value == null ? '' : String(el.value); } catch (e) { d.value = attr(el, 'value'); }
    if (el.maxLength !== undefined && el.maxLength > 0 && el.maxLength < 100000) {
      d.max_length = el.maxLength;
    }
    var im = attr(el, 'inputmode');
    if (im) d.inputmode = im;
    var role = attr(el, 'role');
    if (role && (kind === 'contenteditable' || kind === 'select')) d.aria_input = role;
    d.selector = selectorFor(el, null);

    if (kind === 'contenteditable') {
      d.tag = el.tagName.toLowerCase();
      d.type = 'contenteditable';
      d.value = ownsText(el);
    } else if (kind === 'select') {
      d.type = (el.multiple || matches(el, '[multiple]')) ? 'select-multiple' : 'select-one';
      d.tag = 'select';
      d.options = optionsOf(el);
      if (!d.placeholder) d.placeholder = comboPlaceholder(el);
      var chosen = '';
      for (var q = 0; q < d.options.length; q++) if (d.options[q].selected) chosen = d.options[q].value;
      if (chosen) { d.value = chosen; d.checked_by_default = true; }
    } else if (kind === 'checkbox' || kind === 'radio') {
      d.checked = !!el.checked;
      d.checked_by_default = !!el.defaultChecked;
      if (!d.value) d.value = el.checked ? 'on' : '';
    } else if (kind === 'file') {
      d.file_accept = attr(el, 'accept') || attr(el, 'data-accepts');
      d.dropzone = dropzoneFor(el);
    }
    return d;
  }

  var elements = collect(document, [], 0);
  var out = [];
  var radioGroup = {};   // group key -> descriptor index in `out`
  var radioEls = {};     // group key -> elements (for the option pass)

  // Radio groups are announced at their first member but described by the whole
  // group, so index every group's members up front (shadow DOM included).
  for (var p = 0; p < elements.length; p++) {
    if (elements[p].tagName !== 'INPUT' || classify(elements[p]) !== 'radio') continue;
    var key = attr(elements[p], 'name') || selectorFor(elements[p], null);
    (radioEls[key] = radioEls[key] || []).push(elements[p]);
  }

  for (var i = 0; i < elements.length; i++) {
    var el = elements[i];
    var kind = classify(el);
    if (!kind || SKIP[kind]) continue;
    if (kind === 'radio') {
      var rkey = attr(el, 'name') || selectorFor(el, null);
      if (radioGroup[rkey] !== undefined) continue;   // described by the first member
      var d = build(el, 'radio', true);
      d.selector = d.name ? 'input[name="' + esc(d.name) + '"]' : d.selector;
      var members = radioEls[rkey] || [el];
      var opts = [];
      for (var m = 0; m < members.length; m++) {
        var mem = members[m];
        var val = mem.value == null ? '' : String(mem.value);
        var text = '';
        try {
          if (mem.labels && mem.labels.length) text = txt(textOf(mem.labels[0]));
        } catch (e) {}
        if (!text && mem.closest) {
          var wl = mem.closest('label');
          if (wl) text = txt(textOf(wl));
        }
        if (!text) {
          var sib = mem.nextElementSibling;
          if (sib && /^(LABEL|SPAN|DIV|P|B)$/.test(sib.tagName)) text = txt(textOf(sib));
        }
        opts.push({
          value: val || text, label: text || val, src: val, index: m,
          selector: selectorFor(mem, null)
        });
        if (mem.checked) {
          d.value = val;
          d.checked = true;
          d.checked_by_default = !!mem.defaultChecked;
          d.selected_index = m;
        }
      }
      d.options = opts;
      radioGroup[rkey] = out.length;
      out.push(d);
      continue;
    }
    out.push(build(el, kind));
  }

  // Lazy upload controls: boards like HiBob render the <input type=file> only after
  // the "Add file" button is clicked (Angular conditional rendering), so the extractor
  // never sees an input. A button/link whose text is upload wording, with no live file
  // input in its container, is reported as a file field anyway — the engine clicks it
  // and answers the file chooser (careers-ui-upload-document-control, seen live Dec 2026).
  var UPLOAD_TEXT = /^(add file|upload( (file|cv|resume|document))?|browse|choose file|select file|attach( (file|document))?)\b/i;
  var seenUpload = {};
  for (var u = 0; u < elements.length; u++) {
    var ue = elements[u];
    if (!/^(BUTTON|A|LABEL)$/.test(ue.tagName)) continue;
    var utext = txt(ue.textContent || '');
    if (!UPLOAD_TEXT.test(utext)) continue;
    // A wrapper that merely contains the real control is not the control.
    if (ue.querySelector && ue.querySelector('button, a, label')) continue;
    if (!visible(ue)) continue;
    // A <label for=…> pointing at a real control is that control's caption: Workable's
    // "Choose file" is the label of the (hidden) resume input, which is already a field —
    // reporting it again planned the same upload twice.
    if (ue.tagName === 'LABEL') {
      var forId = attr(ue, 'for');
      if (ue.control || (forId && byId(ue, forId))) continue;
    }
    var container = ue.closest ? (ue.closest('form, [class*=upload], [class*=drop], section, div') || ue) : ue;
    if (container.querySelector && container.querySelector('input[type=file]')) continue;
    var uselector = selectorFor(ue, null);
    if (!uselector || seenUpload[uselector]) continue;
    seenUpload[uselector] = 1;
    // The field's question is the control's own label ("Resume"), not the button
    // text ("Add file") nor the hint below it ("Upload your resume").
    var ulabel = labelFor(ue, false);
    if (!ulabel) {
      var uctrl = ue.closest ? ue.closest('careers-ui-upload-document-control, [class*=upload], form, section, div') || ue : ue;
      var ulab = uctrl.querySelector ? uctrl.querySelector('label, [class*=label]') : null;
      if (ulab && txt(ulab.textContent)) {
        ulabel = { text: stripMark(txt(ulab.textContent)), raw: txt(ulab.textContent), src: 'text' };
      }
    }
    out.push({
      tag: ue.tagName.toLowerCase(),
      type: 'file',
      name: attr(ue, 'name'),
      id: attr(ue, 'id'),
      label: ulabel ? ulabel.text : utext.slice(0, 40),
      raw_label: ulabel ? ulabel.raw : utext.slice(0, 40),
      label_src: ulabel ? ulabel.src : 'text',
      hint: txt(ue.closest ? (ue.closest('[class*=upload]') || {}).textContent : '') .slice(0, 80),
      group: groupFor(ue),
      autocomplete: '',
      required: (function () {
        if (ue.closest && ue.closest('.required, [class*=required]')) return true;
        var ctrl = ue.closest ? ue.closest('careers-ui-upload-document-control, [class*=upload], form, section, div') || ue : ue;
        // The required mark lives on the control's own label ("Resume"), which is a
        // sibling above the button, not an ancestor of it.
        var marks = ctrl.querySelectorAll ? ctrl.querySelectorAll('.required, [class*=required], label') : [];
        for (var mq = 0; mq < marks.length; mq++) {
          if (/(^|[-_\s])required([-_\s]|$)/i.test(marks[mq].className || '')) return true;
          if (/required/i.test(txt(marks[mq].textContent))) return true;
        }
        return false;
      })(),
      multiple: false,
      placeholder: '',
      visible: true,
      in_frame: (function () { try { return window !== window.top; } catch (e) { return false; } })(),
      is_captcha: false,
      dropzone: true,
      lazy_upload: true,
      cls: cls(ue),
      src: '',
      options: [],
      value: '',
      checked: null,
      checked_by_default: false,
      file_accept: '',
      selector: uselector
    });
  }

  // Captcha widgets that carry no input at all still have to be reported, so the
  // engine can refuse the form instead of submitting around the challenge.
  try {
    var widgets = document.querySelectorAll(WIDGETS);
    for (var w = 0; w < widgets.length; w++) {
      var wd = widgets[w], dup = false, anc = wd;
      while (anc && anc.nodeType === 1) {
        if (anc !== wd && matches(anc, CONTROL)) { dup = true; break; }
        anc = anc.parentNode;
      }
      if (!dup) {
        for (var o2 = 0; o2 < out.length; o2++) {
          if (out[o2].is_captcha && out[o2].selector === selectorFor(wd, null)) { dup = true; break; }
        }
      }
      if (dup) continue;
      var kind2 = captchaKind(wd);
      out.push({
        tag: wd.tagName.toLowerCase(),
        type: 'text',
        name: attr(wd, 'name'),
        id: attr(wd, 'id'),
        label: 'CAPTCHA / human verification challenge',
        raw_label: 'CAPTCHA / human verification challenge',
        label_src: 'text',
        hint: 'This cannot be answered automatically; the application must be refused.',
        group: groupFor(wd),
        autocomplete: '',
        required: true,
        multiple: false,
        placeholder: '',
        visible: visible(wd),
        in_frame: (function () { try { return window !== window.top; } catch (e) { return false; } })(),
        is_captcha: true,
        captcha_kind: kind2,
        captcha_widget: true,
        dropzone: false,
        cls: cls(wd),
        src: attr(wd, 'src') || wd.src || '',
        options: [],
        value: '',
        checked: null,
        checked_by_default: false,
        selector: selectorFor(wd, null)
      });
    }
  } catch (e) {}

  return out;
})();
"""


def _iframe_selector(frame, index: int) -> str:
    """CSS selector that reaches a frame's ``<iframe>`` from the main frame."""
    name = _text(getattr(frame, "name", ""))
    url = (getattr(frame, "url", "") or "").split("#")[0]
    if name:
        return f'iframe[name="{name}"]'
    if url and not url.startswith("about:"):
        return f'iframe[src="{url}"]'
    return f"iframe:nth-of-type({index + 1})"


# Runs inside a subframe: the ``<iframe>`` chain from the top frame down to this one.
JS_FRAME_PATH = (
    "(function(){try{"
    "if(window===window.top)return '';"
    "var f=window.frameElement;if(!f)return '';"
    "var sel=function(el){"
    "var n=el.getAttribute('name')||'';if(n)return 'iframe[name=\"'+n+'\"]';"
    "var s=(el.getAttribute('src')||'').split('#')[0];if(s)return 'iframe[src=\"'+s+'\"]';"
    "var p=el.parentElement,i=1,c=0;"
    "if(p){for(var k=0;k<p.children.length;k++){if(p.children[k].tagName==='IFRAME')"
    "{c+=1;if(p.children[k]===el)i=c;}}}"
    "return 'iframe:nth-of-type('+i+')';};"
    "var chain=[],el=f,g=0;"
    "while(el&&g<6){chain.unshift(sel(el));"
    "try{el=el.ownerDocument.defaultView.frameElement;}catch(e){el=null;}g+=1;}"
    "return chain.join(' > ');}catch(e){return '';}})()"
)


def extract_fields(page, include_hidden: bool = False) -> list:
    """Every fillable field on a Playwright `page`, in document order.

    Each frame gets its own `JS_EXTRACT` run (a field never has to know where it
    lives); fields from a subframe carry `in_iframe`, a selector that reaches that
    `<iframe>` from the main frame, while the main frame's fields carry None. A
    control that a page renders twice — once in the parent, once inside an iframe
    preview — is deduplicated by `(name or label, type)`, keeping the first copy,
    i.e. the one the user actually sees.

    `type="hidden"` inputs and invisible controls are dropped unless the caller
    passes `include_hidden=True` (an employer never wants a hidden input filled,
    and a hidden duplicate of a visible field would only fight over it).
    """
    main = getattr(page, "main_frame", None)
    frames = list(getattr(page, "frames", None) or [])
    if not frames and main is not None:
        frames = [main]
    if main is not None and main in frames:  # top frame first, whatever Playwright returns
        frames.remove(main)
        frames.insert(0, main)

    fields: list = []
    for index, frame in enumerate(frames):
        is_main = main is not None and frame is main
        try:
            raw = frame.evaluate(JS_EXTRACT)
        except Exception as e:  # a detached or cross-origin frame must not lose the page
            if not is_main:
                print(f"   Field probe skipped in frame {index}: {e}")
            continue
        if not isinstance(raw, list):
            continue
        in_iframe = None
        if not is_main:
            try:
                in_iframe = _text(frame.evaluate(JS_FRAME_PATH)) or _iframe_selector(frame, index)
            except Exception:
                in_iframe = _iframe_selector(frame, index)
        for raw_field in raw:
            if not isinstance(raw_field, dict):
                continue
            field = normalize_field(raw_field)
            field["in_iframe"] = in_iframe
            if not include_hidden:
                if field["type"] == "hidden":
                    continue
                if not field["visible"] and not field["dropzone"]:
                    continue
            fields.append(field)

    seen = set()
    kept = []
    for field in fields:
        key = ((field["name"] or field["label"]).strip().lower(), field["type"])
        if key in seen:
            continue
        seen.add(key)
        field["index"] = len(kept)
        kept.append(field)
    return kept
