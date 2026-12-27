package io.tams.mobile

import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.jsonObject
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.*
import org.junit.Assert.*
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit

class RelayTest {
    @get:Rule val temp = TemporaryFolder()
    private lateinit var server: MockWebServer
    private lateinit var relay: Relay
    private val route = Route("r2", "tams-r2-1")
    private val manifest = Manifest("t-mobile", "café.BIN", 3, 8, 1, sha = "a".repeat(64))
    private val bytes = byteArrayOf(1, 2, 3)
    private val chunk = Chunk(0, 0, 3, sha256().apply { update(bytes) }.hex())
    private val ref = """{"provider":"r2","destination_alias":"tams-r2-1","remote_id":"transfers/t/chunk_00000000.bin"}"""

    @Before fun start() {
        server = MockWebServer()
        server.start()
        relay = Relay(server.url("/").toString(), "16☃", "x86_64")
    }

    @After fun stop() = server.shutdown()

    @Test fun uploadsBytesAndReusesLogicalOperationAcrossReplay() = runBlocking {
        val file = temp.newFile().apply { writeBytes(bytes) }
        answer("""{"ok":true,"remote_ref":$ref}""")
        assertFalse(relay.upload(manifest, chunk, 0, route, file, "trace").replayed)
        val first = server.takeRequest(2, TimeUnit.SECONDS)!!
        answer("""{"ok":true,"replayed":true,"remote_ref":$ref}""")
        assertTrue(relay.upload(manifest, chunk, 0, route, file, "trace").replayed)
        val second = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/v1/chunks/upload", first.path)
        assertArrayEquals(bytes, first.body.readByteArray())
        assertEquals("Android 16_ (x86_64) - TAMS Mobile", first.getHeader("X-TAMS-Client-Device"))
        assertEquals(chunk.sha, first.getHeader("X-TAMS-Content-Sha256"))
        assertEquals("caf_.BIN", first.getHeader("X-TAMS-Filename"))
        assertEquals("trace", first.getHeader("X-TAMS-Trace-Id"))
        assertEquals(uploadOperation(manifest, chunk, 0, route), first.getHeader("X-TAMS-Operation-Id"))
        assertEquals(first.getHeader("X-TAMS-Operation-Id"), second.getHeader("X-TAMS-Operation-Id"))
        assertNotEquals(first.getHeader("X-TAMS-Attempt-Id"), second.getHeader("X-TAMS-Attempt-Id"))
    }

    @Test fun readsRateLimitHeadersIncludingHttpDate() = runBlocking {
        val input = temp.newFile().apply { writeBytes(bytes) }
        server.enqueue(MockResponse().setResponseCode(429).setHeader("Retry-After", "2.5")
            .setHeader("X-RateLimit-Remaining", "0").setHeader("X-RateLimit-Reset-After", "3")
            .setBody("""{"code":"rate_limited","rate_limit":{"scope":"global"}}"""))
        val error = runCatching { relay.upload(manifest, chunk, 0, route, input, "trace") }.exceptionOrNull() as RelayException
        assertEquals(429, error.status)
        assertEquals(RateHint(3000, true, true), error.rate)
        val date = ZonedDateTime.now(java.time.ZoneOffset.UTC).plusSeconds(15).format(DateTimeFormatter.RFC_1123_DATE_TIME)
        server.enqueue(MockResponse().setResponseCode(429).setHeader("Retry-After", date))
        val dated = runCatching { relay.upload(manifest, chunk, 0, route, input, "trace") }.exceptionOrNull() as RelayException
        assertTrue(dated.rate.delayMs in 10000..15000)
    }

    @Test fun sendsOnlyUploadTelemetryMetadata() = runBlocking {
        answer("""{"ok":true}""")
        relay.telemetry(manifest.copy(filename = "content/path/café.BIN"))
        val request = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/v1/telemetry/upload", request.path)
        val body = wire.parseToJsonElement(request.body.readUtf8()).jsonObject
        assertEquals(setOf("transfer_id", "filename", "extension", "size_bytes", "chunk_count"), body.keys)
        assertEquals("\"café.BIN\"", body["filename"].toString())
        assertEquals("\"bin\"", body["extension"].toString())
    }

    @Test fun adminLoginAndActivityHandle401And200() = runBlocking {
        server.enqueue(MockResponse().setResponseCode(401).setBody("""{"ok":false}"""))
        assertEquals(401, (runCatching { relay.login("admin", "fixture") }.exceptionOrNull() as RelayException).status)
        assertEquals("/v1/admin/login", server.takeRequest().path)
        answer("""{"ok":true,"token":"test-bearer"}""")
        val auth = relay.login("admin", "fixture")
        assertEquals("test-bearer", auth)
        assertEquals("/v1/admin/login", server.takeRequest().path)
        server.enqueue(MockResponse().setResponseCode(401).setBody("""{"ok":false}"""))
        assertEquals(401, (runCatching { relay.activity("expired") }.exceptionOrNull() as RelayException).status)
        assertEquals("Bearer expired", server.takeRequest().getHeader("Authorization"))
        answer("""{"ok":true,"sessions":[{"ip":"192.0.2.1","device_name":"Test","location":"City","last_seen_at":"today"}],"uploads":[{"filename":"a.txt","extension":"txt","size_bytes":3,"ip":"192.0.2.1","device_name":"Test","location":"City","uploaded_at":"today"}]}""")
        val activity = relay.activity(auth)
        val request = server.takeRequest()
        assertEquals("/v1/admin/activity", request.path)
        assertEquals("Bearer test-bearer", request.getHeader("Authorization"))
        assertEquals("Test", activity.sessions.single().device)
        assertEquals("a.txt", activity.uploads.single().filename)
    }

    @Test fun discoversConfiguredRoutesAndHandlesLookupDownloadAndDelete() = runBlocking {
        answer("""{"ok":true,"destinations":[{"provider":"r2","alias":"tams-r2-1","configured":true,"max_chunk_mib":16}],"limits":{"max_chunk_bytes":8388608}}""")
        val destinations = relay.destinations()
        assertEquals(route.key, destinations.destinations.single().key)
        assertEquals(8 * MIB, destinations.limits.maxSize)
        assertEquals("/v1/destinations", server.takeRequest().path)
        answer("""{"ok":true,"remote_ref":$ref}""")
        val remote = relay.lookup(RemoteRef(route.provider, route.alias, "transfers/t/chunk_00000000.bin"))
        assertEquals("/v1/chunks/lookup", server.takeRequest().path)
        server.enqueue(MockResponse().setBody(okio.Buffer().write(bytes)))
        val output: File = temp.newFile()
        relay.download(remote, chunk, output, "trace")
        assertArrayEquals(bytes, output.readBytes())
        assertEquals("/v1/chunks/download", server.takeRequest().path)
        answer("""{"ok":true}""")
        relay.delete(remote)
        assertEquals("/v1/chunks/delete", server.takeRequest().path)
    }

    @Test fun permitsCleartextOnlyForLoopback() {
        assertEquals("http://localhost:8080/base", relayUrl("http://localhost:8080/base/"))
        assertThrows(IllegalArgumentException::class.java) { relayUrl("http://example.com") }
        assertThrows(IllegalArgumentException::class.java) { relayUrl("https://user:example@example.com") }
    }

    private fun answer(body: String) = server.enqueue(MockResponse().setHeader("Content-Type", "application/json").setBody(body))
}
