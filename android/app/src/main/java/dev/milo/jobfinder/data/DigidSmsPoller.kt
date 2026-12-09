package dev.milo.jobfinder.data

import android.content.Context
import android.provider.Telephony
import android.util.Log

/**
 * Polls the SMS content provider for recent DigiD messages and relays their
 * codes to the laptop (see [DigidSmsRelay]).
 *
 * This is the path that actually works on modern Android: the `SMS_RECEIVED`
 * broadcast is delivered only to the default SMS app, so a non-default app must
 * read `content://sms` itself (`RECEIVE_SMS` grants that read access). The
 * provider is queried for messages newer than the last seen one, so each DigiD
 * code is relayed once.
 *
 * Driven by [InboxWorker]'s hourly cycle and on app launch — a DigiD code is
 * only useful for ~15 minutes, so the poll runs whenever the app is alive.
 */
object DigidSmsPoller {

    private const val TAG = "DigidSmsPoller"

    /** How far back to look on the very first poll (ms). */
    private const val BACKFILL_MS = 30 * 60 * 1000L // 30 min

    /**
     * Relay any DigiD code in messages newer than [sinceMs]. Returns the number
     * relayed. Reads the provider on the calling thread — call off the main one.
     */
    fun pollOnce(context: Context, sinceMs: Long): Int {
        if (!Sync.enabled) return 0
        var relayed = 0
        try {
            val cursor = context.contentResolver.query(
                Telephony.Sms.CONTENT_URI,
                arrayOf(Telephony.Sms.ADDRESS, Telephony.Sms.BODY, Telephony.Sms.DATE),
                "${Telephony.Sms.DATE} > ?",
                arrayOf(sinceMs.toString()),
                "${Telephony.Sms.DATE} ASC",
            )
            cursor?.use {
                val addr = it.getColumnIndexOrThrow(Telephony.Sms.ADDRESS)
                val body = it.getColumnIndexOrThrow(Telephony.Sms.BODY)
                while (it.moveToNext()) {
                    val sender = it.getString(addr) ?: continue
                    val text = it.getString(body) ?: continue
                    if (DigidSms.extractCode(sender, text) != null) {
                        DigidSmsRelay.relay(sender, text)
                        relayed++
                    }
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "SMS provider poll failed", e)
        }
        return relayed
    }
}