"""resume.json is derived from Resume_base.*, but hand edits to it must survive."""

import json

import jobfinder.documents.resume_data as rd

_RESUME = {
    "name": "Jane Doe",
    "contact": "Utrecht",
    "professional_statement": "Builder.",
    "core_competencies": ["Product"],
    "technical_skills": ["Python"],
    "experiences": [
        {"title": "CTO — Acme (2020 – 2024)", "subtitle": "", "scope": ["Built it."]},
    ],
    "earlier_roles": [],
    "education": [],
    "languages": "Dutch",
    "interests": "",
}


def _setup(tmp_path, monkeypatch, stored):
    src = tmp_path / "Resume_base.txt"
    src.write_text("Jane Doe — CTO at Acme, changed")
    out = tmp_path / "resume.json"
    out.write_text(json.dumps(stored))
    monkeypatch.setattr(rd, "RESUME_JSON_PATH", str(out))
    monkeypatch.setattr(rd, "RESUME_SOURCE_CANDIDATES", [str(src)])
    monkeypatch.setattr(rd, "_base_resume", None)
    parsed = []
    monkeypatch.setattr(
        rd, "_parse_resume_text_to_json", lambda text: parsed.append(text) or dict(_RESUME)
    )
    return out, parsed


def test_an_untouched_derived_resume_follows_its_source(tmp_path, monkeypatch):
    derived = {**_RESUME, "_source_hash": "old"}
    derived["_content_hash"] = rd._content_hash(derived)
    out, parsed = _setup(tmp_path, monkeypatch, derived)
    rd.get_resume_data()
    assert parsed, "the changed source is parsed again"
    assert json.loads(out.read_text())["_content_hash"] == rd._content_hash(_RESUME)


def test_a_hand_edited_resume_is_kept_when_the_source_changes(tmp_path, monkeypatch):
    edited = {**_RESUME, "_source_hash": "old"}
    edited["_content_hash"] = rd._content_hash(edited)
    edited["interests"] = "Skiing"  # edited after it was derived
    out, parsed = _setup(tmp_path, monkeypatch, edited)
    assert rd.get_resume_data()["interests"] == "Skiing"
    assert parsed == []
    assert json.loads(out.read_text())["interests"] == "Skiing"


def test_a_resume_without_a_content_hash_counts_as_hand_edited(tmp_path, monkeypatch):
    out, parsed = _setup(tmp_path, monkeypatch, {**_RESUME, "_source_hash": "old"})
    rd.get_resume_data()
    assert parsed == []
