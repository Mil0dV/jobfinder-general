package dev.milo.jobfinder.data

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter

/**
 * File-backed persistence, mirroring the Python app's job_decisions.json and
 * jobs.csv: swipe decisions keyed by normalized URL, plus the saved-jobs list.
 */
class Store private constructor(private val dir: File) {

    companion object {
        @Volatile
        private var instance: Store? = null

        /**
         * The one instance for this process. Every store below keeps its JSON in
         * memory and writes the *whole* file back, so two instances silently
         * clobber each other: the background inbox scan (which builds its own
         * Store) would save a record, notify about it, and then the long-lived
         * Store behind the UI — still holding the pre-scan snapshot — would show
         * a stale list and overwrite the file on its next save. Sharing one
         * instance is what makes a notification and the replies list agree.
         */
        fun of(dir: File): Store = instance ?: synchronized(this) {
            instance ?: Store(dir).also { instance = it }
        }
    }

    private val decisionsFile = File(dir, "job_decisions.json")
    private val jobsFile = File(dir, "jobs.json")

    /** Classified replies to applications (written by the inbox scan). */
    val replies = RepliesStore(dir)

    // --- decisions -------------------------------------------------------------

    private val decisions: JSONObject by lazy {
        val obj = try {
            JSONObject(decisionsFile.readText())
        } catch (e: Exception) {
            JSONObject()
        }
        if (migrateDecisionKeys(obj)) {
            try {
                decisionsFile.writeText(obj.toString(2))
            } catch (e: Exception) { /* best-effort */ }
        }
        obj
    }

    /**
     * The canonical decision key for a record: company|title (lowercased), or the
     * given fallback (the record's own key) when there's no real company+title.
     * Matches Job.decisionKey / sync.norm_key, so a decision made under any old or
     * raw-cased key resolves to the same identity everywhere.
     */
    private fun canonicalKey(fallback: String, rec: JSONObject): String {
        val c = rec.optString("company").trim().lowercase()
        val t = rec.optString("title").trim().lowercase()
        return if (c.isNotEmpty() && c != "unknown" && t.isNotEmpty()) "$c|$t" else fallback
    }

    /**
     * Idempotent re-key of stored decisions from any old identity (URL-first, or
     * raw-cased company|title from the pre-lowercasing build) to the canonical one
     * (mirrors the Python migrate_decision_keys.py). Keeps the later-ts record on a
     * collision. Returns true if anything moved. Runs at load; the sync merge below
     * canonicalizes incoming remote keys too, so raw keys can't creep back in.
     */
    private fun migrateDecisionKeys(obj: JSONObject): Boolean {
        var changed = false
        for (oldKey in obj.keys().asSequence().toList()) {
            val rec = obj.optJSONObject(oldKey) ?: continue
            val newKey = canonicalKey(oldKey, rec)
            if (newKey == oldKey) continue
            val existing = obj.optJSONObject(newKey)
            if (existing == null || rec.optString("ts") >= existing.optString("ts")) {
                obj.put(newKey, rec)
            }
            obj.remove(oldKey)
            changed = true
        }
        return changed
    }

    // A "deleted" tombstone (undone swipe) is sync plumbing, not a decision: the job
    // must come back to the deck.
    fun isDecided(job: Job): Boolean =
        decisions.optJSONObject(job.decisionKey)?.optString("decision")
            ?.let { it.isNotEmpty() && it != "deleted" } ?: false

    /** Record a swipe; returns the decision record (for the sync push). */
    @Synchronized
    fun decide(job: Job, liked: Boolean): JSONObject {
        val record = JSONObject()
            .put("decision", if (liked) "yes" else "no")
            .put("title", job.title)
            .put("company", job.company)
            .put("ts", java.time.Instant.now().toString()) // UTC: cross-device comparable
        decisions.put(job.decisionKey, record)
        persistDecisions()
        return record
    }

