"""Queue runner behind `--auto-apply` and `/autoapply`.

Picks the jobs worth an unattended submission and works through them one at a time,
printing a one-line outcome per job. Selection is deliberately narrow:

* saved jobs only (`jobs.csv`), scored by the pipeline already in place;
* **general (non-climate) roles** by default — the deck the feature was built for:
  fit ≥ ``NONCLIMATE_MIN_FIT`` and climate < 2;
* reachable for auto-apply (`resolve.is_supported_source`) and not already decided;
* sorted pearls-first, then by fit and recency, so the queue spends its attempts on
  the roles most worth an application.

A run stops early on ``max_jobs`` (default 5 — an unattended batch should be small
enough to read afterwards) and never submits the same job twice: the decision store
is the dedup, shared with the swipe decks and the UWV report.
"""

import time

from jobfinder.apply import engine, resolve

# Statuses that count as "this job is handled" for queue purposes.
_DONE_STATUSES = ("applied",)

DEFAULT_MAX_JOBS = 5


def candidates(
    general_only: bool = True,
    max_jobs: int = DEFAULT_MAX_JOBS,
    include_sources: list | None = None,
) -> list:
    """Saved jobs eligible for auto-apply, best first."""
    from jobfinder.config.profile import NONCLIMATE_MIN_FIT
    from jobfinder.documents.cover_letter import load_jobs_from_csv
    from jobfinder.ui.tui import job_key, load_decisions

    try:
        rows = load_jobs_from_csv()
    except Exception:
        return []
    decisions = load_decisions()

    def score(row):
        for key in ("fit_score", "startup_score", "climate_score"):
            try:
                return int(float(row.get(key) or 0))
            except (TypeError, ValueError):
                return 0

    def is_general(row):
        return score(row) >= NONCLIMATE_MIN_FIT and _climate(row) < 2

    def _climate(row):
        try:
            return int(float(row.get("climate_score") or 0))
        except (TypeError, ValueError):
            return 0

    picked = []
    for row in rows:
        if decisions.get(job_key(row)):
            continue  # already liked / passed / applied, on any device
        if general_only and not is_general(row):
            continue
        if include_sources and row.get("source") not in include_sources:
            continue
        if not resolve.is_supported_source(row):
            continue
        picked.append(row)
    picked.sort(key=_rank, reverse=True)
    return picked[:max_jobs] if max_jobs else picked


def _rank(row) -> tuple:
    """Pearls first, then fit, climate, startup, newest."""
    from jobfinder.config.profile import is_pearl

    def num(key):
        try:
            return int(float(row.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    return (
        bool(is_pearl(row)),
        num("fit_score"),
        num("climate_score"),
        num("startup_score"),
        str(row.get("posted_date") or ""),
    )


def run_queue(
    jobs: list | None = None,
    mode: str = "review",
    headless: bool | None = None,
    general_only: bool = True,
    max_jobs: int = DEFAULT_MAX_JOBS,
    extra_context: str = "",
    delay_s: float = 20.0,
    identity: dict | None = None,
    submit: bool | None = None,
) -> list:
    """Work through the queue; returns the result records. Prints as it goes.

    ``mode`` as in `engine.apply_job`: "review" asks before each send, "plan" sends
    nothing, "auto" sends where the board has earned it and parks the rest as
    ``needs_review``. ``submit`` is the old switch (True = "auto", False = "plan").
    """
    if submit is not None:
        mode = "auto" if submit else "plan"
    queue = jobs if jobs is not None else candidates(general_only=general_only, max_jobs=max_jobs)
    if not queue:
        print(
            "   Nothing to auto-apply: no saved job is reachable for auto-apply "
            "(or all of them already have a decision)."
        )
        return []

    print(
        f"\n🤖 Auto-apply queue: {len(queue)} job(s) — "
        + {
            "review": "each one is shown to you before it is sent",
            "plan": "dry run (nothing will be sent)",
            "auto": "sending where the board has earned it, the rest waits for review",
        }[mode]
    )
    for i, job in enumerate(queue, 1):
        print(
            f"   {i}. {job.get('title', '?')} — {job.get('company', '?')} "
            f"[{job.get('source', '?')}]"
        )
    print()

    results = []
    for i, job in enumerate(queue, 1):
        print(f"\n── {i}/{len(queue)} {job.get('title', '?')} @ {job.get('company', '?')}")
        result = engine.apply_job(
            job,
            mode=mode,
            headless=headless,
            extra_context=extra_context,
            identity=identity,
        )
        engine.report(result)
        results.append(result)
        if i < len(queue) and delay_s:
            # Don't hammer the same ATS from one IP minutes apart.
            time.sleep(delay_s)

    tally = {}
    for r in results:
        tally[r["status"]] = tally.get(r["status"], 0) + 1
    print("\n" + "=" * 60)
    print("   Auto-apply: " + ", ".join(f"{v} {k}" for k, v in sorted(tally.items())))
    applied = [r["job"] for r in results if r["status"] in _DONE_STATUSES]
    if applied:
        print(
            f"   ✅ {len(applied)} application(s) submitted — the replies scan will "
            "tell you who wrote back."
        )
    needs = [r for r in results if r["status"] == "needs_input"]
    if needs:
        print(
            f"   ✋ {len(needs)} job(s) need an answer: add it to "
            "apply_identity.json → custom_answers, then run again."
        )
    waiting = [r for r in results if r["status"] == "needs_review"]
    if waiting:
        print(
            f"   👀 {len(waiting)} planned and waiting for your review: /autoapply <job> "
            "(or f on its card) shows the plan and sends what you approve."
        )
    print("   🧾 logs + screenshots: applications/autoapply/")
    print("=" * 60)
    return results


def describe_source_support(jobs: list | None = None) -> str:
    """Why a queue is empty: per-source reachability of the saved general roles."""
    from jobfinder.config.profile import NONCLIMATE_MIN_FIT
    from jobfinder.documents.cover_letter import load_jobs_from_csv

    try:
        rows = load_jobs_from_csv()
    except Exception:
        return "jobs.csv unreadable"
    counts = {}
    for row in rows:
        try:
            fit = int(float(row.get("fit_score") or 0))
            climate = int(float(row.get("climate_score") or 0))
        except (TypeError, ValueError):
            continue
        if fit < NONCLIMATE_MIN_FIT or climate >= 2:
            continue
        src = row.get("source", "?")
        ok = resolve.is_supported_source(row)
        counts.setdefault(src, [0, 0])[0 if ok else 1] += 1
    lines = ["General (non-climate) saved jobs, by source — automatable/not:"]
    for src, (ok, bad) in sorted(counts.items(), key=lambda kv: -sum(kv[1])):
        lines.append(f"  {src:12s} {ok:4d} automatable  {bad:4d} not")
    if counts.get("arbeitnow", [0, 0])[1]:
        lines.append(
            "  arbeitnow re-hosts the posting and links only the company homepage, so "
            "those\n  are apply-by-hand (`/autoapply <job>` still tries one explicitly)."
        )
    return "\n".join(lines)
