package dev.milo.jobfinder

import org.json.JSONObject
import android.app.Application
import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import dev.milo.jobfinder.data.DigidSmsPoller
import dev.milo.jobfinder.data.DescFetcher
import dev.milo.jobfinder.data.Generator
import dev.milo.jobfinder.data.InboxScanner
import dev.milo.jobfinder.data.Job
import dev.milo.jobfinder.data.Mail
import dev.milo.jobfinder.data.Profile
import dev.milo.jobfinder.data.Reply
import dev.milo.jobfinder.data.ScanState
import dev.milo.jobfinder.data.SearchEngine
import dev.milo.jobfinder.data.Liveness
import dev.milo.jobfinder.data.Store
import dev.milo.jobfinder.data.Sync
import dev.milo.jobfinder.work.InboxWorker
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job as CoroutineJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

sealed class Screen {
    data object Splash : Screen()
    data object Menu : Screen()
    data object RoleInput : Screen()
    data object Searching : Screen()
    data object Deck : Screen()
    data object Summary : Screen()
    data object Apply : Screen()
    data object Replies : Screen()
}

/** What the apply screen is generating right now. */
enum class GenKind { NONE, COVER_LETTER, ANSWER, SALARY }

/** A cover letter being generated while the user swipes on (deck "apply" key). */
data class BgApply(
    val label: String,
    val job: Job,
    var output: String = "",
    var running: Boolean = true,
    var error: String? = null,
)

class AppViewModel(app: Application) : AndroidViewModel(app) {

    private val filesDir: File = app.filesDir
    private val appContext: Context = app.applicationContext
    val store = Store.of(filesDir)
    private val descFetcher = DescFetcher(File(filesDir, "job_descriptions.json"))
    private val engine = SearchEngine(descFetcher)
    private val generator = Generator(app, descFetcher)

    // Generated cover letters, keyed by decisionKey (filesDir/cl/<key>.txt):
    // opening apply on a job that already has one shows the saved letter
    // instead of drafting a new one.
    private val clDir = File(filesDir, "cl")

    // One-line sync summary shown on the menu (null = sync off or still running).
    var syncStatus by mutableStateOf<String?>(null)
        private set

    init {
        viewModelScope.launch(Dispatchers.IO) {
            val summary = try {
                store.syncWithRemote()
            } catch (e: Exception) {
                "sync failed: ${e.message}"
            }
            withContext(Dispatchers.Main) {
                syncStatus = summary
                refreshReplies()
                refreshIncomeDue()
            }
            launch { Liveness(store, engine).dropOffline() }
            // DigiD 2FA relay: poll the SMS provider for a recent DigiD code and
            // relay it to the laptop. Runs on every launch (a code is only useful
            // for ~15 min, and the laptop's login flow is waiting right about now).
            runCatching {
                DigidSmsPoller.pollOnce(app, System.currentTimeMillis() - 30 * 60 * 1000L)
            }
            // Scan after the sync, so the applied-jobs list a reply is matched
            // against includes anything marked applied on the laptop.
            InboxWorker.schedule(app)
            if (Mail.configured) {
                // Give the first swipes of the session a head start on the network/
                // Firestore connection before the scan's IMAP+LLM traffic competes
                // with them — without this, a swipe's Sync.pushDecision() is still
                // fired immediately, but can sit behind a fresh scan's fetch/classify
                // calls on a slow connection, which reads as "sync waits for the deck."
                delay(15_000)
                runScan()
            }
        }
    }

    // --- inbox replies ------------------------------------------------------------

    private val scanState = ScanState.of(filesDir)
    private val scanner = InboxScanner(store, scanState)

    var replies by mutableStateOf<List<Reply>>(emptyList())
        private set

    /** One-liner for the menu/replies header: invite count, or why it's degraded. */
    var inboxStatus by mutableStateOf<String?>(null)
        private set

    var scanning by mutableStateOf(false)
        private set

    val inviteCount: Int get() = replies.count { it.isInvite }

    /** Applications that can't proceed until Milo answers something. */
    val actionCount: Int get() = replies.count { it.needsAction }

    /** What the menu badges: invites plus unfinished applications. */
    val waitingCount: Int get() = inviteCount + actionCount

    // --- UWV zero-income declaration --------------------------------------------

    /** True when this month's zero-income declaration is not filed yet (laptop files it). */
    var incomeDue by mutableStateOf(false)
        private set

