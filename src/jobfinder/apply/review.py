"""Plan → review → send: the checkpoint auto-apply passes through until it has earned trust.

An application goes out under the candidate's name and cannot be taken back, so by
default nothing is sent until they have seen the plan — every field, the value that
would go in it, and where that value came from (a fixed rule, a remembered answer, or
the model and how sure it was). They can send it, drop it, or correct any field first.

Corrections are how the system improves toward sending on its own:

* **Remember** — a corrected answer can be stored for exactly that question
  (``apply_identity.json`` → ``custom_answers``); `mapping` then answers it itself, ahead
  of every inferred rule. Off by default: "Please specify → Adzuna job board" is right
  for one job and wrong for the next.
* **The corrections log** — ``apply_corrections.jsonl`` (gitignored) keeps every review:
  what was planned, where it came from, what it became. That is the evidence for fixing a
  rule (the "Email → LinkedIn URL" bug was one) and for judging the model's answers.
* **Trust per board** — a review sent without a single correction is a clean one. Once
  the last `AUTO_SEND_MIN_CLEAN` reviews on a board (Workable, Lever, …) were clean,
  ``--auto-send`` / ``/autosend`` sends there without asking, as long as no field rests
  on a model guess it scored 0. Auto-sent runs never add trust; only reviews do.
"""

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from jobfinder.apply import mapping
from jobfinder.config.paths import PROJECT_ROOT

CORRECTIONS_PATH = str(PROJECT_ROOT / "apply_corrections.jsonl")
AUTO_SEND_MIN_CLEAN = int(os.getenv("AUTO_SEND_MIN_CLEAN", "5"))

_DIM, _BOLD, _YELLOW, _CYAN, _RESET = "\033[2m", "\033[1m", "\033[33m", "\033[36m", "\033[0m"
_SHOW = 160  # characters of a value shown in the overview; `v N` shows it all

_HELP = """\
   s  send it            n  don't send (the documents stay in applications/)
   N  change field N     v N  show field N in full     x N  leave field N empty
   Enter  show the plan again"""


# --- where an answer came from ---------------------------------------------------------


def source_of(index: int, answer: dict, forced: set) -> str:
    """'remembered' | 'rule' | 'model' — what the reviewer is trusting for this field."""
    if (answer or {}).get("reason") == mapping.REMEMBERED:
        return "remembered"
    if (answer or {}).get("reason") == REVIEWED:
        return "you"
    return "rule" if index in forced else "model"


REVIEWED = "set in review"


def _shown(field: dict, answer: dict) -> str:
    """The value as a person reads it."""
    if not isinstance(answer, dict):
        return "(nothing planned)"
    action = answer.get("action") or "skip"
    if action == "file":
        path = answer.get("value") or ""
        return f"upload {answer.get('document')}: {os.path.basename(path) or '(no file!)'}"
    if action in ("check", "uncheck"):
        picked = " | ".join(answer.get("options") or [])
        return picked or ("☑ tick" if action == "check" else "☐ leave unticked")
    if action == "question":
        return "?? needs your answer"
    if action == "skip":
        pre = mapping._text(field.get("value")).strip()
        if answer.get("reason") == "pre-filled" and pre:
            return f"(already on the page: {pre})"
        return "(left empty)"
    if answer.get("options"):
        return " | ".join(answer["options"])
    return " ".join(mapping._text(answer.get("value")).split())


def render(plan: dict, provider: str = "", streak: int = 0) -> str:
    fields, answers = plan["fields"], plan["answers"]
    forced = plan.get("forced") or set()
    lines = []
    if provider:
        need = max(0, AUTO_SEND_MIN_CLEAN - streak)
        trust = (
            "auto-send is on for this board"
            if need == 0
            else f"{streak}/{AUTO_SEND_MIN_CLEAN} clean reviews toward auto-send"
        )
        lines.append(f"{_DIM}   {provider}: {trust}{_RESET}")
    for field in fields:
        i = int(field["index"])
        answer = answers.get(i) or {}
        label = mapping._text(field.get("label")).strip() or f"field {i}"
        star = "*" if field.get("required") else ""
        if len(label) > 90:
            label = label[:89] + "…"
        value = _shown(field, answer)
        if len(value) > _SHOW:
            value = value[: _SHOW - 1] + f"… {_DIM}(v {i}){_RESET}"
        source = source_of(i, answer, forced)
        tag = source
        if answer.get("action") == "question":
            tag = (answer.get("reason") or "nothing on file")[:70]
        elif source == "model":
            tag = f"model, confidence {answer.get('confidence', 0)}"
        elif source == "rule" and answer.get("reason"):
            tag = f"rule: {answer['reason']}"[:60]
        colour = (
            _YELLOW
            if answer.get("action") == "question"
            or (source == "model" and not answer.get("confidence"))
            else ""
        )
        lines.append(f"  {_BOLD}[{i}]{_RESET} {label}{star}")
        lines.append(f"       {colour}→ {value}{_RESET}  {_DIM}{tag}{_RESET}")
    return "\n".join(lines)


