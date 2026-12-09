"""Tests for the auto-apply answer mapper: deterministic overrides, refusal rules.

Nothing here touches a network or a browser: fields are hand-built per the flat
field-dict contract (see jobfinder.apply.form), the LLM seam (`_map_json`) is never
called, and `describe_fields` / the lazy resume import are monkeypatched — so the
module under test is exercised purely as data-in / data-out.
"""

import jobfinder.apply.mapping as mapping


# --- field builders (the flat field-dict contract) ------------------------------------


def _field(index: int, **kw) -> dict:
    """A field dict carrying every contract key, with defaults filled in."""
    base = {
        "index": index,
        "tag": "input",
        "type": "text",
        "name": "",
        "id": "",
        "label": "",
        "hint": "",
        "required": False,
        "options": [],
        "multiple": False,
        "placeholder": "",
        "max_length": None,
        "autocomplete": "",
        "group": "",
        "visible": True,
        "value": "",
        "checked": None,
        "file_accept": "",
        "selector": f"#f{index}",
        "in_iframe": None,
    }
    base.update(kw)
    return base


def _identity(**kw) -> dict:
    """A dossier shaped like identity.load_identity() returns, all blocks present."""
    ident = {
        "full_name": "Milo Sanders",
        "first_name": "Milo",
        "middle_name": "",
        "last_name": "Sanders",
        "email": "milo@example.org",
        "phone": "+31 6 12345678",
        "location": "Amsterdam, Netherlands",
        "linkedin": "https://linkedin.com/in/milosanders",
        "github": "https://github.com/milosanders",
        "website": "https://milosanders.dev",
        "pronouns": "he/him",
        "consent": {
            "privacy_policy": True,
            "terms": True,
            "marketing": False,
            "create_account_receive_jobs": False,
            "data_sharing": False,
            "third_party_vendors": True,
        },
        "answers": {},
        "custom_answers": {},
        "demographics": {},
        "documents": {},
    }
    ident.update(kw)
    return ident


_DOCS = {
    "resume": "Milo Sanders — Senior Software Engineer\nProfessional Experience\n- Built X",
    "cover_letter": "Dear hiring team, I have shipped climate software for six years.",
    "resume_files": {"resume": "/tmp/Resume_Acme.pdf", "cover_letter": "/tmp/CL_Acme.pdf"},
}

_COUNTRY_OPTIONS = [
    {"value": "", "label": "Select a country"},
    {"value": "de", "label": "Germany"},
    {"value": "nl", "label": "Netherlands"},
]


def _overrides(fields, identity=None, docs=None):
    return mapping.identity_overrides(fields, identity or _identity(), docs or _DOCS)


# --- identity_overrides: the fields the LLM never needs -------------------------------


