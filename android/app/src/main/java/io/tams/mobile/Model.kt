package io.tams.mobile

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.*
import java.time.Instant
import java.util.Locale

const val MIB = 1024L * 1024
const val DEFAULT_RELAY = "https://tams-relay.tams-relay-app.workers.dev"
internal val wire = Json { ignoreUnknownKeys = true; encodeDefaults = true; explicitNulls = false }
internal fun timestamp(): String = Instant.now().toString()
internal fun basename(name: String): String =
    name.substringAfterLast('/').substringAfterLast('\\')
        .filterNot { it.isISOControl() }.takeIf { it.isNotBlank() && it != "." && it != ".." }
        ?: "download"

@Serializable
data class Route(
    val provider: String,
    val alias: String,
    val configured: Boolean = true,
    @SerialName("max_chunk_mib") val maxMiB: Long = 8,
    val summary: String = "",
) {
    val key get() = "$provider:$alias"
    val maxBytes get() = maxMiB.coerceIn(0, 1024) * MIB
}

val mockRoute = Route("mock", "local", maxMiB = 16)

@Serializable
data class RemoteRef(
    val provider: String,
    @SerialName("destination_alias") val alias: String,
    @SerialName("remote_id") val id: String,
    @SerialName("size_bytes") val size: Long? = null,
    @SerialName("checksum_sha256") val sha: String? = null,
    @SerialName("container_id") val container: String? = null,
    val metadata: Map<String, String> = emptyMap(),
) {
    val route get() = Route(provider, alias, maxMiB = 1024)
}

@Serializable
data class Chunk(
    @SerialName("chunk_id") val id: Int,
    val offset: Long,
    @SerialName("size_bytes") val size: Long,
    @SerialName("sha256") val sha: String? = null,
    val state: String = "pending",
    val attempts: Int = 0,
    @SerialName("remote_refs") val refs: List<RemoteRef> = emptyList(),
    @SerialName("uncertain_uploads") val uncertain: List<JsonObject> = emptyList(),
    @SerialName("updated_at") val updated: String = timestamp(),
)

@Serializable
data class Manifest(
    @SerialName("transfer_id") val id: String,
    @SerialName("original_filename") val filename: String,
    @SerialName("size_bytes") val size: Long,
    @SerialName("chunk_size_bytes") val chunkSize: Long,
    @SerialName("chunk_count") val count: Int,
    val chunks: List<Chunk> = emptyList(),
    @SerialName("mime_hint") val mime: String = "application/octet-stream",
    @SerialName("whole_file_sha256") val sha: String? = null,
    val state: String = "created",
    @SerialName("created_at") val created: String = timestamp(),
    @SerialName("updated_at") val updated: String = timestamp(),
    @SerialName("schema_version") val version: String = "1.0",
) {
    val offline get() = chunks.any { chunk -> chunk.refs.any { it.provider == "mock" } }
}

object ManifestJson {
    private val hashes = Regex("[0-9a-fA-F]{64}")
    private val secretKeys = listOf("token", "secret", "password", "api_key", "apikey", "authorization", "webhook_url", "signed_url")
    private val secretValues = listOf("discord.com/api/webhooks/", "discordapp.com/api/webhooks/", "api.telegram.org/bot", "bearer ")
    private val transferStates = setOf("created", "uploading", "paused", "interrupted", "uploaded", "downloading", "verifying", "verified", "failed", "cancelled")
    private val chunkStates = setOf("pending", "in_flight", "uploaded", "failed", "downloaded", "verified")

    fun read(value: String): Manifest {
        val root = wire.parseToJsonElement(value).jsonObject
        require(root["schema_version"]?.jsonPrimitive?.content == "1.0") { "Unsupported manifest schema" }
        checkSecrets(root)
        return wire.decodeFromJsonElement<Manifest>(root).also(::validate)
    }

    fun write(manifest: Manifest): String {
        validate(manifest)
        val json = wire.encodeToJsonElement(manifest)
        checkSecrets(json)
        return json.toString()
    }

    fun validate(manifest: Manifest) {
        require(manifest.version == "1.0" && manifest.id.isNotBlank() && manifest.filename.isNotBlank())
        require(manifest.size >= 0 && manifest.chunkSize > 0 && manifest.state in transferStates)
        require(manifest.count.toLong() == chunkCount(manifest.size, manifest.chunkSize))
        require(manifest.sha == null || hashes.matches(manifest.sha))
        if (manifest.chunks.isEmpty()) return
        require(manifest.chunks.size == manifest.count)
        var offset = 0L
        manifest.chunks.sortedBy { it.id }.forEachIndexed { index, chunk ->
            require(chunk.id == index && chunk.offset == offset && chunk.state in chunkStates && chunk.attempts >= 0)
            require(chunk.size == minOf(manifest.chunkSize, manifest.size - offset))
            require(chunk.sha == null || hashes.matches(chunk.sha))
            offset += chunk.size
        }
        require(offset == manifest.size)
    }

    private fun checkSecrets(value: JsonElement) {
        when (value) {
            is JsonObject -> value.forEach { (key, child) ->
                require(secretKeys.none { it in key.lowercase(Locale.ROOT) }) { "Manifest contains credential fields" }
                checkSecrets(child)
            }
            is JsonArray -> value.forEach(::checkSecrets)
            is JsonPrimitive -> if (value.isString) {
                require(secretValues.none { it in value.content.lowercase(Locale.ROOT) }) { "Manifest contains credentials" }
            }
        }
    }
}

fun chunkCount(size: Long, part: Long): Long = size / part + if (size % part == 0L) 0 else 1
