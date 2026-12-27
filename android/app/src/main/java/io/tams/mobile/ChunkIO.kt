package io.tams.mobile

import java.io.File
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.security.MessageDigest

internal fun MessageDigest.hex(): String = digest().joinToString("") { "%02x".format(it.toInt() and 255) }
internal fun sha256(): MessageDigest = MessageDigest.getInstance("SHA-256")

class IntegrityException(message: String) : IOException(message)

object ChunkIO {
    fun split(
        input: InputStream,
        size: Long,
        partSize: Long,
        directory: File,
        progress: (Long, Int) -> Unit = { _, _ -> },
    ): Pair<List<Chunk>, String> {
        require(size >= 0 && partSize > 0)
        directory.mkdirs()
        val whole = sha256()
        val chunks = mutableListOf<Chunk>()
        var offset = 0L
        while (offset < size) {
            val length = minOf(partSize, size - offset)
            val part = sha256()
            val file = File(directory, chunks.size.toString())
            file.outputStream().use { copyExact(input, it, length, part, whole) }
            chunks += Chunk(chunks.size, offset, length, part.hex())
            offset += length
            progress(offset, chunks.size)
        }
        if (input.read() != -1) throw IntegrityException("The source size changed")
        return chunks to whole.hex()
    }

    fun verify(input: InputStream, size: Long, expected: String): Boolean {
        val digest = sha256()
        return try {
            copyExact(input, discard, size, digest)
            input.read() == -1 && digest.hex().equals(expected, ignoreCase = true)
        } catch (_: IOException) {
            false
        }
    }

    fun assemble(manifest: Manifest, directory: File, output: OutputStream) {
        val whole = sha256()
        val expected = manifest.sha ?: throw IntegrityException("Manifest has no whole-file SHA-256")
        if (manifest.chunks.size != manifest.count) throw IntegrityException("Incomplete manifest")
        manifest.chunks.sortedBy { it.id }.forEach { chunk ->
            val digest = sha256()
            File(directory, chunk.id.toString()).inputStream().use {
                copyExact(it, output, chunk.size, digest, whole)
                if (it.read() != -1 || !digest.hex().equals(chunk.sha, true)) {
                    throw IntegrityException("Chunk ${chunk.id + 1} failed SHA-256 verification")
                }
            }
        }
        if (!whole.hex().equals(expected, true)) throw IntegrityException("Whole-file SHA-256 mismatch")
    }

    fun receive(input: InputStream, file: File, chunk: Chunk) {
        val digest = sha256()
        file.outputStream().use { copyExact(input, it, chunk.size, digest) }
        if (input.read() != -1 || !digest.hex().equals(chunk.sha, true)) {
            file.delete()
            throw IntegrityException("Chunk ${chunk.id + 1} failed SHA-256 verification")
        }
    }

    private fun copyExact(input: InputStream, output: OutputStream, length: Long, vararg digests: MessageDigest) {
        var remaining = length
        val buffer = ByteArray(64 * 1024)
        while (remaining > 0) {
            if (Thread.currentThread().isInterrupted) throw java.io.InterruptedIOException()
            val read = input.read(buffer, 0, minOf(remaining, buffer.size.toLong()).toInt())
            if (read < 0) throw IntegrityException("File ended before the expected size")
            output.write(buffer, 0, read)
            digests.forEach { it.update(buffer, 0, read) }
            remaining -= read
        }
    }
}

private val discard = object : OutputStream() {
    override fun write(b: Int) = Unit
    override fun write(b: ByteArray, off: Int, len: Int) = Unit
}