def test_identity_fills_name_email_phone():
    fields = [
        _field(0, label="First name", name="first_name"),
        _field(1, label="Last name", name="last_name"),
        _field(2, label="Email address", name="email", type="email"),
        _field(3, label="Phone", name="phone", type="tel"),
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "fill" and forced[0]["value"] == "Milo"
    assert forced[1]["value"] == "Sanders"
    assert forced[2]["value"] == "milo@example.org"
    assert forced[3]["value"] == "+31 6 12345678"
    assert all(a["confidence"] == 2 for a in forced.values())


def test_identity_prefers_the_autocomplete_attribute_over_a_label_guess():
    """`autocomplete="given-name"` is the form telling us exactly what it wants."""
    fields = [_field(0, label="Surname", name="field_88", autocomplete="given-name")]
    assert _overrides(fields)[0]["value"] == "Milo"


def test_full_name_field_combines_first_and_last():
    fields = [_field(0, label="Name", name="applicant[name]")]
    assert _overrides(fields)[0]["value"] == "Milo Sanders"


def test_links_and_pronouns_come_from_the_dossier():
    fields = [
        _field(0, label="LinkedIn profile", name="linkedin"),
        _field(1, label="GitHub", name="github"),
        _field(2, label="Pronouns", name="pronouns"),
    ]
    forced = _overrides(fields)
    assert forced[0]["value"].endswith("/in/milosanders")
    assert forced[1]["value"].endswith("github.com/milosanders")
    assert forced[2]["value"] == "he/him"


def test_address_fields_split_the_location_line():
    """A resume contact line only carries "City, Country" — split it sensibly."""
    fields = [
        _field(0, label="City", name="locality"),
        _field(1, label="Country", name="country"),
        _field(2, label="Postal code", name="postal_code"),
    ]
    forced = _overrides(fields)
    assert forced[0]["value"] == "Amsterdam"
    assert forced[1]["value"] == "Netherlands"
    assert 2 not in forced  # we do not have it: leave the field to the LLM


def test_country_select_matches_the_option_label_not_the_placeholder():
    fields = [
        _field(
            0,
            label="Country",
            name="country",
            tag="select",
            type="select-one",
            options=_COUNTRY_OPTIONS,
        )
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "fill"
    assert forced[0]["options"] == ["Netherlands"]


def test_blank_identity_leaves_the_field_to_the_llm():
    ident = _identity(email="", phone="", first_name="", last_name="", full_name="", location="")
    fields = [
        _field(0, label="Email address", type="email", required=True),
        _field(1, label="Phone", type="tel"),
    ]
    assert _overrides(fields, identity=ident) == {}


# --- uploads ---------------------------------------------------------------------------


def test_cv_dropzone_uploads_the_resume_and_carries_the_file_map():
    fields = [
        _field(
            0,
            label="Upload your CV",
            name="resume",
            type="file",
            required=True,
            file_accept=".pdf,.doc",
        )
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "file"
    assert forced[0]["document"] == "resume"
    assert forced[0]["value"] == "/tmp/Resume_Acme.pdf"
    # The engine picks the concrete path against file_accept, so it needs every known one.
    assert forced[0]["files"]["resume"] == "/tmp/Resume_Acme.pdf"
    assert forced[0]["files"]["cover_letter"] == "/tmp/CL_Acme.pdf"


def test_cover_letter_dropzone_uses_the_letter():
    fields = [_field(0, label="Cover letter or motivation letter", type="file", required=True)]
    forced = _overrides(fields)
    assert forced[0]["document"] == "cover_letter"
    assert forced[0]["value"] == "/tmp/CL_Acme.pdf"


def test_anonymous_upload_falls_back_to_the_resume_never_skip():
    """A required file field must never stay empty: an unlabeled dropzone gets the CV."""
    fields = [_field(0, label="Attach file", name="attachment", type="file", required=True)]
    forced = _overrides(fields)
    assert forced[0]["action"] == "file" and forced[0]["document"] == "resume"


def test_upload_without_any_document_is_still_a_file_answer():
    fields = [_field(0, label="Upload CV", type="file", required=True)]
    forced = _overrides(fields, docs={"resume": "", "cover_letter": "", "resume_files": {}})
    assert forced[0]["action"] == "file" and forced[0]["value"] == ""


# --- consent ---------------------------------------------------------------------------


def test_privacy_consent_checked_marketing_never():
    fields = [
        _field(0, label="I agree to the privacy policy", name="privacy", type="checkbox"),
        _field(
            1, label="Send me marketing emails and job alerts", name="marketing", type="checkbox"
        ),
        _field(2, label="Create an account to receive similar jobs", type="checkbox"),
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "check"
    assert forced[0]["reason"].startswith("consent policy")
    assert forced[1]["action"] == "uncheck"
    assert forced[2]["action"] == "uncheck"
    assert "marketing" in forced[1]["reason"]


def test_data_sharing_only_when_identity_allows_it():
    fields = [_field(0, label="Share my data with partners and affiliates", type="checkbox")]
    assert _overrides(fields)[0]["action"] == "uncheck"
    ident = _identity(consent={"privacy_policy": True, "data_sharing": True})
    allowed = _overrides(fields, identity=ident)[0]
    assert allowed["action"] == "check" and "data sharing allowed" in allowed["reason"]


def test_refused_consent_is_not_reported_as_a_gap():
    """A refused marketing box is a decision; the engine must submit anyway."""
    fields = [
        _field(0, label="Send me marketing emails", type="checkbox", required=True),
        _field(1, label="I accept the terms", type="checkbox", required=True),
    ]
    answers = _overrides(fields)
    assert answers[0]["action"] == "uncheck"
    assert mapping.unresolved_required(fields, answers) == []


def test_consent_yes_no_select_is_answered_as_an_option():
    fields = [
        _field(
            0,
            label="Do you consent to the processing of my personal data?",
            tag="select",
            type="select-one",
            options=[
                {"value": "", "label": "Select"},
                {"value": "y", "label": "Yes, I consent"},
                {"value": "n", "label": "No, I do not consent"},
            ],
        )
    ]
    assert _overrides(fields)[0]["options"] == ["Yes, I consent"]


def test_a_non_boolean_select_is_never_treated_as_consent():
    """ "How would you like to hear about future roles?" is a preference, not marketing."""
    fields = [
        _field(
            0,
            label="How would you like to hear from us about future roles?",
            tag="select",
            type="select-one",
            options=[{"value": "email", "label": "Email"}, {"value": "phone", "label": "Phone"}],
        )
    ]
    assert _overrides(fields) == {}


# --- demographics ----------------------------------------------------------------------


def test_date_of_birth_without_demographics_is_surfaced_not_invented():
    """The design rule: a demographic we were never told is a `skip` with the demographic
    reason — never `question` (which would stall the whole run) and never a guess — so a
    *required* one surfaces through unresolved_required instead."""
    fields = [_field(0, label="Date of birth", name="dob", type="date", required=True)]
    forced = _overrides(fields)
    assert forced[0]["action"] == "skip"
    assert forced[0]["reason"] == "demographic: not answered in apply_identity.json"
    gaps = mapping.unresolved_required(fields, forced)
    assert [g["index"] for g in gaps] == [0]
    assert "demographic" in gaps[0]["reason"]


def test_date_of_birth_fills_from_demographics():
    ident = _identity(demographics={"date_of_birth": "1990-05-04"})
    fields = [_field(0, label="Date of birth", name="dob", type="date")]
    assert _overrides(fields, identity=ident)[0]["value"] == "1990-05-04"


def test_year_of_birth_select_gets_the_year_not_the_full_date():
    ident = _identity(demographics={"date_of_birth": "1990-05-04"})
    fields = [
        _field(
            0,
            label="Year of birth",
            tag="select",
            type="select-one",
            options=[{"value": "1990", "label": "1990"}],
        )
    ]
    assert _overrides(fields, identity=ident)[0]["options"] == ["1990"]


def test_gender_select_only_from_demographics():
    options = [
        {"value": "", "label": "Select"},
        {"value": "f", "label": "Female"},
        {"value": "m", "label": "Male"},
    ]
    fields = [
        _field(0, label="Gender", name="gender", tag="select", type="select-one", options=options)
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "skip"
    assert forced[0]["reason"] == "demographic: not answered in apply_identity.json"

    ident = _identity(demographics={"gender": "Male"})
    filled = _overrides(fields, identity=ident)
    assert filled[0]["action"] == "fill" and filled[0]["options"] == ["Male"]


def test_optional_demographic_stays_out_of_unresolved():
    fields = [
        _field(0, label="Gender", name="gender", tag="select", type="select-one", required=False)
    ]
    assert mapping.unresolved_required(fields, _overrides(fields)) == []


# --- refusals that must never become guesses -------------------------------------------


def test_captcha_sso_and_password_fields_are_skipped():
    fields = [
        _field(0, label="I'm not a robot", name="g-recaptcha-response"),
        _field(1, label="Sign in with Google", type="button"),
        _field(2, label="Password", type="password"),
    ]
    forced = _overrides(fields)
    assert all(a["action"] == "skip" for a in forced.values())
    assert "never automated" in forced[0]["reason"]


def test_a_honeypot_is_skipped_not_answered():
    """A honeypot is a trap: a human never sees it, a bot fills it, and filling it marks
    the submission as automated. It must be skipped deterministically, never left to the
    LLM to guess at (Education First's "honey-pot" field, seen live Dec 2026)."""
    fields = [
        _field(0, label="honeypot", name="honey-pot"),
        _field(1, label="Do not fill this field", name="leave_blank"),
    ]
    forced = _overrides(fields)
    assert all(a["action"] == "skip" for a in forced.values())
    assert all("honeypot" in a["reason"] for a in forced.values())


def test_an_untouched_radio_group_is_answered_not_treated_as_prefilled():
    """The extractor records value="on" for an unchecked radio too; that is not an answer."""
    options = [{"value": "y", "label": "Yes"}, {"value": "n", "label": "No"}]
    fields = [
        _field(
            0,
            label="Do you require sponsorship?",
            type="radio",
            value="on",
            checked=False,
            options=options,
            required=True,
        )
    ]
    assert _overrides(fields)[0]["action"] == "question"
    ident = _identity(answers={"needs_sponsorship": "No"})
    answered = _overrides(fields, identity=ident)[0]
    # A radio group is ticked, not typed into: the label is in `value` for the engine.
    assert answered["action"] == "check"
    assert answered["value"] == "No" and answered["options"] == ["No"]


def test_a_select_stays_a_fill_with_the_chosen_label_in_options():
    fields = [
        _field(
            0,
            label="Country",
            name="country",
            tag="select",
            type="select-one",
            options=_COUNTRY_OPTIONS,
        )
    ]
    answer = _overrides(fields)[0]
    assert answer["action"] == "fill" and answer["options"] == ["Netherlands"]
    assert answer["value"] == ""


def test_a_checked_consent_box_is_left_as_the_page_has_it():
    fields = [_field(0, label="I agree to the terms", type="checkbox", value="on", checked=True)]
    assert _overrides(fields)[0]["reason"] == "pre-filled"


def test_an_extractor_detected_captcha_is_skipped_without_keyword_help():
    """form.py detects the vendor; the mapper must not propose a value it can't fill."""
    fields = [
        _field(
            0,
            label="Please confirm",
            name="cf-turnstile-response",
            is_captcha=True,
            captcha_kind="cloudflare",
        )
    ]
    forced = _overrides(fields)
    assert forced[0]["action"] == "skip" and "never automated" in forced[0]["reason"]


def test_salary_expectation_is_a_question_without_a_number():
    fields = [_field(0, label="Salary expectation", name="salary", type="number", required=True)]
    forced = _overrides(fields)
    assert forced[0]["action"] == "question"
    assert mapping.needs_human(forced)


def test_salary_expectation_fills_when_known():
    ident = _identity(answers={"salary_expectation": "90000"})
    fields = [_field(0, label="Desired salary", type="number")]
    assert _overrides(fields, identity=ident)[0]["value"] == "90000"


def test_sponsorship_question_uses_the_stored_answer():
    fields = [
        _field(
            0,
            label="Will you now or in the future require sponsorship?",
            tag="select",
            type="select-one",
            options=[{"value": "y", "label": "Yes"}, {"value": "n", "label": "No"}],
            required=True,
        )
    ]
    assert _overrides(fields)[0]["action"] == "question"  # never guessed
    ident = _identity(answers={"needs_sponsorship": "No"})
    answered = _overrides(fields, identity=ident)[0]
    assert answered["action"] == "fill" and answered["options"] == ["No"]


def test_work_authorization_answer_when_the_question_is_not_about_sponsorship():
    ident = _identity(answers={"work_authorization": "EU citizen", "needs_sponsorship": "No"})
    fields = [_field(0, label="Are you legally authorized to work in the US?")]
    assert _overrides(fields, identity=ident)[0]["value"] == "EU citizen"


def test_how_did_you_hear_only_when_recorded():
    fields = [_field(0, label="How did you hear about us?", name="source")]
    assert _overrides(fields) == {}  # nothing recorded → the LLM gets a turn
    ident = _identity(answers={"how_heard": "company website"})
    assert _overrides(fields, identity=ident)[0]["value"] == "company website"


def test_stored_answer_bank_matches_by_substring():
    ident = _identity(custom_answers={"relocation": "I am already based in Amsterdam."})
    fields = [
        _field(0, label="Do you require relocation support?", tag="textarea", type="textarea")
    ]
    answer = _overrides(fields, identity=ident)[0]
    assert answer["action"] == "fill"
    assert answer["value"] == "I am already based in Amsterdam."


def test_a_short_bank_key_does_not_claim_every_field():
    ident = _identity(custom_answers={"why": "because"})
    fields = [_field(0, label="First name")]
    assert _overrides(fields, identity=ident)[0]["value"] == "Milo"


def test_pre_filled_fields_are_left_alone():
    fields = [_field(0, label="Country", name="country", value="Netherlands")]
    assert _overrides(fields)[0] == mapping._answer("skip", reason="pre-filled")


# --- merge / parse ---------------------------------------------------------------------


def test_merge_gives_forced_entries_precedence():
    llm = {
        0: mapping._answer("fill", value="Milo the Impostor", reason="model guess"),
        5: mapping._answer("fill", value="Six years in climate tech", reason="resume"),
    }
    forced = {0: mapping._answer("fill", value="Milo Sanders", reason="identity: full_name")}
    merged = mapping.merge_answers(llm, forced)
    assert merged[0]["value"] == "Milo Sanders"
    assert merged[0]["reason"] == "identity: full_name"
    assert merged[5]["value"] == "Six years in climate tech"  # untouched LLM answer


def test_merge_completes_partial_answer_dicts():
    merged = mapping.merge_answers({1: {"action": "question"}}, {2: {"value": "x"}})
    assert merged[1] == {
        "action": "question",
        "value": "",
        "options": [],
        "document": "none",
        "confidence": 0,  # an answer that states no score is not a confident one
        "reason": "",
        "files": {},
    }
    assert merged[2]["action"] == "skip"


def test_parse_answer_map_drops_unknown_indices_and_coerces_defaults():
    fields = [
        _field(0, label="Why us?", tag="textarea", type="textarea"),
        _field(1, label="City"),
    ]
    data = {
        "answers": [
            {"index": 0, "action": "fill", "reason": "from the resume", "confidence": 2},
            {
                "index": 1,
                "action": "fill",
                "value": "**Amsterdam**",
                "options": None,
                "document": "resume",
                "confidence": 1,
                "reason": "dossier",
            },
            {"index": 99, "action": "fill", "value": "invented", "confidence": 0, "reason": "?"},
            "not a dict",
        ]
    }
    parsed = mapping.parse_answer_map(data, fields)
    assert set(parsed) == {0, 1}
    assert parsed[0]["value"] == "" and parsed[0]["options"] == []
    assert parsed[0]["document"] == "none"
    assert parsed[1]["value"] == "Amsterdam"  # markdown stripped for a one-line input
    assert parsed[1]["options"] == []


def test_parse_answer_map_tolerates_junk():
    fields = [_field(0)]
    assert mapping.parse_answer_map(None, fields) == {}
    assert mapping.parse_answer_map({"answers": "nope"}, fields) == {}
    assert mapping.parse_answer_map({"answers": [{"index": "x", "action": "fill"}]}, fields) == {}
    # An action we do not know becomes a skip, with the oddity kept in the reason.
    weird = mapping.parse_answer_map(
        {"answers": [{"index": 0, "action": "telepathy", "confidence": 2, "reason": "r"}]}, fields
    )
    assert weird[0]["action"] == "skip" and "telepathy" in weird[0]["reason"]


def test_parse_answer_map_respects_the_field_max_length():
    fields = [_field(0, label="Nickname", max_length=12)]
    value = "supercalifragilistic"
    parsed = mapping.parse_answer_map(
        {
            "answers": [
                {"index": 0, "action": "fill", "value": value, "confidence": 1, "reason": "r"}
            ]
        },
        fields,
    )
    assert len(parsed[0]["value"]) <= 12  # no space to cut at → hard cut inside the cap


def test_parse_answer_map_turns_a_radio_choice_into_a_tick():
    """The model returns fill+options; the engine ticks a radio group by `check`."""
    radio = [
        _field(
            0,
            label="Remote?",
            type="radio",
            options=[{"value": "y", "label": "Yes"}, {"value": "n", "label": "No"}],
        )
    ]
    parsed = mapping.parse_answer_map(
        {
            "answers": [
                {
                    "index": 0,
                    "action": "fill",
                    "options": ["No"],
                    "confidence": 2,
                    "reason": "dossier",
                }
            ]
        },
        radio,
    )
    assert parsed[0]["action"] == "check" and parsed[0]["value"] == "No"
    # a select keeps the contract shape
    select = [
        _field(
            0,
            label="Country",
            tag="select",
            type="select-one",
            options=[{"value": "nl", "label": "Netherlands"}],
        )
    ]
    kept = mapping.parse_answer_map(
        {
            "answers": [
                {
                    "index": 0,
                    "action": "fill",
                    "options": ["Netherlands"],
                    "confidence": 2,
                    "reason": "dossier",
                }
            ]
        },
        select,
    )
    assert kept[0]["action"] == "fill" and kept[0]["options"] == ["Netherlands"]


def test_clean_caps_at_the_last_space_not_midword():
    value = "alpha beta gamma delta" * 4
    assert (
        mapping._clean(value, multiline=False, max_length=20)
        == "alpha beta gamma delta"[:20].rsplit(" ", 1)[0]
    )
    assert mapping._clean("**bold** `code`", multiline=False) == "bold code"
    assert "\n" not in mapping._clean("line one\nline two")


# --- unresolved_required / needs_human --------------------------------------------------


def test_unresolved_required_flags_questions_and_empty_fills():
    fields = [
        _field(0, label="Why this company?", tag="textarea", type="textarea", required=True),
        _field(1, label="City", required=True),
        _field(2, label="Nice to have", required=False),
    ]
    answers = {
        0: mapping._answer("question", reason="needs your own words"),
        1: mapping._answer("fill", value="", reason="unknown"),
        2: mapping._answer("question", reason="whatever"),
    }
    gaps = mapping.unresolved_required(fields, answers)
    assert [g["index"] for g in gaps] == [0, 1]
    assert gaps[0]["label"] == "Why this company?"
    assert "needs your own words" in gaps[0]["reason"]
    assert gaps[0]["question"].startswith("Why this company?")


def test_unresolved_required_ignores_consent_and_prefilled_skips():
    fields = [
        _field(0, label="Marketing", type="checkbox", required=True),
        _field(1, label="Country", value="NL", required=True),
        _field(2, label="Gender", required=True),  # demographic skip → IS a gap
    ]
    answers = {
        0: mapping._answer("uncheck", reason="consent policy: marketing/newsletter refused"),
        1: mapping._answer("skip", reason="pre-filled"),
        2: mapping._answer("skip", reason="demographic: not answered in apply_identity.json"),
    }
    assert [g["index"] for g in mapping.unresolved_required(fields, answers)] == [2]


def test_unresolved_required_reports_a_missing_answer():
    fields = [_field(0, label="Email", required=True)]
    gaps = mapping.unresolved_required(fields, {})
    assert gaps[0]["index"] == 0 and gaps[0]["reason"] and gaps[0]["question"]


def test_needs_human_tracks_question_verdicts():
    assert mapping.needs_human({0: mapping._answer("question", reason="dob")})
    assert not mapping.needs_human({0: mapping._answer("skip", reason="demographic")})
    assert not mapping.needs_human({})


# --- the prompt ------------------------------------------------------------------------


def test_build_answer_prompt_holds_fields_dossier_and_stored_answers(monkeypatch):
    monkeypatch.setattr(
        mapping,
        "describe_fields",
        lambda fields: "\n".join(f"[{f['index']}] {f['label']} (text)" for f in fields),
    )
    # The lazy resume import seam: unused when the caller hands in the text.
    monkeypatch.setattr(mapping, "_resume_text", lambda: "RESUME BODY SHOULD NOT APPEAR")
    ident = _identity(
        answers={"how_heard": "LinkedIn"},
        custom_answers={"Why do you want to work here?": "Because the mission is measurable."},
        demographics={"gender": "Male"},
    )
    fields = [_field(0, label="Full name"), _field(1, label="Why do you want to work here?")]
    job = {
        "title": "Platform Engineer",
        "company": "Overstory",
        "location": "Remote",
        "url": "https://x/j/1",
        "snippet": "carbon monitoring",
    }
    docs = {
        "resume": "CURATED RESUME TEXT",
        "cover_letter": "LETTER TEXT",
        "resume_files": {"resume": "/tmp/R.pdf"},
    }
    prompt = mapping.build_answer_prompt(
        fields, job, ident, docs, extra="Do not mention my old employer."
    )
    # the numbered field list
    assert "== FIELDS ==" in prompt
    assert "[0] Full name (text)" in prompt
    assert "[1] Why do you want to work here? (text)" in prompt
    # the dossier, as key: value lines
    assert "full_name: Milo Sanders" in prompt
    assert "email: milo@example.org" in prompt
    assert "how_heard: LinkedIn" in prompt
    assert "gender=Male" in prompt
    # stored answers, verbatim (both the question and the answer)
    assert '"Why do you want to work here?": Because the mission is measurable.' in prompt
    # documents, job, rules, extra notes
    assert "/tmp/R.pdf" in prompt
    assert "CURATED RESUME TEXT" in prompt and "LETTER TEXT" in prompt
    assert "Platform Engineer" in prompt and "Overstory" in prompt
    assert "Never invent facts" in prompt and 'action:"question"' in prompt
    assert "Do not mention my old employer." in prompt
    assert "RESUME BODY SHOULD NOT APPEAR" not in prompt
    assert not any(line.startswith("```") for line in prompt.splitlines())


def test_build_answer_prompt_falls_back_to_the_resume_seam(monkeypatch):
    monkeypatch.setattr(mapping, "describe_fields", lambda fields: "[0] Name (text)")
    monkeypatch.setattr(mapping, "_resume_text", lambda: "FALLBACK RESUME TEXT")
    prompt = mapping.build_answer_prompt([_field(0, label="Name")], {}, _identity(), {})
    assert "FALLBACK RESUME TEXT" in prompt
    assert "being written in parallel" in prompt


def test_build_answer_prompt_carries_the_identity_documents_map(monkeypatch):
    monkeypatch.setattr(mapping, "describe_fields", lambda fields: "[0] Upload CV (file)")
    monkeypatch.setattr(mapping, "_resume_text", lambda: "")
    ident = _identity(documents={"resume": "/home/milo/Resume.pdf"})
    prompt = mapping.build_answer_prompt([_field(0, label="Upload CV")], {}, ident, {})
    assert "/home/milo/Resume.pdf" in prompt


# --- the LLM seam ----------------------------------------------------------------------


def test_map_json_returns_none_without_an_api_key(monkeypatch):
    """No key is the normal state of a test run — and of a machine without one."""
    import jobfinder.llm.client as llm

    monkeypatch.setattr(llm, "api_key", lambda: None)

    def _boom():
        raise AssertionError("must not build a client without an api key")

    monkeypatch.setattr(mapping, "_get_anthropic_client", _boom)
    assert mapping._map_json("prompt") is None


def test_salvage_answers_recovers_a_truncated_reply():
    text = (
        '{"answers": [{"index": 0, "action": "fill", "value": "Milo", "confidence": 2, '
        '"reason": "identity"}, {"index": 1, "action": "f'
    )
    salvaged = mapping._salvage_answers(text)
    assert salvaged and len(salvaged["answers"]) == 1
    assert salvaged["answers"][0]["index"] == 0
    assert mapping._salvage_answers("no json here") is None


# --- the fill log ----------------------------------------------------------------------


def test_summarize_answers_shows_index_and_truncates():
    fields = [
        _field(0, label="Full name"),
        _field(1, label="Upload resume", type="file"),
        _field(2, label="Why us?", tag="textarea", type="textarea"),
        _field(3, label="City"),
        _field(4, label="Salary expectation", type="number"),
    ]
    answers = {
        0: mapping._answer("fill", value="Milo Sanders", reason="identity: full_name"),
        1: mapping._answer("file", document="resume", value="/tmp/R.pdf", reason="upload"),
        2: mapping._answer("fill", value="S" * 140, reason="resume"),
        4: mapping._answer("question", reason="salary not known"),
    }
    lines = mapping.summarize_answers(fields, answers).splitlines()
    assert len(lines) == 5
    assert lines[0].startswith("[0] Full name -> Milo Sanders (fill)")
    assert lines[0].count("[0]") == 1  # the index appears exactly once
    assert lines[1] == "[1] Upload resume -> file:resume (file)"
    assert lines[2].startswith("[2] Why us? -> ")
    shown = lines[2].split("-> ", 1)[1].rsplit(" (", 1)[0]
    assert len(shown) <= 70 and shown.startswith("SSSS") and shown.endswith("…")
    assert lines[3] == "[3] City -> ? (unanswered)"
    assert lines[4].startswith("[4] Salary expectation -> (empty) (question)")
    assert "salary not known" in lines[4]


def test_surname_particles_stay_with_the_last_name():
    from jobfinder.apply.identity import split_name

    assert split_name("Milo de Vries") == {
        "first_name": "Milo",
        "last_name": "de Vries",
        "middle_name": "",
    }
    assert split_name("Anna Maria van der Berg")["last_name"] == "van der Berg"
    assert split_name("Anna Maria van der Berg")["middle_name"] == "Maria"
    # a capitalised middle name is not a particle
    assert split_name("John Ronald Tolkien")["last_name"] == "Tolkien"


# --- how did you hear about us: the job's source is a fact ----------------------------

_DSV_HEARD = [
    {"value": "1", "label": "Referral (i.e. recommended by someone from DSV)"},
    {"value": "2", "label": "An article/post published by DSV"},
    {"value": "3", "label": "LinkedIn Jobs"},
    {"value": "4", "label": "Google search"},
    {"value": "5", "label": "Other source"},
]


def test_how_heard_comes_from_the_job_source_when_the_dossier_is_silent():
    fields = [
        _field(
            0,
            type="radio",
            label="How did you hear about DSV and this opportunity?",
            required=True,
            options=_DSV_HEARD,
        ),
        _field(
            1,
            label="Please specify (e.g. who referred you or which article/post or which job "
            "post, or what did you search for in Google...)",
            required=True,
        ),
        _field(2, label="Please specify your dietary requirements"),
    ]
    forced = _overrides(fields, _identity(_found_via=mapping.found_via({"source": "adzuna"})))
    # no "Adzuna"/"job board" option: the catch-all, never LinkedIn or Google
    assert forced[0]["options"] == ["Other source"]
    assert forced[1]["value"] == "Adzuna job board"
    assert 2 not in forced, "an unrelated 'please specify' is not about the source"


def test_how_heard_prefers_the_named_board_and_the_dossier_wins():
    field = _field(
        0,
        type="select-one",
        label="Where did you find this job?",
        options=[{"value": "a", "label": "Climatebase"}, {"value": "b", "label": "Other"}],
    )
    via = _identity(_found_via="Climatebase")
    assert _overrides([field], via)[0]["options"] == ["Climatebase"]
    recorded = _identity(_found_via="Climatebase", answers={"how_heard": "Other"})
    assert _overrides([field], recorded)[0]["options"] == ["Other"]


def test_unknown_source_stays_a_question():
    assert mapping.found_via({"source": "shared"}) == ""
    field = _field(0, label="How did you hear about us?", required=True)
    assert 0 not in _overrides([field], _identity(_found_via=""))


# --- the cover-letter text box is the letter, never the model's prose ----------------


def test_the_letter_box_gets_the_generated_letter_verbatim():
    letter = "Dear team,\n\nI build things.\n\nRegards,\nMilo"
    fields = [
        _field(0, tag="textarea", type="textarea", label="Cover letter"),
        _field(
            1,
            tag="textarea",
            type="textarea",
            label="Briefly elaborate further on your expertise beyond your CV, particularly "
            "your motivation and insights for venture creation",
        ),
    ]
    forced = _overrides(fields, docs={**_DOCS, "cover_letter": letter})
    assert forced[0]["action"] == "fill" and forced[0]["value"] == letter
    assert 1 not in forced, "a question that mentions motivation is not the letter box"


def test_without_a_letter_the_box_is_left_alone_and_the_prompt_says_why():
    field = _field(0, tag="textarea", type="textarea", label="Cover letter")
    assert 0 not in _overrides([field], docs={**_DOCS, "cover_letter": ""})
    prompt = mapping.build_answer_prompt([field], {}, _identity(), {"cover_letter": ""})
    assert "being written in parallel" in prompt


def test_self_description_fields(monkeypatch):
    monkeypatch.setattr(mapping, "_professional_statement", lambda: "I build climate tech.")

    def field(label, max_length=None):
        return {"index": 0, "label": label, "type": "textarea", "tag": "textarea", "name": "",
                "required": False, "options": [], "value": "", "max_length": max_length}  # fmt: skip

    def plan(label, ident=None, max_length=None):
        return mapping.identity_overrides([field(label, max_length)], ident or {}, {}).get(0)

    # summary: the professional statement, or the candidate's own summary
    assert plan("Summary")["value"] == "I build climate tech."
    assert plan("About me", {"answers": {"summary": "Mine."}})["value"] == "Mine."
    assert plan("Summary", max_length=10) is None  # too long: the model condenses it
    # headline: the candidate's own, else drafted by the model under the positioning rule
    own = {"answers": {"headline": "Technical founder, climate tech"}}
    assert plan("Headline", own)["value"] == "Technical founder, climate tech"
    assert plan("Headline") is None
    assert "Never lead with their current job title" in mapping._RULES
    # an open question that merely mentions a summary is not a self-description
    assert plan("Summary of your experience with Kubernetes") is None