    fun refreshIncomeDue() {
        incomeDue = store.incomeDue()
    }

    fun refreshReplies() {
        replies = store.replies.all()
        inboxStatus = scanner.statusLine()
    }

    /** The reply just swiped away, kept so the screen can offer a short undo. */
    var lastDismissed by mutableStateOf<Reply?>(null)
        private set

    fun dismissReply(reply: Reply) {
        setDismissed(reply.id, true)
        lastDismissed = reply
        refreshReplies()
    }

    fun undoDismiss() {
        val reply = lastDismissed ?: return
        lastDismissed = null
        setDismissed(reply.id, false)
        refreshReplies()
    }

    /** The undo window closed; the swipe stands. */
    fun clearUndo() {
        lastDismissed = null
    }

    private fun setDismissed(id: String, dismissed: Boolean) {
        val record = store.replies.setDismissed(id, dismissed) ?: return
        viewModelScope.launch(Dispatchers.IO) {
            Sync.pushReplies(JSONObject().put(id, record))
        }
    }

    /** Manual "scan now" from the replies screen. */
    fun scanInboxNow() {
        if (scanning) return
        scanning = true
        viewModelScope.launch(Dispatchers.IO) { runScan() }
    }

    private suspend fun runScan() {
        withContext(Dispatchers.Main) { scanning = true }
        val result = try {
            scanner.scan()
        } catch (e: Exception) {
            InboxScanner.Result(error = e.message?.take(120) ?: "inbox scan failed")
        }
        if (result.toNotify.isNotEmpty()) {
            val sent = Notifications.notify(appContext, result.toNotify)
            store.replies.markNotified(sent)
        }
        withContext(Dispatchers.Main) {
            scanning = false
            refreshReplies()
            if (result.error != null) inboxStatus = "inbox: ${result.error}"
        }
    }

    // --- navigation ------------------------------------------------------------

    private val backStack = mutableStateListOf<Screen>(Screen.Splash)
    val screen: Screen get() = backStack.last()

    fun navigate(s: Screen) {
        backStack.add(s)
    }

    fun replace(s: Screen) {
        backStack.removeAt(backStack.lastIndex)
        backStack.add(s)
    }

    /** Returns false when there is nowhere to go back to (let the system handle it). */
    fun back(): Boolean {
        if (backStack.size <= 1) return false
        // Leaving the apply screen mid-generation keeps the stream alive in the
        // background (it announces itself when it lands) instead of killing it.
        if (screen == Screen.Apply && genRunning) applyJob?.let { bgApply(it) }
        else if (screen == Screen.Apply) stopGeneration()
        if (screen == Screen.Searching) cancelSearch()
        backStack.removeAt(backStack.lastIndex)
        if (screen == Screen.Splash) replace(Screen.Menu) // never land back on the splash
        return true
    }

    fun toMenu() {
        backStack.clear()
        backStack.add(Screen.Menu)
    }

    /** Jump straight to the replies list (tapping an invite notification). */
    fun openReplies() {
        backStack.clear()
        backStack.add(Screen.Menu)
        backStack.add(Screen.Replies)
        refreshReplies()
    }

    // --- search ----------------------------------------------------------------

    var searchQuery by mutableStateOf(Profile.PROFILE_QUERY)
        private set
    var searchNonClimate by mutableStateOf(false)
        private set
    var searchPhase by mutableStateOf("starting")
    var searchDone by mutableStateOf(0)
    var searchTotal by mutableStateOf(1)
    var searchDetail by mutableStateOf("")
    val sourceCounts = mutableStateMapOf<String, String>()
    var searchError by mutableStateOf<String?>(null)
    private var searchJob: CoroutineJob? = null

    fun startSearch(query: String, nonClimate: Boolean = false) {
        searchQuery = query
        searchNonClimate = nonClimate
        searchPhase = "starting"
        searchDone = 0
        searchTotal = 1
        searchDetail = ""
        searchError = null
        sourceCounts.clear()
        navigate(Screen.Searching)
        searchJob = viewModelScope.launch {
            try {
                val jobs = engine.search(query, nonClimate) { p ->
                    viewModelScope.launch(Dispatchers.Main) {
                        searchPhase = p.phase
                        searchDone = p.done
                        searchTotal = p.total
                        searchDetail = p.detail
                        if (p.phase == "sources" && ":" in p.detail) {
                            val name = p.detail.substringBeforeLast(":")
                            sourceCounts[name] = p.detail.substringAfterLast(":")
                        }
                    }
                }
                withContext(Dispatchers.IO) {
                    val added = store.saveJobs(jobs)
                    try {
                        Sync.pushJobs(added)
                    } catch (e: Exception) { /* sync is best-effort */ }
                }
                openDeck(jobs.filter { !store.isDecided(it) })
                replace(Screen.Deck)
            } catch (e: Exception) {
                searchError = e.message ?: "search failed"
            }
        }
    }

