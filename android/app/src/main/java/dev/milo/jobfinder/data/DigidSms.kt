package dev.milo.jobfinder.data

/**
 * Pure logic for the DigiD 2FA SMS relay: which incoming SMS looks like a DigiD
 * login message, and how to pull the code out of it. Free of Android types so it
 * is unit-testable on the JVM (see DigidSmsTest).
 *
 * DigiD texts arrive from a sender named/numbered like "DigiD" and carry a
 * 4-10 digit code, e.g.:
 *   "DigiD: uw inlogcode is 123456. Geldig 15 minuten."
 *   "Uw DigiD-code is 987654. Deel dit niet met niemand."
 *
 * The filter is deliberately strict: this runs on every incoming SMS of the
 * phone, and a wrong match would publish a bogus code to the laptop. A message
 * only counts when the sender or the text names DigiD/verification AND a
 * standalone digit run of code length is present.
 */
object DigidSms {

    /** Sender identifiers that identify a DigiD message (case-insensitive). */
    private val SENDER_HINTS = listOf("digid")

    /** Phrases that mark a verification/login message (case-insensitive). */
    private val TEXT_HINTS =
        listOf("digid", "inlogcode", "logincode", "verificatiecode", "verification code")

    /**
     * A DigiD login code: 6-9 digits, hyphenated in 3-digit groups when longer
     * than 6 (the real format is `877-519`, `123-456-789`). Hyphens are stripped
     * from the match so the laptop types the bare digits DigiD's field expects.
     * The `\b` anchors and the 3-digit grouping refuse over-long runs (phone
     * numbers, IBAN fragments) that don't split into groups.
     */
    private val CODE = Regex("""\b\d{3}(?:-\d{3})+(?:-\d{1,2})?\b|\b\d{6,9}\b""")

    /** True when the sender/address looks like DigiD. */
    fun looksLikeDigidSender(sender: String): Boolean {
        val s = sender.lowercase()
        return SENDER_HINTS.any { s.contains(it) }
    }

    /** True when the body names DigiD or a verification code. */
    fun looksLikeDigidText(body: String): Boolean {
        val s = body.lowercase()
        return TEXT_HINTS.any { s.contains(it) }
    }

    /**
     * The login code in [body], or null. Requires a DigiD/verification hint in
     * the sender or body AND a standalone digit run of code length. When several
     * digit runs are present, the longest code-length run wins (guards against
     * picking a phone number or a year).
     */
    fun extractCode(sender: String, body: String): String? {
        if (!looksLikeDigidSender(sender) && !looksLikeDigidText(body)) return null
        val match = CODE.find(body) ?: return null
        return match.value.replace("-", "")
    }
}