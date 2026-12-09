"""Tests for `jobfinder.apply.form`: page → descriptors → contract field dict → prompt.

The field list decides what gets typed into a real application, so `JS_EXTRACT` is
tested against real Chromium rendering the fixture HTML — never against a Python
re-implementation of the page script. A mirror drifts the moment the script learns a
new trick, and then the suite stays green while the ATS form is read wrong (that is
how a `display:none` CV dropzone and a `div[role=checkbox]` consent box both got away).

Playwright is the `apply` extra; those tests skip when it or its browser is missing.
The pure layer (`normalize_field`, `describe_*`, the detectors) always runs.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

import jobfinder.apply.form as form
from jobfinder.apply.browser import session_available

FIXTURES = Path(__file__).resolve().parent / "fixtures"

needs_browser = pytest.mark.skipif(
    not session_available(),
    reason="pip install -e '.[apply]' && playwright install chromium",
)


# --- browser plumbing -------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    """One Chromium for the module: launching per test dominates the runtime."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture()
def page(browser):
    tab = browser.new_page()
    yield tab
    tab.close()


def _fields(page, fixture: str, **kw) -> list:
    page.goto((FIXTURES / fixture).resolve().as_uri())
    return form.extract_fields(page, **kw)


def _by_name(fields, name):
    for field in fields:
        if field["name"] == name:
            return field
    raise AssertionError(f"no field named {name!r}; have {[f['name'] for f in fields]}")


def _by_label(fields, text):
    for field in fields:
        if field["label"].lower() == text.lower():
            return field
    raise AssertionError(f"no field labelled {text!r}; have {[f['label'] for f in fields]}")


# --- the pure contract layer -------------------------------------------------------


def test_minimal_descriptor_gets_every_contract_key():
    field = form.normalize_field({"tag": "input", "name": "weird_thing"})
    assert set(form.FIELD_KEYS) <= set(field), "the contract keys must always be present"
    assert field["type"] == "text", "an <input> without a type attribute is a text box"
    assert field["label"] == "Weird thing" and field["label_src"] == "name"
    assert field["selector"] == 'input[name="weird_thing"]'
    assert field["options"] == [] and field["value"] == "" and field["checked"] is None
    assert field["in_iframe"] is None and field["visible"] is True and field["max_length"] is None


def test_contract_keys_come_first_and_keep_a_stable_order():
    field = form.normalize_field({"tag": "select", "options": [{"value": "a", "label": "A"}]})
    keys = list(field)
    assert keys[: len(form.FIELD_KEYS)] == list(
        dict.fromkeys(form.FIELD_KEYS)
    ), "the log and the prompt iterate a field; a stable prefix keeps those diffs readable"
    assert field["type"] == "select-one" and field["tag"] == "select"


def test_unknown_raw_keys_survive_normalization():
    """`JS_EXTRACT` may learn new page facts; normalize must not silently drop them."""
    field = form.normalize_field({"tag": "input", "name": "x", "page_probed_at": "2026-11-30"})
    assert field["page_probed_at"] == "2026-11-30"


def test_humanize_is_sentence_case_like_the_page_script():
    """Both layers guess labels; diverging spellings would split one field across two
    dedup keys (`how_heard_about_us` vs `How Heard About Us`)."""
    assert form._humanize("how_heard_about_us") == "How heard about us"
    assert form._humanize("custom-field.2") == "Custom field 2"
    assert form._humanize("") == ""


def test_type_aliases_and_option_coercion():
    assert form.normalize_field({"tag": "textarea"})["type"] == "textarea"
    assert form.normalize_field({"tag": "input", "type": "datetime-local"})["type"] == "date"
    assert form.normalize_field({"tag": "div", "type": "contenteditable"})["tag"] == "div"
    options = form._coerce_options([{"value": "", "label": ""}, "Netherlands", None])
    # a label-less option falls back to its value; a bare None carries nothing
    assert [o["label"] for o in options] == ["", "Netherlands", ""]
    assert [o["index"] for o in options] == [0, 1, 2]