    fun cancelSearch() {
        searchJob?.cancel()
        searchJob = null
    }

    // --- deck ---------------------------------------------------------------------

    val deck = mutableStateListOf<Job>()
    var deckIndex by mutableStateOf(0)
    val liked = mutableStateListOf<Job>()
    var passedCount by mutableStateOf(0)
        private set
    var undoJob by mutableStateOf<Job?>(null)
        private set
    var undoDeadline by mutableStateOf(0L)
        private set
    private var undoWasLiked = false
    // Card expansion: null | "desc" | "company"
    var expanded by mutableStateOf<String?>(null)

    fun openDeck(jobs: List<Job>) {
        deck.clear()
        // Pearls (supermatches) first, then most recent; undated jobs at the end.
        deck.addAll(jobs.sortedWith(compareByDescending<Job> { it.isPearl }
            .thenByDescending { it.postedDate }
            .thenByDescending { it.fitScore }))
        deckIndex = 0
        liked.clear()
        passedCount = 0
        undoJob = null
        expanded = null
        prefetchDescriptions()
    }

    fun reviewSavedJobs() {
        openDeck(store.undecidedSavedJobs())
        navigate(Screen.Deck)
    }

    fun decide(likedIt: Boolean) {
        val job = deck.getOrNull(deckIndex) ?: return
        val record = store.decide(job, likedIt)
        viewModelScope.launch(Dispatchers.IO) {
            try {
                Sync.pushDecision(job.decisionKey, record)
            } catch (e: Exception) { /* sync is best-effort */ }
        }
        if (likedIt) liked.add(job) else passedCount++
        undoJob = job
        undoWasLiked = likedIt
        undoDeadline = System.currentTimeMillis() + 5000
        deckIndex++
        expanded = null
        prefetchDescriptions()
        if (deckIndex >= deck.size) replace(Screen.Summary)
    }

    fun undo() {
        val job = undoJob ?: return
        if (System.currentTimeMillis() > undoDeadline) {
            undoJob = null
            return
        }
        store.undecide(job)
        viewModelScope.launch(Dispatchers.IO) {
            try {
                Sync.pushDecision(job.decisionKey, null)
            } catch (e: Exception) { /* sync is best-effort */ }
        }
        if (undoWasLiked) liked.remove(job) else passedCount--
        if (screen == Screen.Summary) replace(Screen.Deck)
        deckIndex = deck.indexOf(job).coerceAtLeast(0)
        undoJob = null
        expanded = null
    }

    private fun prefetchDescriptions() {
        for (i in deckIndex until minOf(deckIndex + 3, deck.size)) {
            val job = deck[i]
            if (job.desc == null && job.url.startsWith("http")) {
                viewModelScope.launch(Dispatchers.IO) {
                    val text = try {
                        descFetcher.fetch(job.url)
                    } catch (e: Exception) {
                        ""
                    }
                    withContext(Dispatchers.Main) {
                        job.desc = text.ifBlank { job.snippet.ifBlank { "(no description available)" } }
                        if (deck.getOrNull(deckIndex) == job) deckRefresh++
                    }
                }
            }
        }
    }

    // Bumped when async data lands on the visible card, to trigger recomposition
    // (Job fields are plain vars, not Compose state).
    var deckRefresh by mutableStateOf(0)

    fun loadCompanyInfo(job: Job) {
        if (job.companyInfo != null) return
        job.companyInfo = "loading…"
        viewModelScope.launch(Dispatchers.IO) {
            val info = generator.companyInfo(job.company)
            withContext(Dispatchers.Main) {
                job.companyInfo = info
                deckRefresh++
            }
        }
    }

    // --- apply screen ------------------------------------------------------------------

    var applyJob by mutableStateOf<Job?>(null)
        private set
    var applyUrl by mutableStateOf("")
        private set
    var applyHeader by mutableStateOf("")
    var applyDescription by mutableStateOf<String?>(null) // null = still fetching
    var genKind by mutableStateOf(GenKind.NONE)
    var genOutput by mutableStateOf("")
    var genRunning by mutableStateOf(false)
    var genError by mutableStateOf<String?>(null)
    private var genStopped = false

