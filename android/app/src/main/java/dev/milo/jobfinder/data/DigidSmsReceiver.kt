package dev.milo.jobfinder.data

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony
import android.util.Log

/**
 * Relays DigiD login codes from the phone to the laptop via Firestore
 * (`digid_codes` collection). The laptop's UWV login flow polls that collection
 * and types the code into the DigiD page automatically.
 *
 * Why a content-provider poll and not the `SMS_RECEIVED` broadcast: on modern
 * Android that broadcast is delivered **only to the default SMS app**, and
 * JobFinder is (correctly) not one — so a manifest receiver never sees DigiD's
 * SMS. `RECEIVE_SMS` does grant read access to `content://sms`, so [DigidSmsPoller]
 * reads recent messages from the provider instead. The broadcast receiver is
 * kept as a best-effort fast path for the devices/ROMs that do deliver it, and
 * both paths funnel into [relay].
 *
 * Privacy: DigiD codes expire in ~15 minutes and the collection is locked to
 * Milo's uid; the phone is the only writer, the laptop the only reader. Only
 * the code and a timestamp are written — never the sender, body or the rest of
 * the message.
 */
object DigidSmsRelay {

    private const val TAG = "DigidSmsRelay"

    /** Extract the code from one SMS and, if it's a DigiD code, relay it. */
    fun relay(sender: String, body: String) {
        val code = DigidSms.extractCode(sender, body) ?: return
        pushCode(code)
    }

    private fun pushCode(code: String) {
        // Tasks.await in Sync.pushDigidCode throws on the main thread; the
        // broadcast receiver runs on it, so hand the write to a daemon thread
        // (fire-and-forget: a failed relay just means the laptop waits for
        // manual entry).
        Thread {
            try {
                Sync.pushDigidCode(code)
                Log.i(TAG, "Relayed DigiD code to Firestore")
            } catch (e: Exception) {
                Log.w(TAG, "Failed to relay DigiD code", e)
            }
        }.start()
    }
}

/**
 * BroadcastReceiver fast path: on the devices/ROMs that deliver `SMS_RECEIVED`
 * to non-default apps, this fires the moment the SMS lands. On most modern
 * Android it never fires (the broadcast goes to the default SMS app only) —
 * that's what [DigidSmsPoller] covers. Also answers a dev test action.
 */
class DigidSmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        // Test hook: `adb shell 'am broadcast -n dev.milo.jobfinder/.data.DigidSmsReceiver
        // -a dev.milo.jobfinder.TEST_SMS --es sender DigiD --es body "..."'`
        // exercises the extract+relay path (adb cannot inject SMS_RECEIVED).
        if (intent.action == ACTION_TEST) {
            val sender = intent.getStringExtra("sender") ?: ""
            val body = intent.getStringExtra("body") ?: ""
            Log.i(TAG, "TEST_SMS sender=$sender")
            DigidSmsRelay.relay(sender, body)
            return
        }
        if (intent.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        if (!Sync.enabled) return

        val messages = Telephony.Sms.Intents.getMessagesFromIntent(intent) ?: return
        // Multi-part SMS arrive as one broadcast with several parts per sender;
        // reassemble per sender so the code isn't split across parts.
        val bodyBySender = LinkedHashMap<String, StringBuilder>()
        for (m in messages) {
            val sender = m.originatingAddress ?: continue
            bodyBySender.getOrPut(sender) { StringBuilder() }.append(m.messageBody ?: "")
        }
        for ((sender, body) in bodyBySender) {
            DigidSmsRelay.relay(sender, body.toString())
        }
    }

    private companion object {
        const val TAG = "DigidSmsReceiver"

        /** Test hook action (see [onReceive]); not a real telephony action. */
        const val ACTION_TEST = "dev.milo.jobfinder.TEST_SMS"
    }
}