def test_placeholder_caption_recognises_punctuation_only_variants():
    """Boards write the same emptiness as `-- choose --`, `— Choose —` or `Select…`."""
    for caption in ("-- choose --", "— Choose —", "Select an option", "please select", ""):
        assert form._is_placeholder_caption(caption), caption
    for caption in ("Netherlands", "None of the above", "Other", "32 hours"):
        assert not form._is_placeholder_caption(caption), caption


def test_real_emptyish_option_values_survive_placeholder_folding():
    """`value="none"` is an answer an employer may expect; the folding is caption-led."""
    options, placeholder = form._placeholder_options(
        [{"value": "none", "label": "None"}, {"value": "", "label": "Select"}], ""
    )
    assert [(o["value"], o["label"]) for o in options] == [("none", "None")]
    assert placeholder == "Select"


def test_required_reads_typography_in_the_languages_our_boards_use():
    assert form.normalize_field({"label": "Last name *"})["required"] is True
    assert form._looks_required("E-Mail Adresse (Pflichtfeld)") is True
    assert form._looks_required("Datum (verplicht)") is True
    assert form._looks_required("Where are you from?") is False
    assert form._looks_required("Date of birth **") is True, "a doubled star is still a mark"


def test_a_required_mark_in_any_glyph_boards_write_is_understood():
    """Lever/Jobgether print U+2731 in <span class="required">, not `*`; a fullwidth
    ＊ turns up in Japanese boards. Missing them read a required field as optional and
    the application got submitted with an empty name."""
    for label in ("Full name✱", "Full name ✱", "Email✳", "Name✱: ", "Vorname ✲"):
        assert form._looks_required(label), label
    assert form._looks_required("名前＊") is True
    assert form._looks_required("E-mail:") is False, "a colon alone is not a mark"
    assert form._looks_required("optional field") is False


def test_a_label_keeps_only_the_words_a_person_reads():
    """The mark stays available on raw_label for required-ness, but the label feeds the
    mapping prompt and identity matching: `Full name✱` must not become a new key."""
    assert form._clean_label("Full name✱") == "Full name"
    assert form._clean_label("Work authorization *") == "Work authorization"
    assert form._clean_label("Phone *: ") == "Phone"
    assert form._clean_label("E-mail:") == "E-mail"
    assert form._clean_label("Preferred name (optional)") == "Preferred name (optional)"
    field = form.normalize_field({"tag": "input", "type": "text", "label": "Email✱"})
    assert field["label"] == "Email" and field["required"] is True


def test_max_length_and_selector_fallbacks():
    assert form.normalize_field({"max_length": "300"})["max_length"] == 300
    assert form.normalize_field({"max_length": "500000"})["max_length"] == 500000
    assert form.normalize_field({"tag": "input", "id": "f.2"})["selector"] == "#f\\.2"
    assert (
        form.normalize_field({"tag": "div", "type": "contenteditable"})["selector"]
        == '[contenteditable="true"]'
    )


def test_captcha_detected_from_markup_alone():
    flagged = form.normalize_field({"tag": "div", "cls": "cf-turnstile", "id": "cf-widget"})
    assert flagged["is_captcha"] is True and flagged["captcha_kind"] == "turnstile"
    assert (
        form.normalize_field({"tag": "input", "name": "g-recaptcha-response"})["is_captcha"] is True
    )
    assert form.normalize_field({"tag": "input", "name": "how_heard"})["is_captcha"] is False


def test_describe_one_renders_options_groups_and_guards():
    line = form.describe_one(
        form.normalize_field(
            {
                "tag": "select",
                "type": "select-one",
                "label": "Weekly availability",
                "name": "hours_per_week",
                "group": "Energy Transition Analyst",
                "options": [
                    {"value": "32", "label": "32 hours"},
                    {"value": "36", "label": "36 hours"},
                ],
            },
            index=3,
        )
    )
    assert line.startswith('[3] select-one "Weekly availability" (name=hours_per_week')
    assert "options: 32 hours; 36 hours" in line and "optional" in line

    captcha = form.describe_one(
        form.normalize_field({"tag": "div", "cls": "h-captcha", "index": 7}, index=7)
    )
    assert "[captcha:hcaptcha]" in captcha
    dropzone = form.describe_one(
        form.normalize_field({"tag": "input", "type": "file", "name": "cv", "dropzone": True})
    )
    assert "[dropzone]" in dropzone


