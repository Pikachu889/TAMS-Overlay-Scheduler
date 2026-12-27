package io.tams.mobile

import java.io.File
import java.nio.file.Files
import java.nio.file.StandardCopyOption

class OfflineChunks(private val directory: File) {
    fun upload(file: File, chunk: Chunk, operation: String): Placement {
        val ref = RemoteRef("mock", mockRoute.alias, operation.removePrefix("op-"), chunk.size, chunk.sha,
            metadata = mapOf("operation_id" to operation, "local_only" to "true"))
        val target = path(ref)
        directory.mkdirs()
        if (target.isFile && target.inputStream().use { ChunkIO.verify(it, chunk.size, requireNotNull(chunk.sha)) }) {
            return Placement(ref, true, RateHint())
        }
        val temp = File.createTempFile("mock-", ".part", directory)
        try {
            Files.copy(file.toPath(), temp.toPath(), StandardCopyOption.REPLACE_EXISTING)
            Files.move(temp.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE)
        } finally {
            temp.delete()
        }
        return Placement(ref, false, RateHint())
    }

    fun download(ref: RemoteRef, chunk: Chunk, output: File) {
        path(ref).inputStream().use { ChunkIO.receive(it, output, chunk) }
    }

    private fun path(ref: RemoteRef): File {
        require(ref.provider == "mock" && ref.alias == mockRoute.alias && ref.id.matches(Regex("[0-9a-f]{32}"))) {
            "Invalid local mock reference"
        }
        return File(directory, ref.id)
    }
}
