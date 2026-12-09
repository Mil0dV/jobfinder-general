"""Tests for `jobfinder.apply.review`: the plan → review → send checkpoint.

The review is the human gate before an application goes out, and its corrections are
how auto-apply earns the right to skip it. These drive the real review loop with a
scripted keyboard — no browser, no LLM.
"""

import json

import pytest

import jobfinder.apply.engine as engine
import jobfinder.apply.identity as identity
import jobfinder.apply.mapping as mapping
import jobfinder.apply.review as review


def _f(index, label, ftype="text", required=False, options=None, tag="input"):
    return {
        "index": index,
        "label": label,
        "type": ftype,
        "tag": tag,
        "name": "",
        "required": required,
        "options": [{"value": o, "label": o} for o in (options or [])],
        "value": "",
        "max_length": None,
    }


def _plan():
    fields = [
        _f(0, "Email", "email", required=True),
        _f(1, "Notice period", required=True),
        _f(2, "How did you hear about us?", "radio", options=["LinkedIn", "Other"]),
        _f(3, "Why us?", "textarea", tag="textarea"),
    ]
    answers = {
        0: mapping._answer("fill", value="https://linkedin.com/in/x", reason="identity: linkedin"),
        1: mapping._answer("question", reason="not in the dossier"),
        2: mapping._option_answer(fields[2], "Other", "found via Adzuna"),
        3: mapping._answer("fill", value="Because.", confidence=1, reason="resume"),
    }
    return {
        "fields": fields,
        "answers": answers,
        "unresolved": mapping.unresolved_required(fields, answers),
        "forced": {0, 2},
    }


def _keys(*lines):
    it = iter(lines)
    return lambda prompt="": next(it)


def test_a_review_corrects_remembers_and_refuses_to_send_with_gaps():
    remembered = {}
    decision = review.review(
        _plan(),
        {"title": "CTO", "company": "Acme"},
        input_fn=_keys(
            "s",  # refused: [1] is required and unanswered
            "0", "me@example.org", "y",  # fix the email, remember it
            "1", "3 months", "n",  # answer the notice period, don't remember
            "2", "1",  # pick LinkedIn — a choice can be remembered too
            "n",
            "s",
        ),
        remember=lambda q, a: remembered.update({q: a}),
    )  # fmt: skip
    assert decision["send"] is True
    assert decision["answers"][0]["value"] == "me@example.org"
    assert decision["answers"][1]["value"] == "3 months"
    assert decision["answers"][2]["options"] == ["LinkedIn"]
    assert remembered == {"email": "me@example.org"}
    by_index = {c["index"]: c for c in decision["corrections"]}
    assert by_index[0]["source"] == "rule" and by_index[0]["remembered"] is True
    assert by_index[0]["before"] == "https://linkedin.com/in/x"
    assert set(by_index) == {0, 1, 2}


def test_declining_sends_nothing_and_x_blanks_a_field():
    decision = review.review(_plan(), {}, input_fn=_keys("x 3", "n"), remember=lambda q, a: None)
    assert decision["send"] is False
    assert decision["answers"][3]["action"] == "skip"
    assert decision["corrections"][0]["source"] == "model"


def test_trust_is_earned_per_board_by_clean_reviews_only(tmp_path, monkeypatch):
    log = str(tmp_path / "corrections.jsonl")
    monkeypatch.setattr(review, "AUTO_SEND_MIN_CLEAN", 2)
    job = {"company": "Acme", "title": "CTO", "url": "https://apply.workable.com/j/1"}
    review.record(job, "workable", "sent", [{"index": 0}], 5, path=log)
    review.record(job, "workable", "sent", [], 5, path=log)
    review.record(job, "workable", "declined", [{"index": 1}], 5, path=log)  # no effect
    review.record(job, "workable", "auto", [], 5, path=log)  # never adds trust
    review.record(job, "lever", "sent", [], 5, path=log)
    assert review.clean_streak("workable", path=log) == 1
    plan = {"answers": {}, "unresolved": [], "forced": set()}
    assert review.auto_send_blockers(plan, "workable", path=log)
    review.record(job, "workable", "sent", [], 5, path=log)
    assert review.auto_send_blockers(plan, "workable", path=log) == []
    # a zero-confidence model guess still holds it back
    guess = {**plan, "answers": {4: mapping._answer("fill", value="x", confidence=0)}}
    assert review.auto_send_blockers(guess, "workable", path=log)


def test_remembered_answers_are_written_beside_the_rest_of_the_dossier(tmp_path):
    path = str(tmp_path / "apply_identity.json")
    with open(path, "w") as f:
        json.dump({"identity": {"email": "a@b.c"}, "custom_answers": {"old": "1"}}, f)
    identity.remember_answer("Notice  Period", "3 months", path=path)
    data = json.load(open(path))
    assert data["identity"] == {"email": "a@b.c"}
    assert data["custom_answers"] == {"old": "1", "notice period": "3 months"}


def test_a_remembered_answer_outranks_the_rules_for_exactly_that_question():
    ident = {"email": "rule@example.org", "custom_answers": {"email": "me@example.org"}}
    field = _f(0, "Email", "email")
    forced = mapping.identity_overrides([field], ident, {})
    assert forced[0]["value"] == "me@example.org"
    assert forced[0]["reason"] == mapping.REMEMBERED
    # a choice takes it as an option
    radio = _f(1, "Notice", "radio", options=["1 month", "3 months"])
    forced = mapping.identity_overrides([radio], {"custom_answers": {"notice": "3 months"}}, {})
    assert forced[1]["options"] == ["3 months"]


def test_a_field_is_named_by_its_own_label_not_its_section():
    """LinkedIn's sign-up box: "Email" under a "Join LinkedIn" heading got the URL."""
    field = {**_f(0, "Email"), "name": "email-or-phone", "group": "Join LinkedIn"}
    ident = {"email": "me@example.org", "linkedin": "https://linkedin.com/in/me"}
    assert mapping.identity_overrides([field], ident, {})[0]["value"] == "me@example.org"


@pytest.mark.parametrize(
    "fields,wall",
    [
        ([_f(0, "Email"), _f(1, "Password", "password")], True),
        ([_f(i, f"Q{i}") for i in range(6)] + [_f(9, "Create password", "password")], False),
        ([_f(0, "Email"), _f(1, "Password", "password"), _f(2, "CV", "file")], False),
        ([_f(0, "Email"), _f(1, "Name")], False),
    ],
)
def test_an_account_wall_is_a_password_with_hardly_anything_else(fields, wall):
    assert engine._account_wall(fields) is wall