def test_describe_one_skips_unfillable_types():
    for ftype in ("submit", "button", "hidden"):
        assert form.describe_one({"type": ftype, "index": 0, "label": "x"}) == ""


def test_visible_and_required_helpers_ignore_non_fields():
    fields = [
        form.normalize_field({"tag": "input", "name": "a", "required": True}),
        form.normalize_field({"tag": "input", "type": "hidden", "name": "csrf"}),
        form.normalize_field({"tag": "input", "type": "submit", "name": "send"}),
        form.normalize_field({"tag": "input", "type": "text", "name": "b", "visible": False}),
    ]
    assert [f["name"] for f in form.visible_fields(fields)] == ["a"]
    assert [f["name"] for f in form.required_fields(fields)] == ["a"]


# --- the page script, in a real browser -------------------------------------------


@needs_browser
def test_labelled_form_reads_every_label_as_a_human_sees_it(page):
    fields = _fields(page, "apply_lever_form.html")
    assert _by_name(fields, "first_name")["label"] == "First name"
    assert _by_name(fields, "first_name")["label_src"] == "for"
    assert _by_name(fields, "linkedin_url")["label"] == "LinkedIn profile"
    assert _by_name(fields, "cover_letter")["label"] == "Cover letter (optional)"

    privacy = _by_name(fields, "privacy_policy")
    assert privacy["label"] == "I agree to the privacy policy", "the wrapping <label>"
    assert privacy["raw_label"].endswith("*"), "required stays derivable from the raw text"


@needs_browser
def test_field_named_only_by_its_name_attr_still_reports_the_guess(page):
    fields = _fields(page, "apply_plain_form.html")
    orphans = [f for f in fields if f["label_src"] == "name"]
    assert [f["name"] for f in orphans] == ["breng_datum"]
    assert orphans[0]["label"] == "Breng datum"


@needs_browser
def test_an_unlabelled_input_never_inherits_a_neighbours_question(page):
    """The field after "Full name (required)" has no label of its own: wearing the
    form's boilerplate paragraph or the previous question as its label would make the
    mapper answer the wrong question with total confidence."""
    fields = _fields(page, "apply_plain_form.html")
    labels = {f["label"] for f in fields}
    assert "Please complete every required field before submitting." not in labels
    assert "Full name (required)" in labels
    assert _by_name(fields, "breng_datum")["label"] == "Breng datum"


@needs_browser
def test_aria_labelledby_labels_a_form_without_labels_or_form_tag(page):
    fields = _fields(page, "apply_aria_form.html")
    name = _by_label(fields, "Full name")
    assert name["label_src"] == "labelledby" and name["id"] == "f-name"
    assert name["required"] is True and name["autocomplete"] == "name"
    assert name["inputmode"] == "text"
    email = _by_label(fields, "Email address")
    assert email["hint"] == "Use a personal address; work addresses delay the process."


@needs_browser
def test_hints_and_groups_come_from_the_page_structure(page):
    fields = _fields(page, "apply_lever_form.html")
    assert _by_name(fields, "phone")["hint"] == "Include your country code."
    assert _by_name(fields, "email")["hint"].startswith("We'll only use this")
    assert _by_label(fields, "Email address")["group"] == "Personal details"
    assert _by_name(fields, "cover_letter")["group"] == "Why Overstory?"