# --- the interactive review ------------------------------------------------------------


def review(plan: dict, job: dict, provider: str = "", streak: int = 0,
           input_fn=input, editor=None, remember=None) -> dict:  # fmt: skip
    """Show the plan and let the candidate send, drop, or correct it.

    Returns ``{"send": bool, "answers": {...}, "corrections": [...]}``. Sending is refused
    while a required field has no answer. `input_fn`, `editor` and `remember` exist for
    tests; by default they are the terminal, $EDITOR and `identity.remember_answer`.
    """
    from jobfinder.apply.identity import remember_answer

    remember = remember or remember_answer
    editor = editor or _external_edit
    fields = {int(f["index"]): f for f in plan["fields"]}
    answers = {i: dict(a) for i, a in plan["answers"].items()}
    corrections = []
    title = f"{job.get('title', '?')} @ {job.get('company', '?')}"
    print(f"\n{_BOLD}   Review before sending — {title}{_RESET}")
    print(render({**plan, "answers": answers}, provider, streak))
    print(_HELP)
    while True:
        try:
            cmd = input_fn(f"\n{_CYAN}   review>{_RESET} ").strip()
        except EOFError:
            cmd = "n"
        low = cmd.lower()
        if low in ("s", "send", "y", "yes"):
            gaps = mapping.unresolved_required(list(fields.values()), answers)
            if gaps:
                print("   Can't send yet — required, no answer: "
                      + ", ".join(f"[{g['index']}] {g['label'][:40]}" for g in gaps))  # fmt: skip
                continue
            return {"send": True, "answers": answers, "corrections": corrections}
        if low in ("n", "no", "q", "quit"):
            return {"send": False, "answers": answers, "corrections": corrections}
        if low in ("", "?", "h", "help", "p", "plan"):
            print(render({**plan, "answers": answers}, provider, streak))
            print(_HELP)
            continue
        verb, _, rest = low.partition(" ")
        target = rest if verb in ("v", "x", "e") else low
        if not target.strip().isdigit() or int(target) not in fields:
            print("   ? " + _HELP.splitlines()[0].strip() + " … (Enter for the plan)")
            continue
        i = int(target)
        field, before = fields[i], answers.get(i) or mapping._answer("skip")
        if verb == "v":
            print(f"\n   [{i}] {field.get('label')}\n\n{_shown(field, before)}\n")
            continue
        if verb == "x":
            after = mapping._answer("skip", reason=REVIEWED)
        else:
            after = _edit(field, before, input_fn, editor)
            if after is None:
                continue
        if _same(before, after):
            continue
        answers[i] = after
        remembered = False
        if _rememberable(field, after):
            ask = input_fn(
                f"   Remember this answer for “{mapping.question_key(field)[:60]}” "
                "on future forms? [y/N] "
            )
            if ask.strip().lower() in ("y", "yes"):
                remember(mapping.question_key(field), _stored_value(after))
                remembered = True
        corrections.append(_correction(field, before, after, plan, remembered))
        print(f"   [{i}] → {_shown(field, after)[:_SHOW]}")


def _edit(field: dict, answer: dict, input_fn, editor) -> dict | None:
    """Ask for the new answer in the shape the field takes; None leaves it as it was."""
    ftype = mapping._text(field.get("type"))
    label = mapping._text(field.get("label")).strip()
    print(f"\n   [{field['index']}] {label}")
    print(f"   now: {_shown(field, answer)[:400]}")
    if ftype == "file":
        files = answer.get("files") or {}
        choice = input_fn("   upload 1) resume  2) cover letter  3) nothing  > ").strip()
        doc = {"1": "resume", "2": "cover_letter"}.get(choice)
        if choice == "3":
            return mapping._answer("skip", reason=REVIEWED)
        if not doc:
            return None
        path = files.get(doc) or ""
        return mapping._answer("file", value=path, document=doc, reason=REVIEWED, files=files)
    if mapping._is_option_field(field):
        options = [o for o in mapping._option_labels(field) if o.strip()]
        for n, opt in enumerate(options, 1):
            print(f"     {n}) {opt}")
        choice = input_fn("   option number > ").strip()
        if not choice.isdigit() or not 1 <= int(choice) <= len(options):
            return None
        picked = mapping._option_answer(field, options[int(choice) - 1], REVIEWED)
        return {**picked, "confidence": 2}
    if mapping._is_boolean_field(field):
        choice = input_fn("   t) tick  u) leave unticked  > ").strip().lower()
        if choice not in ("t", "u"):
            return None
        return mapping._answer("check" if choice == "t" else "uncheck", reason=REVIEWED)
    current = mapping._text(answer.get("value"))
    if mapping._is_multiline(field):
        text = editor(current)
        if text is None:  # no editor available: one line it is
            text = _prefilled_input("   new text > ", current, input_fn)
    else:
        text = _prefilled_input("   new value > ", current, input_fn)
    text = (text or "").strip()
    if not text:
        return None
    return mapping._answer(
        "fill",
        value=mapping._clean(text, mapping._is_multiline(field), field.get("max_length")),
        reason=REVIEWED,
    )


