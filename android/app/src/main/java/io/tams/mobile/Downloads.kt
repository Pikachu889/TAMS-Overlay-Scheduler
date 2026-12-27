package io.tams.mobile

import android.Manifest.permission.WRITE_EXTERNAL_STORAGE
import android.content.ContentValues
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import androidx.core.content.FileProvider
import kotlinx.coroutines.runInterruptible
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.util.UUID

class Downloads(private val context: Context) {
    private val resolver get() = context.contentResolver

    fun valid(value: String?, manifest: Manifest): Boolean {
        val expected = manifest.sha ?: return false
        return try {
            value?.let { resolver.openInputStream(Uri.parse(it))?.use { source ->
                ChunkIO.verify(source, manifest.size, expected)
            } } == true
        } catch (_: IOException) {
            false
        } catch (_: SecurityException) {
            false
        }
    }

    fun publishExisting(value: String) {
        if (Build.VERSION.SDK_INT >= 29) {
            resolver.update(Uri.parse(value), ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
        }
    }

    suspend fun save(
        file: File,
        manifest: Manifest,
        record: suspend (String) -> Unit,
        beforePublish: suspend () -> Unit,
    ): String {
        val name = basename(manifest.filename)
        if (Build.VERSION.SDK_INT >= 29) {
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, manifest.mime)
                put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }) ?: throw IOException("Could not create a Downloads entry")
            try {
                record(uri.toString())
                val output = resolver.openOutputStream(uri, "w") ?: throw IOException("Could not write to Downloads")
                runInterruptible { output.use { target -> file.inputStream().use { it.copyTo(target) } } }
                beforePublish()
                publishExisting(uri.toString())
                return uri.toString()
            } catch (e: Exception) {
                resolver.delete(uri, null, null)
                throw e
            }
        }

        if (context.checkSelfPermission(WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
            throw IOException("Allow storage access to save to Downloads")
        }
        @Suppress("DEPRECATION")
        val directory = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
        if (!directory.isDirectory && !directory.mkdirs()) throw IOException("Cannot open Downloads")
        val extension = name.substringAfterLast('.', "").takeIf { name.lastIndexOf('.') > 0 }
        val candidate = File(directory, name).takeUnless(File::exists) ?: File(
            directory, name.removeSuffix(extension?.let { ".$it" }.orEmpty()) +
                " (${UUID.randomUUID().toString().take(8)})" + (extension?.let { ".$it" } ?: ""),
        )
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.downloads", candidate)
        val temp = File.createTempFile(".tams-", ".part", directory)
        try {
            record(uri.toString())
            runInterruptible { file.copyTo(temp, overwrite = true) }
            beforePublish()
            Files.move(temp.toPath(), candidate.toPath())
            return uri.toString()
        } finally {
            temp.delete()
        }
    }

    fun discardPending(value: String?) {
        if (Build.VERSION.SDK_INT < 29 || value == null) return
        val uri = Uri.parse(value)
        runCatching {
            resolver.delete(uri, "${MediaStore.MediaColumns.IS_PENDING} = 1", null)
        }
    }
}