@needs_browser
def test_radio_group_collapses_into_one_field_with_its_own_option_selectors(page):
    fields = _fields(page, "apply_plain_form.html")
    radios = [f for f in fields if f["type"] == "radio"]
    assert len(radios) == 1, "three inputs, one question"
    group = radios[0]
    assert group["name"] == "work_permit"
    assert group["selector"] == 'input[name="work_permit"]'
    assert [o["value"] for o in group["options"]] == ["eu", "permit", "sponsor"]
    assert [o["label"] for o in group["options"]] == [
        "I hold an EU passport",
        "I need a residence permit",
        "I need visa sponsorship",
    ]
    assert all(o["selector"] for o in group["options"]), "the engine ticks one member"
    # labelled by the group question, and the legend's asterisk carries through
    assert group["label"] == "Work authorization" and group["required"] is True
    assert group["group"] == "Work authorization *"
    assert group["checked"] is True and group["value"] == "permit"


@needs_browser
def test_radiogroup_question_comes_from_its_aria_labelledby_and_svg_text_is_not_an_option(page):
    """Workable: the question is the radiogroup's aria-labelledby (no <legend>), and the
    SVG circle's `<desc>` must not leak into option captions — before the fix the group
    read as "CA 11972" with "SVGs not supported by this browser." on every option, so
    the mapper had no question to answer and the run stopped on needs_input."""
    fields = _fields(page, "apply_workable_radio.html")
    radios = [f for f in fields if f["type"] == "radio"]
    assert len(radios) == 1
    group = radios[0]
    assert group["label"] == "How did you hear about us and this opportunity?"
    assert group["required"] is True
    assert [o["label"] for o in group["options"]] == ["Referral", "Other source"]


@needs_browser
def test_a_label_for_a_file_input_is_not_a_second_upload(page):
    """Workable's "Choose file" is the <label for> of the resume input: one upload, not
    two (the label used to come back as its own lazy-upload field)."""
    files = [f for f in _fields(page, "apply_label_upload.html") if f["type"] == "file"]
    assert len(files) == 1
    assert files[0]["name"] == "resume", "the field that stays is the real input"


@needs_browser
def test_empty_placeholder_option_becomes_the_placeholder(page):
    fields = _fields(page, "apply_plain_form.html")
    select = _by_name(fields, "hours_per_week")
    assert select["placeholder"] == "-- choose --"
    assert [o["value"] for o in select["options"]] == ["32", "36", "40"]
    assert select["value"] == "40" and select["checked_by_default"] is True


@needs_browser
def test_custom_dropdown_exposes_its_role_options_and_placeholder(page):
    """Ashby/Workday-style div[role=combobox]: the options only exist as DOM nodes."""
    fields = _fields(page, "apply_aria_form.html")
    zone = _by_label(fields, "Time zone")
    assert zone["type"] == "select-one" and zone["id"] == "f-timezone"
    assert [o["value"] for o in zone["options"]] == ["UTC+1", "UTC+0", "UTC-5"]
    assert all(o["selector"] for o in zone["options"])
    assert zone["placeholder"] == "Select a time zone", "so the mapper sees nothing chosen"


@needs_browser
def test_contenteditable_and_role_checkbox_are_fields(page):
    """A rich-text answer box and a div[role=checkbox] consent toggle are both fillable;
    missing the consent box means submitting a form the board rejects."""
    fields = _fields(page, "apply_aria_form.html")
    why = _by_label(fields, "Why this company? (required)")
    assert why["type"] == form.CONTENTEDITABLE and why["required"] is True
    consent = _by_label(fields, "I consent to Northwind storing my application data for 12 months")
    assert consent["type"] == "checkbox" and consent["checked"] is False
    assert consent["id"] == "f-consent"


@needs_browser
def test_pre_checked_consent_box_is_flagged_as_not_our_tick(page):
    """A marketing box the board pre-ticked must never read as the candidate's opt-in."""
    fields = _fields(page, "apply_lever_form.html")
    marketing = _by_name(fields, "marketing_optin")
    assert marketing["checked"] is True and marketing["checked_by_default"] is True
    privacy = _by_name(fields, "privacy_policy")
    assert privacy["checked"] is False and privacy["checked_by_default"] is False
    assert privacy["required"] is True and _by_name(fields, "first_name")["required"] is True


