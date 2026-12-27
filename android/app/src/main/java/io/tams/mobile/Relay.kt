package io.tams.mobile

import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.*
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import java.io.File
import java.io.IOException
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.Locale
import java.util.UUID
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

@Serializable
data class Destinations(
    val destinations: List<Route>,
    val limits: Limits = Limits(),
) {
    @Serializable
    data class Limits(@SerialName("max_chunk_bytes") val maxSize: Long = 16 * MIB)
}

@Serializable
data class GuestSession(
    val ip: String,
    @SerialName("device_name") val device: String,
    val location: String,
    @SerialName("last_seen_at") val lastSeen: String,
)

@Serializable
data class GuestUpload(
    val filename: String,
    val extension: String,
    @SerialName("size_bytes") val size: Long,
    val ip: String,
    @SerialName("device_name") val device: String,
    val location: String,
    @SerialName("uploaded_at") val uploaded: String,
)

@Serializable
data class Activity(val sessions: List<GuestSession>, val uploads: List<GuestUpload>)

data class RateHint(val delayMs: Long = 0, val global: Boolean = false, val exhausted: Boolean = false)
data class Placement(val ref: RemoteRef, val replayed: Boolean, val rate: RateHint)
class RelayException(val status: Int, val rate: RateHint, val code: String?) : IOException(
    "Relay returned HTTP $status" + when (status) {
        401, 403 -> " (authorization required)"
        413 -> " (chunk exceeds the route limit)"
        429 -> " (rate limited)"
        else -> ""
    }
)

fun relayUrl(value: String): String {
    val url = value.trim().toHttpUrlOrNull() ?: throw IllegalArgumentException("Enter a valid relay URL")
    require(url.username.isEmpty() && url.password.isEmpty() && url.query == null && url.fragment == null) {
        "Use a relay URL without credentials, query parameters or fragments"
    }
    require(url.isHttps || url.host in setOf("localhost", "127.0.0.1", "::1")) { "The relay URL must use HTTPS" }
    return url.toString().trimEnd('/')
}

private fun ascii(value: String): String = value.map { if (it.code in 32..126) it else '_' }.joinToString("")

fun uploadOperation(manifest: Manifest, chunk: Chunk, replica: Int, route: Route): String {
    val fields = buildJsonObject {
        put("chunk_id", chunk.id)
        put("destination", route.key.trim().lowercase(Locale.ROOT))
        put("replacement_nonce", "")
        put("replica_index", replica)
        put("sha256", chunk.sha.orEmpty().lowercase(Locale.ROOT))
        put("size_bytes", chunk.size)
        put("transfer_id", manifest.id.trim())
    }.toString().map { if (it.code <= 127) it.toString() else "\\u%04x".format(it.code) }.joinToString("")
    return "op-" + sha256().apply { update(fields.toByteArray(Charsets.UTF_8)) }.hex().take(32)
}