def _prefilled_input(prompt: str, text: str, input_fn) -> str:
    """input() with the current value already typed, so a correction is an edit."""
    if input_fn is not input:
        return input_fn(prompt)
    try:
        import readline

        readline.set_startup_hook(lambda: readline.insert_text(text))
        try:
            return input(prompt)
        finally:
            readline.set_startup_hook()
    except ImportError:
        return input(prompt)


def _external_edit(text: str) -> str | None:
    """Edit multi-line text in $VISUAL/$EDITOR (nano/vi as a fallback)."""
    editor = (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or shutil.which("nano")
        or shutil.which("vi")
    )
    if not editor:
        return None
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="jobfinder-answer-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        subprocess.call([*shlex.split(editor), path])
        with open(path, encoding="utf-8") as f:
            return f.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _same(a: dict, b: dict) -> bool:
    keys = ("action", "value", "options", "document")
    return all((a or {}).get(k) == (b or {}).get(k) for k in keys)


def _rememberable(field: dict, answer: dict) -> bool:
    """Text and choices can be remembered; a tick box or an upload is not a fact."""
    chosen = answer.get("action") == "fill" or bool(answer.get("options"))
    return chosen and bool(mapping.question_key(field))


def _stored_value(answer: dict) -> str:
    return (answer.get("options") or [answer.get("value") or ""])[0]


def _correction(field, before, after, plan, remembered) -> dict:
    i = int(field["index"])
    return {
        "index": i,
        "label": mapping._text(field.get("label")),
        "type": mapping._text(field.get("type")),
        "required": bool(field.get("required")),
        "source": source_of(i, before, plan.get("forced") or set()),
        "reason": (before or {}).get("reason", ""),
        "confidence": (before or {}).get("confidence"),
        "before": _shown(field, before),
        "after": _shown(field, after),
        "remembered": remembered,
    }


# --- the log and the trust it earns ---------------------------------------------------


def record(job: dict, provider: str, outcome: str, corrections: list, n_fields: int,
           path: str = "") -> None:  # fmt: skip
    """Append one review (or auto-send) to the corrections log."""
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "company": job.get("company", ""),
        "title": job.get("title", ""),
        "host": urlsplit(job.get("url") or "").netloc,
        "provider": provider or "unknown",
        "outcome": outcome,  # sent | declined | auto
        "fields": n_fields,
        "corrections": corrections,
    }
    with open(path or CORRECTIONS_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _entries(path: str = "") -> list:
    try:
        with open(path or CORRECTIONS_PATH, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def clean_streak(provider: str, path: str = "") -> int:
    """Consecutive reviews on this board that were sent without a correction (latest last).

    Declined reviews do not count either way: dropping a job is usually about the job.
    """
    streak = 0
    for entry in _entries(path):
        if entry.get("provider") != (provider or "unknown") or entry.get("outcome") != "sent":
            continue
        streak = 0 if entry.get("corrections") else streak + 1
    return streak


def auto_send_blockers(plan: dict, provider: str, path: str = "") -> list:
    """Why this plan may not go out unreviewed ([] = it may)."""
    blockers = []
    streak = clean_streak(provider, path)
    if streak < AUTO_SEND_MIN_CLEAN:
        blockers.append(
            f"{provider or 'this board'} has {streak}/{AUTO_SEND_MIN_CLEAN} clean reviews"
        )
    if plan.get("unresolved"):
        blockers.append(f"{len(plan['unresolved'])} required field(s) without an answer")
    forced = plan.get("forced") or set()
    guesses = [
        i
        for i, a in plan["answers"].items()
        if source_of(i, a, forced) == "model"
        and a.get("action") not in ("skip", "question")
        and not a.get("confidence")
    ]
    if guesses:
        blockers.append(f"the model guessed field(s) {', '.join(map(str, guesses))}")
    return blockers