    @Synchronized
    fun undecide(job: Job) {
        // Write a tombstone instead of dropping the entry: a raw delete is
        // invisible to the other devices' pulls, so the swipe resurrects on the
        // next sync. A tombstone propagates; a later real decision overwrites it.
        decisions.put(
            job.decisionKey,
            JSONObject()
                .put("decision", "deleted")
                .put("ts", java.time.Instant.now().toString()),
        )
        persistDecisions()
    }

    @Synchronized
    private fun persistDecisions() {
        try {
            decisionsFile.writeText(decisions.toString(2))
        } catch (e: Exception) { /* best-effort */ }
    }

    // --- saved jobs --------------------------------------------------------------

    fun loadJobs(): List<Job> {
        return try {
            val arr = JSONArray(jobsFile.readText())
            (0 until arr.length()).map { Job.fromJson(arr.getJSONObject(it)) }
        } catch (e: Exception) {
            emptyList()
        }
    }

    /**
     * Append new jobs, deduplicating against existing rows by the job's
     * cross-device identity (decisionKey: company|title, URL fallback) — the same
     * key the sync layer and the swipe decisions use, so the same role from two
     * sources is one job on every device. Mirrors save_jobs in agent.py.
     */
    fun saveJobs(jobs: List<Job>): List<Job> {
        val existing = loadJobs().toMutableList()
        val known = existing.map { it.decisionKey }.filter { it.isNotEmpty() }.toMutableSet()
        val added = mutableListOf<Job>()
        for (job in jobs) {
            val k = job.decisionKey
            if (k.isNotEmpty() && k in known) continue
            if (k.isNotEmpty()) known.add(k)
            existing.add(job)
            added.add(job)
        }
        if (added.isNotEmpty()) {
            val arr = JSONArray()
            existing.forEach { arr.put(it.toJson()) }
            try {
                jobsFile.writeText(arr.toString())
            } catch (e: Exception) { /* best-effort */ }
        }
        return added
    }

    fun undecidedSavedJobs(): List<Job> = loadJobs().filter { !isDecided(it) }

    /**
     * Saved jobs worth a liveness re-check: undecided ones (general roles included)
     * and liked-not-applied ones. Passed/applied jobs are left alone.
     */
    @Synchronized
    fun liveCandidates(): List<Job> = loadJobs().filter {
        when (decisions.optJSONObject(it.decisionKey)?.optString("decision")) {
            null, "", "deleted", "yes" -> true
            else -> false
        }
    }

    /**
     * Pass on a job whose posting went offline: a synced "no" (reason: offline), so it
     * leaves every deck on every device. Returns null if it was applied meanwhile.
     */
    @Synchronized
    fun markOffline(job: Job): JSONObject? {
        if (decisions.optJSONObject(job.decisionKey)?.optString("decision") == "applied") return null
        val record = JSONObject()
            .put("decision", "no")
            .put("reason", "offline")
            .put("title", job.title)
            .put("company", job.company)
            .put("ts", java.time.Instant.now().toString())
        decisions.put(job.decisionKey, record)
        persistDecisions()
        return record
    }

    // When each job's posting was last liveness-checked (epoch ms, by decisionKey).
    private val livenessFile = File(dir, "job_liveness.json")
    private val liveness: JSONObject by lazy {
        try { JSONObject(livenessFile.readText()) } catch (e: Exception) { JSONObject() }
    }

    @Synchronized
    fun lastChecked(job: Job): Long = liveness.optLong(job.decisionKey, 0L)

    @Synchronized
    fun markChecked(jobs: List<Job>, at: Long) {
        jobs.forEach { liveness.put(it.decisionKey, at) }
        try { livenessFile.writeText(liveness.toString()) } catch (e: Exception) { /* best-effort */ }
    }

