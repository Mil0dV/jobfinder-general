"""Re-check saved jobs for liveness, remembering when each was last looked at."""

import json
import os
import time

from jobfinder.config.paths import PROJECT_ROOT
from jobfinder.pipeline.verify import verify_jobs_online

LIVENESS_FILE = os.path.join(str(PROJECT_ROOT), "job_liveness.json")
RECHECK_AFTER_DAYS = 3


def _load() -> dict:
    try:
        with open(LIVENESS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save(stamps: dict) -> None:
    tmp = f"{LIVENESS_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(stamps, f)
    os.replace(tmp, LIVENESS_FILE)


def recheck_offline(jobs: list, key_fn, max_age_days: float = RECHECK_AFTER_DAYS) -> list:
    """Liveness-check `jobs` not checked within `max_age_days`; return those now offline.

    `key_fn(job)` is the job's stable identity. Checked-and-alive jobs are stamped so
    the next startup skips them; offline ones are not (they get dropped by the caller).
    """
    stamps = _load()
    now = time.time()
    due = [j for j in jobs if now - stamps.get(key_fn(j), 0) > max_age_days * 86400]
    due = list({key_fn(j): j for j in due}.values())  # one check per identity
    if not due:
        return []
    kept, _ = verify_jobs_online(due, check_all=True)
    kept_ids = {id(j) for j in kept}
    # Re-read before writing: a second session may have stamped keys meanwhile.
    merged = _load()
    merged.update({key_fn(j): now for j in due if id(j) in kept_ids})
    _save(merged)
    return [j for j in due if id(j) not in kept_ids]