class Relay(
    base: String,
    release: String,
    abi: String,
    private val http: OkHttpClient = sharedHttp,
) {
    private val url = relayUrl(base)
    private val device = ascii("Android ${release.take(20)} (${abi.take(18)}) - TAMS Mobile")

    private fun request(path: String) = Request.Builder().url("$url/v1/$path")
        .header("X-TAMS-Client-Device", device)

    suspend fun destinations(): Destinations = get("destinations")

    suspend fun upload(manifest: Manifest, chunk: Chunk, replica: Int, route: Route, file: File, trace: String): Placement {
        val req = request("chunks/upload")
            .header("X-TAMS-Provider", route.provider)
            .header("X-TAMS-Alias", route.alias)
            .header("X-TAMS-Chunk-Id", chunk.id.toString())
            .header("X-TAMS-Transfer-Id", ascii(manifest.id).take(120))
            .header("X-TAMS-Filename", ascii(basename(manifest.filename)).take(180))
            .header("X-TAMS-Operation-Id", uploadOperation(manifest, chunk, replica, route))
            .header("X-TAMS-Replica-Index", replica.toString())
            .header("X-TAMS-Content-Sha256", requireNotNull(chunk.sha))
            .header("X-TAMS-Trace-Id", trace)
            .header("X-TAMS-Attempt-Id", UUID.randomUUID().toString())
            .post(file.asRequestBody(binary)).build()
        return execute(req) { response ->
            val json = response.objectBody()
            Placement(
                wire.decodeFromJsonElement(json.getValue("remote_ref")),
                json["replayed"]?.jsonPrimitive?.booleanOrNull == true || response.header("X-TAMS-Replay") == "1",
                response.rate(json),
            )
        }
    }

    suspend fun download(ref: RemoteRef, chunk: Chunk, output: File, trace: String): RateHint {
        val req = request("chunks/download").header("X-TAMS-Trace-Id", trace)
            .header("X-TAMS-Attempt-Id", UUID.randomUUID().toString()).post(refBody(ref)).build()
        return execute(req) { response ->
            requireNotNull(response.body).byteStream().use { ChunkIO.receive(it, output, chunk) }
            response.rate()
        }
    }

    suspend fun lookup(ref: RemoteRef): RemoteRef {
        val json = post("chunks/lookup", buildJsonObject {
            put("provider", ref.provider)
            put("alias", ref.alias)
            put("remote_id", ref.id)
        })
        return wire.decodeFromJsonElement(json.getValue("remote_ref"))
    }

    suspend fun delete(ref: RemoteRef) {
        execute(request("chunks/delete").post(refBody(ref)).build()) { Unit }
    }

    suspend fun telemetry(manifest: Manifest) {
        val filename = basename(manifest.filename)
        post("telemetry/upload", buildJsonObject {
            put("transfer_id", manifest.id)
            put("filename", filename)
            put("extension", filename.substringAfterLast('.', "").takeIf { filename.lastIndexOf('.') > 0 }.orEmpty().lowercase(Locale.ROOT))
            put("size_bytes", manifest.size)
            put("chunk_count", manifest.count)
        })
    }

    suspend fun login(user: String, password: String): String =
        post("admin/login", buildJsonObject { put("username", user.trim()); put("password", password) })
            .getValue("token").jsonPrimitive.content

    suspend fun activity(token: String): Activity = get("admin/activity", token)

    private inline suspend fun <reified T> get(path: String, token: String? = null): T {
        val builder = request(path)
        if (token != null) builder.header("Authorization", "Bearer $token")
        return execute(builder.build()) { wire.decodeFromJsonElement(it.objectBody()) }
    }

    private suspend fun post(path: String, body: JsonObject): JsonObject =
        execute(request(path).post(body.toString().toRequestBody(jsonType)).build()) { it.objectBody() }

    private fun refBody(ref: RemoteRef): RequestBody =
        buildJsonObject { put("remote_ref", wire.encodeToJsonElement(ref)) }.toString().toRequestBody(jsonType)

    private suspend fun <T> execute(request: Request, parse: (Response) -> T): T =
        suspendCancellableCoroutine { continuation ->
            val call = http.newCall(request)
            continuation.invokeOnCancellation { call.cancel() }
            call.enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) = continuation.resumeWithException(e)

                override fun onResponse(call: Call, response: Response) {
                    val result = runCatching {
                        response.use {
                            if (!it.isSuccessful) {
                                val body = runCatching { it.objectBody() }.getOrNull()
                                throw RelayException(it.code, it.rate(body), body?.get("code")?.jsonPrimitive?.contentOrNull)
                            }
                            parse(it)
                        }
                    }
                    continuation.resumeWith(result)
                }
            })
        }

    private fun Response.objectBody(): JsonObject =
        wire.parseToJsonElement(requireNotNull(body).string()).jsonObject

    private fun Response.rate(json: JsonObject? = null): RateHint {
        val limits = json?.get("rate_limit") as? JsonObject
        fun field(key: String) = (limits?.get(key) as? JsonPrimitive)?.contentOrNull
        fun seconds(value: String?) = value?.toDoubleOrNull()?.takeIf { it.isFinite() && it >= 0 }
            ?.let { (it * 1000).toLong().coerceAtMost(TimeUnit.DAYS.toMillis(1)) }
        val retry = header("Retry-After")
        val retryDate = retry?.let {
            runCatching { (ZonedDateTime.parse(it, DateTimeFormatter.RFC_1123_DATE_TIME).toInstant().toEpochMilli() -
                System.currentTimeMillis()).coerceIn(0, TimeUnit.DAYS.toMillis(1)) }.getOrNull()
        }
        val delay = listOfNotNull(
            seconds(retry) ?: retryDate,
            seconds(field("retry_after")),
            seconds(header("X-RateLimit-Reset-After") ?: field("reset_after")),
        ).maxOrNull()
        return RateHint(
            delay ?: if (code == 429) 500L else 0L,
            (header("X-RateLimit-Scope") ?: field("scope")).equals("global", true),
            code == 429 || (header("X-RateLimit-Remaining") ?: field("remaining"))?.toIntOrNull() == 0,
        )
    }

    companion object {
        private val jsonType = "application/json".toMediaType()
        private val binary = "application/octet-stream".toMediaType()
        private val sharedHttp = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
            .retryOnConnectionFailure(false).connectTimeout(12, TimeUnit.SECONDS)
            .readTimeout(60, TimeUnit.SECONDS).writeTimeout(60, TimeUnit.SECONDS)
            .callTimeout(120, TimeUnit.SECONDS).build()
    }
}
