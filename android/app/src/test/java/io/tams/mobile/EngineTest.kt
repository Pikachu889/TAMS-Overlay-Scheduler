package io.tams.mobile

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayOutputStream
import java.io.File

class EngineTest {
    @get:Rule val temp = TemporaryFolder()

    @Test fun streamsChunksAndReassemblesWithBothDigestLevels() {
        val payload = ByteArray(160_005) { (it % 251).toByte() }
        val folder = temp.newFolder()
        val (chunks, digest) = ChunkIO.split(payload.inputStream(), payload.size.toLong(), 72_000, folder)
        assertEquals(listOf(0L, 72_000L, 144_000L), chunks.map { it.offset })
        assertEquals(listOf(72_000L, 72_000L, 16_005L), chunks.map { it.size })
        val manifest = Manifest("transfer", "demo.dat", payload.size.toLong(), 72_000, 3, chunks, sha = digest)
        val output = ByteArrayOutputStream()
        ChunkIO.assemble(manifest, folder, output)
        assertArrayEquals(payload, output.toByteArray())
        assertTrue(ChunkIO.verify(payload.inputStream(), payload.size.toLong(), digest))
        assertThrows(IntegrityException::class.java) {
            ChunkIO.assemble(manifest.copy(sha = "0".repeat(64)), folder, ByteArrayOutputStream())
        }
    }

    @Test fun rejectsCorruptChunkAndSourceSizeChanges() {
        val folder = temp.newFolder()
        val (chunks, digest) = ChunkIO.split(byteArrayOf(1, 2, 3).inputStream(), 3, 2, folder)
        File(folder, "1").writeBytes(byteArrayOf(9))
        val file = Manifest("file", "x", 3, 2, 2, chunks, sha = digest)
        assertThrows(IntegrityException::class.java) { ChunkIO.assemble(file, folder, ByteArrayOutputStream()) }
        assertThrows(IntegrityException::class.java) {
            ChunkIO.receive(byteArrayOf(1).inputStream(), File(folder, "network"), chunks.first())
        }
        assertThrows(IntegrityException::class.java) { ChunkIO.split(byteArrayOf(1).inputStream(), 0, 2, folder) }
    }

    @Test fun handlesEmptyFile() {
        val folder = temp.newFolder()
        val (chunks, digest) = ChunkIO.split(byteArrayOf().inputStream(), 0, 2, folder)
        val output = ByteArrayOutputStream()
        ChunkIO.assemble(Manifest("empty", "empty.txt", 0, 2, 0, chunks, sha = digest), folder, output)
        assertEquals(0, output.size())
    }

    @Test fun offlinePlacementReplaysAndReadsWithoutNetwork() {
        val bytes = byteArrayOf(1, 2, 3)
        val folder = temp.newFolder()
        val (parts, digest) = ChunkIO.split(bytes.inputStream(), bytes.size.toLong(), 4, folder)
        val manifest = Manifest("offline", "sample", 3, 4, 1, parts, sha = digest)
        val chunk = parts.single()
        val offline = OfflineChunks(temp.newFolder())
        val operation = uploadOperation(manifest, chunk, 0, mockRoute)
        val ref = offline.upload(File(folder, "0"), chunk, operation).ref
        assertTrue(offline.upload(File(folder, "0"), chunk, operation).replayed)
        val output = temp.newFile()
        offline.download(ref, chunk, output)
        assertArrayEquals(bytes, output.readBytes())
    }

    @Test fun roundTripsPythonFixtureAndMatchesPythonOperationId() {
        val raw = requireNotNull(javaClass.getResource("/windows-manifest.json")).readText()
        val manifest = ManifestJson.read(raw)
        assertEquals("1.0", manifest.version)
        assertEquals("café.bin", manifest.filename)
        assertEquals(listOf("discord", "r2"), manifest.chunks.first().refs.map { it.provider })
        assertEquals(manifest, ManifestJson.read(ManifestJson.write(manifest)))
        val expected = requireNotNull(javaClass.getResource("/windows-operation-id.txt")).readText().trim()
        assertEquals(expected, uploadOperation(manifest, manifest.chunks.first(), 0, manifest.chunks.first().refs.first().route))
        assertThrows(IllegalArgumentException::class.java) {
            ManifestJson.read(raw.replaceFirst("{", "{\"api_key\":\"fixture\","))
        }
    }

    @Test fun schedulerLearnsFastRoutesAndAccountsForInflight() {
        var now = 0L
        val slow = Route("discord", "a")
        val fast = Route("telegram", "b")
        val scheduler = Scheduler(listOf(slow, fast), clock = { now })
        repeat(4) {
            val a = requireNotNull(scheduler.select(MIB, setOf(slow.key)).lease)
            now += 900
            scheduler.finish(a, true)
            val b = requireNotNull(scheduler.select(MIB, setOf(fast.key)).lease)
            now += 50
            scheduler.finish(b, true)
        }
        val keys = setOf(slow.key, fast.key)
        assertEquals(fast, scheduler.select(MIB, keys).lease?.route)
        val balanced = Scheduler(listOf(slow, fast), clock = { now })
        assertEquals(slow, balanced.select(MIB, keys).lease?.route)
        assertEquals(fast, balanced.select(MIB, keys).lease?.route)
    }

    @Test fun cooldownReroutesAndDiversePlacementExcludesSameProvider() {
        var now = 10L
        val first = Route("discord", "a")
        val second = Route("discord", "b")
        val third = Route("r2", "c")
        val routes = listOf(first, second, third)
        val scheduler = Scheduler(routes, roundRobin = true, clock = { now })
        val allowed = routes.map { it.key }.toSet()
        val blocked = requireNotNull(scheduler.select(MIB, allowed).lease)
        scheduler.finish(blocked, false, RateHint(3000, exhausted = true))
        assertEquals(second, scheduler.select(MIB, allowed).lease?.route)
        assertEquals(3000L, scheduler.select(MIB, setOf(first.key)).waitMs)
        now += 3000
        assertEquals(first, scheduler.select(MIB, setOf(first.key)).lease?.route)
        assertEquals(listOf(third), placementRoutes(routes, listOf(RemoteRef(first.provider, first.alias, "id")), MIB, true))
    }
}