@needs_browser
def test_hidden_inputs_dropped_by_default_kept_when_asked(page):
    default = _fields(page, "apply_lever_form.html")
    assert all(f["name"] != "authenticity_token" for f in default)
    assert all(f["name"] != "portfolio_url" for f in default), "the `hidden` attr too"
    kept = _fields(page, "apply_lever_form.html", include_hidden=True)
    csrf = _by_name(kept, "authenticity_token")
    assert csrf["type"] == "hidden" and csrf["visible"] is False
    assert _by_name(kept, "portfolio_url")["name"] == "portfolio_url"
    assert len(kept) > len(default)


@needs_browser
def test_dropzone_input_is_fillable_even_though_display_none(page):
    """The CV upload is the whole application. Lever hides the <input> behind a
    wrapper, so reporting it invisible would drop the upload from the plan."""
    fields = _fields(page, "apply_lever_form.html")
    resume = _by_name(fields, "resume")
    assert resume["type"] == "file" and resume["dropzone"] is True
    assert resume["visible"] is True, "the wrapper is the UI; the input is fillable"
    assert resume["file_accept"] == ".pdf,.docx" and resume["required"] is True
    line = form.describe_one(resume)
    assert "[dropzone]" in line and "accept=.pdf,.docx" in line


@needs_browser
def test_plain_file_input_is_not_a_dropzone(page):
    fields = _fields(page, "apply_plain_form.html")
    cv = _by_name(fields, "cv")
    assert cv["type"] == "file" and cv["dropzone"] is False
    assert cv["file_accept"] == "application/pdf"


@needs_browser
def test_captcha_widget_is_reported_and_marked_never_automated(page):
    """The engine refuses to submit *because* it can see the bot check."""
    fields = _fields(page, "apply_lever_form.html")
    captcha = [f for f in fields if f["is_captcha"]]
    assert len(captcha) == 1
    assert captcha[0]["captcha_kind"] == "recaptcha"
    assert form.describe_one(captcha[0]).count("[captcha:recaptcha]") == 1

    aria = [f for f in _fields(page, "apply_aria_form.html") if f["is_captcha"]]
    assert len(aria) == 1 and aria[0]["captcha_kind"] == "turnstile"


@needs_browser
def test_indexes_are_dom_order_and_gapless(page):
    fields = _fields(page, "apply_lever_form.html")
    assert [f["index"] for f in fields] == list(range(len(fields)))
    assert fields.index(_by_name(fields, "first_name")) < fields.index(
        _by_name(fields, "privacy_policy")
    )


@needs_browser
def test_required_and_visible_helpers_over_a_real_page(page):
    fields = _fields(page, "apply_lever_form.html")
    assert {f["name"] for f in form.required_fields(fields)} >= {
        "first_name",
        "last_name",
        "email",
        "privacy_policy",
        "resume",
    }
    assert all(f["visible"] for f in form.visible_fields(fields))
    assert not any(f["type"] in form._BUTTON_TYPES for f in form.visible_fields(fields))


@needs_browser
def test_lever_row_markup_yields_the_captions_a_human_reads(page):
    """Lever's rows have no `label[for]`: the <label> wraps caption *and* control, so
    reading the wrapped textContent handed back "Current location No location found.
    Try entering a different location" — a question that is not one, which the mapper
    then answered with total confidence. Only nodes outside the control's own
    container are the caption."""
    fields = _fields(page, "apply_lever_rows.html")
    assert _by_name(fields, "name")["label"] == "Full name"
    assert _by_name(fields, "location")["label"] == "Current location"
    assert _by_name(fields, "work_location")["label"] == "Where do you need to work from?"
    assert not any("No location found" in f["label"] for f in fields)
    assert not any("Loading" in f["label"] for f in fields), "the field's live status text"
    # the ✱ glyph carries required-ness through the wrapped label
    assert _by_name(fields, "name")["required"] is True
    assert _by_name(fields, "name")["raw_label"] == "Full name✱"
    assert _by_name(fields, "location")["required"] is False


