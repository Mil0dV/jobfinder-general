"""One-off cleanup: re-judge inbox replies that were labelled by the heuristic fallback
(or as invited / action_needed) with the LLM, reading each mail's real body over IMAP.

A degraded Android scan (API credits spent) filed newsletters, job alerts and billing
notices as interview invites / to-dos. This re-runs the app's own classifier prompt
(`ReplyClassifier.kt` CLASSIFY_SYSTEM, through the fast-tier model) and patches only
`status`, `classified_by`, `needs_review`, `confidence` (+ the matched job) on the
Firestore reply docs — `notified` and `dismissed` are left alone. The phone adopts the
corrected record on its next sync (`RepliesStore.mergeRemote`).

Needs GMAIL_ADDRESS / GMAIL_APP_PASSWORD (read from android/.../data/Keys.kt) and the
Firebase + OpenRouter settings from .env.

    uv run python -m jobfinder.migrations.reclassify_replies            # dry run: report only
    uv run python -m jobfinder.migrations.reclassify_replies --apply    # patch Firestore
"""

import csv
import email
import imaplib
import json
import re
import sys

from jobfinder.config.paths import PROJECT_ROOT
from jobfinder.llm.client import get_client
from jobfinder.sync import firestore as fs

KT = PROJECT_ROOT / "android/app/src/main/java/dev/milo/jobfinder/data"
BODY_LIMIT = 6000
SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["invited", "action_needed", "rejected", "acknowledged", "other"],
        },
        "job_index": {"type": "integer"},
        "confidence": {"type": "integer"},
    },
    "required": ["status", "job_index", "confidence"],
    "additionalProperties": False,
}


def _classify_system() -> str:
    src = (KT / "ReplyClassifier.kt").read_text()
    block = re.search(r"CLASSIFY_SYSTEM =(.*?)\n\n", src, re.S).group(1)
    return "".join(json.loads(f'"{m}"') for m in re.findall(r'"((?:[^"\\]|\\.)*)"', block))


def _action_needed_phrases() -> list:
    src = (KT / "ReplyClassifier.kt").read_text()
    body = re.search(r"val ACTION_NEEDED = listOf\((.*?)\n    \)", src, re.S).group(1)
    return re.findall(r'"([^"]+)"', body)


def _strong_invite_phrases() -> list:
    src = (KT / "ReplyClassifier.kt").read_text()
    body = re.search(r"val STRONG_INVITE = listOf\((.*?)\n    \)", src, re.S).group(1)
    body = re.sub(r"//.*", "", body)
    return re.findall(r'"([^"]+)"', body)


def _applied_jobs() -> list:
    with open(PROJECT_ROOT / "job_decisions.json", encoding="utf-8") as f:
        decisions = json.load(f)
    applied = {k for k, v in decisions.items() if v.get("decision") == "applied"}
    jobs = []
    with open(PROJECT_ROOT / "jobs.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if fs.job_key(row) in applied:
                jobs.append(
                    {"company": row["company"], "title": row["title"], "key": fs.job_key(row)}
                )
    return jobs


def _imap():
    keys = (KT / "Keys.kt").read_text()
    addr = re.search(r'GMAIL_ADDRESS = "([^"]*)"', keys).group(1)
    pw = re.search(r'GMAIL_APP_PASSWORD = "([^"]*)"', keys).group(1).replace(" ", "")
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(addr, pw)
    m.select('"[Google Mail]/All Mail"', readonly=True)
    return m


def _text(msg) -> str:
    plain, html = [], []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html") or part.get_filename():
            continue
        raw = part.get_payload(decode=True) or b""
        text = raw.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain if ctype == "text/plain" else html).append(text)
    if plain:
        return "\n".join(plain)
    h = "\n".join(html)
    h = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", h)
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"<[^>]+>", " ", h))


def _body(imap, message_id: str) -> str | None:
    mid = message_id.strip().strip("<>")
    typ, data = imap.uid("SEARCH", None, "X-GM-RAW", f'"rfc822msgid:{mid}"')
    uids = data[0].split() if typ == "OK" and data and data[0] else []
    if not uids:
        return None
    typ, parts = imap.uid("FETCH", uids[0], "(BODY.PEEK[])")
    msg = email.message_from_bytes(parts[0][1])
    text = re.sub(r"\n{3,}", "\n\n", _text(msg)).strip()
    return text[:BODY_LIMIT]


def _judge(system: str, applied: list, rec: dict, body: str) -> dict:
    jobs = "\n".join(f"{i}. {j['company']} — {j['title']}" for i, j in enumerate(applied))
    user = (
        f"Jobs the user applied to:\n{jobs or '(none recorded)'}\n\n"
        f"Email:\nfrom: {rec.get('from', '')}\nsubject: {rec.get('subject', '')}\n\n{body}"
    )
    resp = get_client().messages.create(
        model="claude-haiku-4-5",
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
    )
    return json.loads("".join(b.text for b in resp.content if b.type == "text"))


def main() -> None:
    apply = "--apply" in sys.argv
    sync = fs.get_sync()
    if sync is None:
        sys.exit("Firebase sync is not configured")
    remote = sync.pull_replies()
    system = _classify_system()
    applied = _applied_jobs()
    task, talk = _action_needed_phrases(), _strong_invite_phrases()
    imap = _imap()

    targets = {
        i: r
        for i, r in remote.items()
        if r.get("classified_by") == "heuristic" or r.get("status") in ("invited", "action_needed")
    }
    print(f"{len(targets)} of {len(remote)} replies to re-judge")
    writes, changed = [], 0
    for doc_id, rec in sorted(targets.items(), key=lambda kv: kv[1].get("ts", "")):
        body = _body(imap, rec.get("message_id", ""))
        if body is None:
            print(f"  ? {rec.get('ts')} not found in Gmail: {rec.get('subject', '')[:60]}")
            continue
        verdict = _judge(system, applied, rec, body)
        status = verdict["status"]
        text = f"{rec.get('subject', '')}\n{body}".lower()
        if (
            status == "invited"
            and any(p in text for p in task)
            and not any(p in text for p in talk)
        ):
            status = "action_needed"  # same demotion as Heuristics.demoteTask
        if status in ("invited", "action_needed") and re.search(
            r"security code|verification code|verify your email", rec.get("subject", ""), re.I
        ):
            status = "other"  # a code to paste is machine noise, not a task
        job = applied[verdict["job_index"]] if 0 <= verdict["job_index"] < len(applied) else None
        fields = {
            "status": status,
            "classified_by": "llm",
            "needs_review": False,
            "confidence": max(0, min(100, int(verdict["confidence"]))),
        }
        if job and not rec.get("key"):
            fields.update(key=job["key"], company=job["company"], title=job["title"])
        flag = "  " if status == rec.get("status") else "->"
        if status != rec.get("status"):
            changed += 1
        print(
            f"  {flag} {rec.get('status', '?'):13} {status:13} {rec.get('ts')} "
            f"{rec.get('from', '')[:28]:28} {rec.get('subject', '')[:50]}"
        )
        writes.append(
            {
                "update": {
                    "name": sync._doc_name("replies", doc_id),
                    "fields": fs._enc_fields(fields),
                },
                "updateMask": {"fieldPaths": list(fields)},
            }
        )
    print(f"{changed} status change(s), {len(writes)} record(s) to patch")
    if apply and writes:
        sync._commit(writes)
        print("patched Firestore")
    elif not apply:
        print("dry run — pass --apply to write")


if __name__ == "__main__":
    main()