    /**
     * Jobs marked applied — the set an inbox reply can be about. `applied` is
     * written by the desktop shell's /applied and arrives here through sync.
     */
    fun appliedJobs(): List<AppliedJob> = decisions.keys().asSequence().mapNotNull { key ->
        val rec = decisions.optJSONObject(key) ?: return@mapNotNull null
        if (rec.optString("decision") != "applied") return@mapNotNull null
        AppliedJob(
            key = key,
            company = rec.optString("company"),
            title = rec.optString("title"),
        )
    }.filter { it.company.isNotBlank() }.toList()

    // --- cross-device sync ---------------------------------------------------------

    /**
     * Two-way merge with the sync DB: pull remote decisions (later ts wins) and
     * jobs, then push back anything only this device has. Returns a short
     * human-readable summary, or null when sync is off/unreachable.
     */
    fun syncWithRemote(): String? {
        if (!Sync.enabled) return null
        val remoteDecisions = Sync.pullDecisions()
        val remoteJobs = Sync.pullJobs()
        if (remoteDecisions.isEmpty() && remoteJobs.isEmpty()) {
            // Could be an empty DB — still push local state up so it seeds.
            Sync.pushDecisions(decisions)
            Sync.pushJobs(loadJobs())
            Sync.pushReplies(replies.asJson())
            return "sync: seeded remote"
        }
        var mergedDecisions = 0
        for ((remoteKey, record) in remoteDecisions) {
            // Canonicalize the incoming key so a raw/legacy remote key never
            // re-enters local state (and thus never gets pushed back up).
            val key = canonicalKey(remoteKey, record)
            val mine = decisions.optJSONObject(key)
            if (record.optString("decision") == "deleted") {
                // Tombstone: a delete that must converge instead of resurrect.
                // Newer-or-equal tombstones kill the local record; a later real
                // decision (pushed up by decide()) overwrites the tombstone.
                if (mine != null && record.optString("ts") >= mine.optString("ts")) {
                    decisions.remove(key)
                    mergedDecisions++
                }
                continue
            }
            if (mine == null || record.optString("ts") > mine.optString("ts")) {
                decisions.put(key, record)
                mergedDecisions++
            }
        }
        if (mergedDecisions > 0) persistDecisions()
        val newJobs = saveJobs(remoteJobs)
        // Replies: this device is the only writer, but another install may have
        // scanned — merge remote in first, then push the union back.
        replies.mergeRemote(Sync.pullReplies())
        // Push back what only this device knows.
        Sync.pushDecisions(decisions)
        val remoteKeys = remoteJobs.map { Sync.jobKey(it) }.toSet()
        Sync.pushJobs(loadJobs().filter { Sync.jobKey(it) !in remoteKeys })
        Sync.pushReplies(replies.asJson())
        refreshIncomeState()
        return "sync: +${newJobs.size} jobs, +$mergedDecisions decisions"
    }

    // --- UWV zero-income declaration state --------------------------------------

    private val incomeStateFile = File(dir, "uwv_income.json")

    /**
     * Refresh the cached zero-income declaration bookkeeping from the laptop's
     * `uwv_state` doc. The phone never files it (no browser/DigiD here) — it only
     * mirrors the laptop's record so the menu can nudge when this month is still
     * unfiled. Best-effort: a sync failure keeps the previous cache.
     */
    fun refreshIncomeState() {
        if (!Sync.enabled) return
        val reported = Sync.pullIncomeState()
        if (reported.isEmpty()) return // sync off / doc missing: keep the cache
        try {
            incomeStateFile.writeText(
                JSONObject().put("reported", org.json.JSONArray(reported.toList())).toString()
            )
        } catch (e: Exception) { /* best-effort */ }
    }

    /** True when this month's zero-income declaration is not filed yet. */
    fun incomeDue(): Boolean {
        val reported = try {
            val arr = JSONObject(incomeStateFile.readText()).optJSONArray("reported")
            (0 until (arr?.length() ?: 0)).map { arr!!.getString(it) }.toSet()
        } catch (e: Exception) {
            emptySet()
        }
        val month = java.time.YearMonth.now().toString() // "YYYY-MM"
        return month !in reported
    }
}