@needs_browser
def test_lever_hides_its_cv_input_behind_opacity_and_we_still_find_it(page):
    """`display:none` would be the easy case; Lever keeps the input in layout at
    opacity 0 inside a styled <a>, so the CV field is invisible only to the eye."""
    fields = _fields(page, "apply_lever_rows.html")
    resume = _by_name(fields, "resume")
    assert resume["type"] == "file" and resume["visible"] is True
    assert resume["label"] == "Resume/CV" and resume["required"] is True


@needs_browser
def test_describe_fields_numbers_every_visible_field(page):
    fields = _fields(page, "apply_lever_form.html")
    visible = form.visible_fields(fields)
    lines = form.describe_fields(fields).splitlines()
    assert len(lines) == len(visible)
    for line, field in zip(lines, visible, strict=True):
        star = "*" if field["required"] else ""
        assert line.startswith(f'[{field["index"]}] {field["type"]}{star} "'), line


@needs_browser
def test_a_field_rendered_twice_stays_one_field(page):
    """A control the page renders twice — once in the parent, once in a preview iframe
    — must stay one field, or the engine fills the hidden copy. A subframe's fields
    carry the selector that reaches them."""
    page.set_content(
        '<h2>Main</h2><input name="naam" aria-label="Full name">'
        '<iframe name="apply_frame" srcdoc="'
        "<input name='iframe_only' aria-label='Inside the frame'>"
        "<input name='naam' aria-label='Full name'>\"></iframe>"
    )
    fields = form.extract_fields(page)
    assert [f["index"] for f in fields] == list(range(len(fields)))
    assert [f["name"] for f in fields] == ["naam", "iframe_only"], "first copy wins"
    assert _by_name(fields, "naam")["in_iframe"] is None
    assert _by_name(fields, "iframe_only")["in_iframe"] == 'iframe[name="apply_frame"]'


class _FakeFrame:
    """Stands in for a Playwright frame so the frame-failure paths are testable."""

    def __init__(self, descriptors, frame_path="", name=""):
        self.descriptors = descriptors
        self.frame_path = frame_path
        self.name = name
        self.url = ""

    def evaluate(self, script):
        if script is form.JS_EXTRACT:
            return self.descriptors
        return self.frame_path


class _FakePage:
    """The two attributes `extract_fields` reads off a page."""

    def __init__(self, main, subframes=()):
        self.main_frame = main
        self.frames = [main, *subframes]


def test_a_failing_frame_only_costs_that_frame():
    class _Broken(_FakeFrame):
        def evaluate(self, script):
            raise RuntimeError("cross-origin frame")

    main = _FakeFrame([{"tag": "input", "name": "naam", "label": "Full name"}])
    fields = form.extract_fields(_FakePage(main, [_Broken([], name="bad")]))
    assert [f["name"] for f in fields] == ["naam"]
    assert [f["index"] for f in fields] == [0]


def test_extract_fields_survives_an_empty_page():
    assert form.extract_fields(_FakePage(_FakeFrame([]))) == []


# --- the page script itself --------------------------------------------------------


def test_js_extract_is_a_self_contained_es5_script():
    js = form.JS_EXTRACT
    assert js.strip().startswith("(function"), "must be one evaluated expression"
    assert js.strip().endswith("})();")
    for banned in ("=>", "const ", "let ", "import ", "require(", "await "):
        assert banned not in js, f"{banned!r} is not ES5-safe / not allowed in page.evaluate"
    for needed in ("input,select,textarea", "aria-labelledby", "fieldset", "aria-describedby"):
        assert needed in js, f"the probe no longer looks at {needed}"


def test_js_extract_compiles():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(form.JS_EXTRACT)
        path = fh.name
    done = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_frame_path_script_is_a_single_expression():
    js = form.JS_FRAME_PATH
    assert js.strip().startswith("(function") and js.strip().endswith("})()")
    assert "frameElement" in js