    // Cover letters that keep generating while the user is elsewhere (an apply
    // left mid-stream): the deck shows their status and a notification
    // announces when they land.
    val bgApplies = mutableStateListOf<BgApply>()
    private val bgStopped = mutableSetOf<String>() // decisionKeys with a stopped run

    /**
     * Kick a cover letter off in the background (always sober — a drunk draft is
     * only ever proposed on the apply screen) without navigating anywhere: the letter keeps generating while the user
     * swipes on, and a notification announces when it lands.
     */
    fun bgApply(job: Job) {
        if (bgApplies.any { it.job.decisionKey == job.decisionKey && it.running }) return
        val entry = BgApply(label = "${job.company} — ${job.title}", job = job)
        bgApplies.add(entry)
        viewModelScope.launch(Dispatchers.IO) {
            try {
                var desc = job.desc
                if (desc.isNullOrBlank() && job.url.startsWith("http")) {
                    desc = try {
                        generator.fetchDescription(job.url)
                    } catch (e: Exception) {
                        ""
                    }
                }
                val context = generator.buildJobContext(job, desc.orEmpty())
                if (context.isBlank()) {
                    entry.error = "no job description"
                    return@launch
                }
                val text = generator.streamCoverLetter(
                    context, "",
                    drunk = false,
                    shouldStop = { bgStopped.contains(job.decisionKey) },
                    onDelta = { delta -> entry.output += delta },
                )
                entry.output = text.ifBlank { entry.output }
            } catch (e: Exception) {
                entry.error = e.message?.take(120) ?: "generation failed"
            } finally {
                entry.running = false
                val note = if (entry.error != null) "failed: ${entry.error}"
                else if (bgStopped.contains(job.decisionKey)) "stopped"
                else "ready — open the app to read it"
                Notifications.notifyGeneration(
                    appContext,
                    job.decisionKey,
                    if (entry.error != null) "Cover letter failed" else "Cover letter ready",
                    entry.label,
                    note,
                )
            }
        }
    }

    /** Stop a background cover letter (the run ends as "stopped", not "ready"). */
    fun stopBgApply(entry: BgApply) {
        bgStopped.add(entry.job.decisionKey)
    }

    /**
     * Open the apply screen for a deck/saved job. A cover letter that already
     * exists for this job (saved under its decisionKey) is shown as-is instead
     * of re-drafting; otherwise the letter streams here right away (the deck's
     * "apply" / the old TUI 'a' flow): the letter is the interesting part, so
     * it streams; the posting opens in the browser via the screen's "open"
     * button.
     */
    fun openApply(job: Job) {
        applyJob = job
        applyUrl = job.url
        applyHeader = "${job.title} @ ${job.company}"
        applyDescription = job.desc
        resetGeneration()
        navigate(Screen.Apply)
        val saved = savedLetter(job.decisionKey)
        if (saved != null) {
            genKind = GenKind.COVER_LETTER
            genOutput = saved
            genRunning = false
            return
        }
        if (applyDescription == null && job.url.startsWith("http")) {
            fetchApplyDescription(job.url, onDone = { startCoverLetter() })
        } else {
            startCoverLetter()
        }
    }

    /** The saved cover letter for a job, or null when there is none. */
    private fun savedLetter(key: String): String? =
        try {
            File(clDir, "$key.txt").takeIf { it.exists() }?.readText()?.takeIf { it.isNotBlank() }
        } catch (e: Exception) {
            null
        }

    private fun saveLetter(key: String, text: String) {
        if (text.isBlank()) return
        try {
            clDir.mkdirs()
            File(clDir, "$key.txt").writeText(text)
        } catch (e: Exception) { /* best-effort */ }
    }

    /** Persist a finished cover letter so reopening apply shows it, not a re-draft. */
    private fun rememberLetter(text: String) {
        val job = applyJob ?: return
        saveLetter(job.decisionKey, text)
    }

    /** Start the cover-letter stream on the apply screen (if there's a job). */
    private fun startCoverLetter() {
        val job = applyJob ?: return
        if (genRunning) return
        generateCoverLetter("")
    }

