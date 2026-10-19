package dev.milo.jobfinder.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit

/**
 * Startup scan, ported from pipeline/liveness.py: pass on saved jobs (general roles,
 * undecided, liked-not-applied) whose posting has gone offline. Jobs checked within
 * [RECHECK_AFTER_MS] are skipped. Offline ones get a synced "no" (reason: offline).
 */
class Liveness(private val store: Store, private val engine: SearchEngine) {

    companion object {
        const val RECHECK_AFTER_MS = 3L * 24 * 3600 * 1000
    }

    /** Returns how many jobs were dropped. */
    suspend fun dropOffline(): Int {
        val now = System.currentTimeMillis()
        val due = store.liveCandidates()
            .filter { now - store.lastChecked(it) > RECHECK_AFTER_MS }
            .distinctBy { it.decisionKey }
        if (due.isEmpty()) return 0

        val offline = java.util.Collections.synchronizedList(mutableListOf<Job>())
        coroutineScope {
            val sem = Semaphore(10)
            due.map { job ->
                async(Dispatchers.IO) {
                    sem.withPermit {
                        // Only http(s) URLs can be judged; others count as alive.
                        if (job.url.startsWith("http") && !engine.isOnline(job)) offline.add(job)
                    }
                }
            }.awaitAll()
        }
        store.markChecked(due.filter { it !in offline }, now)
        for (job in offline) {
            val record = store.markOffline(job) ?: continue
            try {
                Sync.pushDecision(job.decisionKey, record)
            } catch (e: Exception) { /* sync is best-effort */ }
        }
        return offline.size
    }
}
