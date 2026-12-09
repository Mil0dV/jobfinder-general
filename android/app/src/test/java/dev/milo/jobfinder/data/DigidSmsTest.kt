package dev.milo.jobfinder.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Unit tests for the DigiD SMS filter/extractor used by the 2FA relay.
 *
 * The bar is the same as the reply classifier's: a missed DigiD code means the
 * laptop falls back to manual entry (annoying but safe), while a false positive
 * would publish a bogus code to the Firestore relay (worse). So these tests pin
 * both directions: real DigiD wordings must extract, unrelated SMS must not.
 */
class DigidSmsTest {

    // --- positive: real DigiD wordings must yield the code ---

    @Test
    fun extracts_code_from_digid_sender() {
        assertEquals("123456", DigidSms.extractCode("DigiD", "Uw inlogcode is 123456. Geldig 15 minuten."))
    }

    @Test
    fun extracts_code_from_digid_text_without_sender_hint() {
        assertEquals("987654", DigidSms.extractCode("+31612345678", "Uw DigiD-code is 987654."))
    }

    @Test
    fun extracts_code_case_insensitive_sender() {
        assertEquals("482913", DigidSms.extractCode("DIGID", "inlogcode: 482913"))
    }

    @Test
    fun extracts_hyphenated_code_and_strips_hyphens() {
        // The real DigiD format: "877-519". The hyphens are stripped so the
        // laptop types the bare digits DigiD's field expects.
        assertEquals(
            "877519",
            DigidSms.extractCode("DigiD", "Uw DigiD sms-code om in te loggen bij Mijn UWV is: 877-519"),
        )
    }

    @Test
    fun extracts_hyphenated_three_group_code() {
        assertEquals("123456789", DigidSms.extractCode("DigiD", "Uw DigiD inlogcode is 123-456-789"))
    }

    @Test
    fun picks_longest_code_when_several() {
        // Several code-length runs: the first DigiD-shaped run wins (the real
        // message has exactly one), so a stray longer number is not mistaken.
        assertEquals("1234567", DigidSms.extractCode("DigiD", "Code 1234567, ook 123456, ref 2026"))
    }

    @Test
    fun accepts_verification_code_wording() {
        assertEquals("555123", DigidSms.extractCode("BEVEILIG", "Uw verificatiecode is 555123."))
    }

    // --- negative: unrelated SMS must not yield a code ---

    @Test
    fun ignores_sms_without_digid_hint() {
        assertNull(DigidSms.extractCode("Berichten", "Uw saldo is laag. Bel 0900-1234."))
    }

    @Test
    fun ignores_digid_hint_without_a_code() {
        assertNull(DigidSms.extractCode("DigiD", "Uw inloggegevens zijn gewijzigd."))
    }

    @Test
    fun ignores_too_short_digit_runs() {
        // 3 digits is below the code length; not a login code.
        assertNull(DigidSms.extractCode("DigiD", "Uw code is 123."))
    }

    @Test
    fun ignores_two_digit_groups() {
        // "12-34" is not a DigiD code (needs 3-digit groups).
        assertNull(DigidSms.extractCode("DigiD", "Uw code is 12-34."))
    }

    @Test
    fun ignores_too_long_digit_runs() {
        // 11+ contiguous digits is a phone number / IBAN fragment, not a code.
        // The hyphen-aware regex still refuses it (no 3-digit grouping fits).
        assertNull(DigidSms.extractCode("DigiD", "Uw rekening NL91ABNA0417164300 code 12345678901."))
    }

    @Test
    fun sender_hint_alone_is_not_enough_without_code() {
        assertNull(DigidSms.extractCode("DigiD", "Welkom bij DigiD."))
    }

    @Test
    fun looks_like_digid_sender() {
        assertTrue(DigidSms.looksLikeDigidSender("DigiD"))
        assertTrue(DigidSms.looksLikeDigidSender("DIGID-NL"))
        assertTrue(!DigidSms.looksLikeDigidSender("KPN"))
    }
}