    /** Open the apply screen from a shared URL (share target entry point). */
    fun openSharedUrl(url: String) {
        applyJob = null
        applyUrl = url
        applyHeader = url.substringAfter("://").take(60)
        applyDescription = null
        resetGeneration()
        // Whatever the app was doing, a share lands on the apply screen over the menu.
        backStack.clear()
        backStack.add(Screen.Menu)
        backStack.add(Screen.Apply)
        fetchApplyDescription(url, extractMeta = true)
    }

    private fun fetchApplyDescription(url: String, extractMeta: Boolean = false, onDone: (() -> Unit)? = null) {
        viewModelScope.launch(Dispatchers.IO) {
            val text = try {
                generator.fetchDescription(url)
            } catch (e: Exception) {
                ""
            }
            var header: String? = null
            if (extractMeta) {
                // A shared URL becomes a saved job (and syncs to the other devices).
                val (company, role) = if (text.isNotBlank()) generator.extractJobMeta(text)
                else "Unknown" to "Role"
                if (company != "Unknown") header = "$role @ $company"
                val job = Job.make(
                    title = if (role != "Role") role else url.substringAfter("://").take(60),
                    company = company,
                    url = url,
                    postedDate = java.time.LocalDate.now().toString(),
                    source = "shared",
                ).also { it.desc = text.ifBlank { null } }
                try {
                    Sync.pushJobs(store.saveJobs(listOf(job)))
                } catch (e: Exception) { /* sync is best-effort */ }
            }
            withContext(Dispatchers.Main) {
                applyDescription = text
                applyJob?.let { if (it.desc == null && text.isNotBlank()) it.desc = text }
                header?.let { applyHeader = it }
                onDone?.invoke()
            }
        }
    }

    private fun resetGeneration() {
        stopGeneration()
        genKind = GenKind.NONE
        genOutput = ""
        genError = null
    }



    fun stopGeneration() {
        genStopped = true
        genRunning = false
    }

    private fun runGeneration(kind: GenKind, block: (shouldStop: () -> Boolean, onDelta: (String) -> Unit) -> String) {
        stopGeneration()
        genStopped = false
        genKind = kind
        genOutput = ""
        genError = null
        genRunning = true
        viewModelScope.launch(Dispatchers.IO) {
            try {
                val text = block({ genStopped }) { delta ->
                    viewModelScope.launch(Dispatchers.Main) { genOutput += delta }
                }
                // A finished cover letter is remembered under the job's key:
                // reopening apply shows it instead of re-drafting.
                if (kind == GenKind.COVER_LETTER) rememberLetter(text)
            } catch (e: Exception) {
                withContext(Dispatchers.Main) { genError = e.message ?: "generation failed" }
            } finally {
                withContext(Dispatchers.Main) { genRunning = false }
            }
        }
    }

    private fun applyJobContext(): String =
        generator.buildJobContext(applyJob, applyDescription ?: "")

    // Sober by default. The rougher "drunk draft" (raw material to rewrite by hand) is
    // proposed for pearls on the apply screen and only written when asked for.
    fun generateCoverLetter(extraContext: String, drunk: Boolean = false) =
        runGeneration(GenKind.COVER_LETTER) { stop, delta ->
            generator.streamCoverLetter(
                applyJobContext(), extraContext,
                drunk = drunk,
                shouldStop = stop, onDelta = delta,
            )
        }

    /**
     * A background cover letter that just finished: open the apply screen on
     * its text (tapping the notification lands here).
     */
    fun openBgApply(entry: BgApply) {
        applyJob = entry.job
        applyUrl = entry.job.url
        applyHeader = "${entry.job.title} @ ${entry.job.company}"
        applyDescription = entry.job.desc
        genKind = GenKind.COVER_LETTER
        genOutput = entry.output
        genRunning = false
        genError = entry.error
        navigate(Screen.Apply)
    }

    /** Notification tap: find the finished background letter by decisionKey and show it. */
    fun openBgApplyByKey(key: String?) {
        val entry = bgApplies.firstOrNull { it.job.decisionKey == key && !it.running }
            ?: bgApplies.firstOrNull { it.job.decisionKey == key }
            ?: return
        openBgApply(entry)
    }

    fun generateAnswer(question: String) = runGeneration(GenKind.ANSWER) { stop, delta ->
        generator.streamAnswer(question, applyJobContext(), stop, delta)
    }

    fun generateSalary() = runGeneration(GenKind.SALARY) { stop, delta ->
        generator.streamSalary(applyJobContext(), stop, delta)
    }
}
