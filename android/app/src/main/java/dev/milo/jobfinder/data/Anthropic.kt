package dev.milo.jobfinder.data

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/** Thin Anthropic Messages API client (blocking + SSE streaming) over OkHttp. */
object Anthropic {
    private const val API_URL = "https://api.anthropic.com/v1/messages"
    private const val VERSION = "2023-06-01"

    const val GENERATION_MODEL = "claude-sonnet-4-6"
    const val FAST_MODEL = "claude-haiku-4-5"

    /**
     * With an OpenRouter key set, fast-tier calls (reply triage/classification,
     * validation) go there instead. Picked by running the reply-classifier prompt
     * over the 39 labelled mail fixtures: 39/39 with no missed invites and no
     * false notifications, ahead of deepseek-v4(.1)-flash, glm-5.3-flash and
     * gpt-6-luna (37–38/39, each notifying on a "verify your email" mail), at
     * ~1.3 s median.
     */
    const val OPENROUTER_FAST_MODEL = "anthropic/claude-haiku-5.5"
    private const val OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

    private val client: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(180, TimeUnit.SECONDS)
        .build()

    private fun buildRequest(body: JSONObject): Request = Request.Builder()
        .url(API_URL)
        .header("x-api-key", Keys.ANTHROPIC_API_KEY)
        .header("anthropic-version", VERSION)
        .post(body.toString().toRequestBody("application/json".toMediaType()))
        .build()

    /** Blocking completion; returns the text content or throws with the API error. */
    fun complete(
        model: String,
        maxTokens: Int,
        system: String? = null,
        user: String,
        outputSchema: JSONObject? = null,
    ): String {
        if (model == FAST_MODEL && Keys.OPENROUTER_API_KEY.isNotBlank()) {
            return completeOpenRouter(maxTokens, system, user, outputSchema)
        }
        val body = JSONObject()
            .put("model", model)
            .put("max_tokens", maxTokens)
            .put("messages", JSONArray().put(JSONObject().put("role", "user").put("content", user)))
        if (system != null) body.put("system", system)
        if (outputSchema != null) {
            body.put(
                "output_config",
                JSONObject().put(
                    "format",
                    JSONObject().put("type", "json_schema").put("schema", outputSchema)
                )
            )
        }
        client.newCall(buildRequest(body)).execute().use { resp ->
            val text = resp.body?.string() ?: ""
            if (!resp.isSuccessful) {
                val msg = try {
                    JSONObject(text).optJSONObject("error")?.optString("message")
                } catch (e: Exception) {
                    null
                }
                throw RuntimeException("API ${resp.code}: ${msg ?: text.take(200)}")
            }
            val content = JSONObject(text).optJSONArray("content") ?: return ""
            for (i in 0 until content.length()) {
                val block = content.getJSONObject(i)
                if (block.optString("type") == "text") return block.optString("text")
            }
            return ""
        }
    }

    /** OpenAI-style chat completion on [OPENROUTER_FAST_MODEL]; same error shape as [complete]. */
    private fun completeOpenRouter(
        maxTokens: Int,
        system: String?,
        user: String,
        outputSchema: JSONObject?,
    ): String {
        val messages = JSONArray()
        if (system != null) messages.put(JSONObject().put("role", "system").put("content", system))
        messages.put(JSONObject().put("role", "user").put("content", user))
        val body = JSONObject()
            .put("model", OPENROUTER_FAST_MODEL)
            // Headroom for hidden reasoning, which counts against max_tokens.
            .put("max_tokens", maxOf(maxTokens, 4096))
            .put("reasoning", JSONObject().put("effort", "low"))
            .put("messages", messages)
        if (outputSchema != null) {
            body.put(
                "response_format",
                JSONObject().put("type", "json_schema").put(
                    "json_schema",
                    JSONObject().put("name", "output").put("strict", true).put("schema", outputSchema)
                )
            )
        }
        val request = Request.Builder()
            .url(OPENROUTER_URL)
            .header("Authorization", "Bearer ${Keys.OPENROUTER_API_KEY}")
            .post(body.toString().toRequestBody("application/json".toMediaType()))
            .build()
        client.newCall(request).execute().use { resp ->
            val text = resp.body?.string() ?: ""
            if (!resp.isSuccessful) {
                val msg = try {
                    JSONObject(text).optJSONObject("error")?.optString("message")
                } catch (e: Exception) {
                    null
                }
                throw RuntimeException("API ${resp.code}: ${msg ?: text.take(200)}")
            }
            val json = JSONObject(text)
            json.optJSONObject("error")?.let {
                throw RuntimeException("API 502: ${it.optString("message")}")
            }
            return json.optJSONArray("choices")?.optJSONObject(0)
                ?.optJSONObject("message")?.optString("content").orEmpty()
        }
    }

    /**
     * Streaming completion: calls [onDelta] per text chunk, returns the full text.
     * Check [shouldStop] between chunks to support cancellation.
     */
    fun stream(
        model: String,
        maxTokens: Int,
        system: String?,
        user: String,
        shouldStop: () -> Boolean = { false },
        onDelta: (String) -> Unit,
    ): String = stream(
        model, maxTokens, system,
        JSONArray().put(JSONObject().put("role", "user").put("content", user)),
        shouldStop, onDelta,
    )

    /** Streaming completion over an explicit message history (multi-turn). */
    fun stream(
        model: String,
        maxTokens: Int,
        system: String?,
        messages: JSONArray,
        shouldStop: () -> Boolean = { false },
        onDelta: (String) -> Unit,
    ): String {
        val body = JSONObject()
            .put("model", model)
            .put("max_tokens", maxTokens)
            .put("stream", true)
            .put("messages", messages)
        if (system != null) body.put("system", system)

        val full = StringBuilder()
        client.newCall(buildRequest(body)).execute().use { resp ->
            if (!resp.isSuccessful) {
                val text = resp.body?.string() ?: ""
                val msg = try {
                    JSONObject(text).optJSONObject("error")?.optString("message")
                } catch (e: Exception) {
                    null
                }
                throw RuntimeException("API ${resp.code}: ${msg ?: text.take(200)}")
            }
            val source = resp.body?.source() ?: return ""
            while (!source.exhausted()) {
                if (shouldStop()) break
                val line = source.readUtf8Line() ?: break
                if (!line.startsWith("data:")) continue
                val payload = line.removePrefix("data:").trim()
                if (payload.isEmpty() || payload == "[DONE]") continue
                val event = try {
                    JSONObject(payload)
                } catch (e: Exception) {
                    continue
                }
                if (event.optString("type") == "content_block_delta") {
                    val delta = event.optJSONObject("delta") ?: continue
                    if (delta.optString("type") == "text_delta") {
                        val t = delta.optString("text")
                        full.append(t)
                        onDelta(t)
                    }
                }
            }
        }
        return full.toString()
    }
}
