package io.tams.mobile

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import androidx.core.app.NotificationCompat
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import kotlinx.coroutines.*
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.json.*
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger

class TransferWorker(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    private val store = (context.applicationContext as TamsApplication).store
    private val trace = UUID.randomUUID().toString()

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val key = inputData.getString("job") ?: return@withContext Result.failure()
        val job = store.dao.job(key) ?: return@withContext Result.failure()
        if (job.run != id.toString() || job.phase !in Store.activePhases) return@withContext Result.success()
        try {
            store.workspace(job.id).withLock {
                fileSlots.withPermit {
                    val running = store.update(job) { it.copy(phase = "running", bytesPerSecond = 0) }
                    setForeground(notification(running))
                    val folder = store.parts(job).apply { mkdirs() }
                    if (job.direction == "Upload") upload(running, folder) else download(running, folder)
                    folder.deleteRecursively()
                }
            }
            Result.success()
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            store.update(job) {
                it.copy(phase = "failed", bytesPerSecond = 0,
                    error = when (e) {
                        is RelayException, is IntegrityException, is IllegalArgumentException -> e.message
                        is SecurityException -> "Android denied access to the selected file or Downloads"
                        is IOException -> "Transfer could not read or write data. Check the file, storage and relay."
                        else -> "Transfer could not finish. Retry from Transfers."
                    })
            }
            Result.failure()
        }
    }

    private suspend fun upload(job: Job, folder: File) {
        val plan = wire.decodeFromString<UploadPlan>(job.options)
        val progress = Progress(job)
        val preparation = if (job.manifest != null) ManifestJson.read(job.manifest) else {
            val source = Uri.parse(job.input)
            val snapshot = File(folder, "source")
            val resolver = applicationContext.contentResolver
            val size = if (job.size >= 0) job.size else runInterruptible {
                val input = resolver.openInputStream(source) ?: throw IOException("Missing source")
                snapshot.outputStream().use { target -> input.use { it.copyTo(target) } }
            }
            val count = chunkCount(size, plan.chunkSize)
            require(count <= Int.MAX_VALUE) { "File has too many chunks" }
            val (parts, sha) = runInterruptible {
                val input = if (job.size >= 0) resolver.openInputStream(source) else snapshot.inputStream()
                requireNotNull(input) { "Cannot open source file" }
                input.use { ChunkIO.split(it, size, plan.chunkSize, folder) }
            }
            snapshot.delete()
            Manifest(job.catalogId, job.name, size, plan.chunkSize, count.toInt(), parts, plan.mime, sha, "uploading")
                .also { manifest ->
                    store.update(job) { it.copy(size = size, totalChunks = count.toInt(), manifest = ManifestJson.write(manifest)) }
                }
        }
        require(plan.routes.isNotEmpty()) { "No eligible destinations" }
        val scheduler = Scheduler(plan.routes, plan.scheduler == "RR")
        val relay = if (job.offline) null else store.relay(job.relay)

        suspend fun checkpoint(record: Chunk) {
            val updated = store.update(job) { latest ->
                val manifest = ManifestJson.read(requireNotNull(latest.manifest))
                val chunks = manifest.chunks.toMutableList().apply { set(record.id, record) }
                val complete = chunks.filter { it.refs.size >= plan.copies }
                latest.copy(manifest = ManifestJson.write(manifest.copy(chunks = chunks, updated = timestamp())),
                    bytes = complete.sumOf { it.size }, chunks = complete.size)
            }
            progress.show(updated)
        }

        parallel(preparation.chunks.filter { it.refs.size < plan.copies }) { initial ->
            var record = initial
            val staged = File(folder, record.id.toString())
            require(runInterruptible { staged.inputStream().use { ChunkIO.verify(it, record.size, requireNotNull(record.sha)) } }) {
                "A staged chunk changed. Add the original file again."
            }
            repeat(plan.copies - record.refs.size) {
                val candidates = placementRoutes(plan.routes, record.refs, record.size, plan.diverse)
                require(candidates.isNotEmpty()) { "The selected routes cannot meet the replication plan" }
                val replica = record.refs.size
                val hints = record.uncertain.lastOrNull()
                var pin = hints?.get("destination")?.jsonPrimitive?.contentOrNull?.takeIf { key -> candidates.any { it.key == key } }
                val excluded = mutableSetOf<String>()
                var last: Exception? = null
                for (attempt in 0 until MAX_ATTEMPTS) {
                    store.current(job)
                    val allowed = if (pin != null) setOf(requireNotNull(pin)) else
                        candidates.map { it.key }.filterNot { it in excluded }.toSet()
                    if (allowed.isEmpty()) break
                    val lease = scheduler.acquire(record.size, allowed)
                    var success: Boolean? = null
                    var hint = RateHint()
                    var replayed = false
                    try {
                        val operation = uploadOperation(preparation, record, replica, lease.route)
                        val pending = buildJsonObject {
                            put("operation_id", operation)
                            put("destination", lease.route.key)
                            put("replica_index", replica)
                        }
                        record = record.copy(attempts = record.attempts + 1, state = "in_flight", uncertain = listOf(pending))
                        checkpoint(record)
                        val result = if (relay == null) runInterruptible { store.offlineChunks.upload(staged, record, operation) }
                            else relay.upload(preparation, record, replica, lease.route, staged, trace)
                        replayed = result.replayed
                        hint = result.rate
                        require(result.ref.route.key == lease.route.key &&
                            (result.ref.sha == null || result.ref.sha.equals(record.sha, true)) &&
                            (result.ref.size == null || result.ref.size == record.size)) { "Relay returned an invalid chunk reference" }
                        success = true
                        record = record.copy(refs = record.refs + result.ref, state = "uploaded", uncertain = emptyList(), updated = timestamp())
                        checkpoint(record)
                        last = null
                        break
                    } catch (e: RelayException) {
                        success = false
                        hint = e.rate
                        last = e
                        when {
                            e.status == 429 || e.status == 425 -> pin = null
                            e.status == 408 || e.status >= 500 -> pin = lease.route.key
                            e.status == 404 || e.status == 413 -> { excluded += lease.route.key; pin = null }
                            e.status == 409 && e.code == "operation_in_progress" -> pin = lease.route.key
                            else -> throw e
                        }
                        if (pin == null) {
                            record = record.copy(uncertain = emptyList())
                            checkpoint(record)
                        }
                    } catch (e: IOException) {
                        success = false
                        pin = lease.route.key
                        last = e
                    } finally {
                        scheduler.finish(lease, success, hint, replayed)
                    }
                    if (!hint.exhausted) delay(200L shl attempt)
                }
                last?.let { throw it }
                require(record.refs.size == replica + 1) { "Chunk placement failed" }
            }
        }

        val uploaded = ManifestJson.read(requireNotNull(store.current(job).manifest))
            .copy(state = "uploaded", updated = timestamp())
        store.complete(job, uploaded)
        if (!job.offline) {
            val report = OneTimeWorkRequestBuilder<TelemetryWorker>()
                .setInputData(workDataOf("catalog" to job.catalogId)).build()
            WorkManager.getInstance(applicationContext).enqueue(report)
        }
    }

    private suspend fun download(job: Job, folder: File) {
        val manifest = ManifestJson.read(requireNotNull(job.manifest))
        require(manifest.sha != null && manifest.chunks.size == manifest.count) { "Manifest lacks complete integrity information" }
        val catalog = requireNotNull(store.dao.catalog(job.catalogId))
        val downloads = store.downloads
        if (runInterruptible { downloads.valid(catalog.localUri, manifest) }) {
            store.complete(job, manifest.copy(state = "verified", updated = timestamp()), catalog.localUri)
            return
        }
        if (runInterruptible { downloads.valid(job.destination, manifest) }) {
            val existing = requireNotNull(job.destination)
            downloads.publishExisting(existing)
            store.complete(job, manifest.copy(state = "verified", updated = timestamp()), existing)
            return
        }
        downloads.discardPending(job.destination)

        val selector = Scheduler(manifest.chunks.flatMap { it.refs.map(RemoteRef::route) })
        val progress = Progress(job)
        store.update(job) { it.copy(bytes = 0, chunks = 0, destination = null) }
        val relay = store.relay(job.relay)

        parallel(manifest.chunks) { chunk ->
            require(chunk.sha != null && chunk.refs.isNotEmpty()) { "Chunk ${chunk.id + 1} lacks a hash or remote reference" }
            val output = File(folder, chunk.id.toString())
            val cached = output.isFile && runInterruptible { output.inputStream().use { ChunkIO.verify(it, chunk.size, chunk.sha) } }
            if (!cached) {
                val refs = chunk.refs.groupBy { it.route.key }.mapValues { it.value.distinct() }
                val exhausted = mutableSetOf<String>()
                val failures = mutableMapOf<RemoteRef, Int>()
                val attempts = maxOf(chunk.refs.size, MAX_ATTEMPTS)
                var last: IOException? = null
                for (attempt in 0 until attempts) {
                    val remaining = refs.keys - exhausted
                    if (remaining.isEmpty()) break
                    store.current(job)
                    val lease = selector.acquire(chunk.size, remaining)
                    val candidates = refs.getValue(lease.route.key)
                    val ref = candidates.minBy { failures[it] ?: 0 }
                    var ok: Boolean? = null
                    var hint = RateHint()
                    val pending = File.createTempFile("chunk-${chunk.id}-", ".part", folder)
                    try {
                        if (ref.provider == "mock") runInterruptible {
                            store.offlineChunks.download(ref, chunk, pending)
                        } else {
                            hint = relay.download(ref, chunk, pending, trace)
                        }
                        Files.move(pending.toPath(), output.toPath(), StandardCopyOption.REPLACE_EXISTING)
                        ok = true
                        last = null
                        break
                    } catch (e: IOException) {
                        last = e
                        ok = false
                        if (e is RelayException) hint = e.rate
                        val count = (failures[ref] ?: 0) + 1
                        failures[ref] = if (e is IntegrityException || e is RelayException && e.status in setOf(400, 401, 403, 404)) 2 else count
                        if (candidates.all { (failures[it] ?: 0) >= 2 }) exhausted += lease.route.key
                    } finally {
                        pending.delete()
                        selector.finish(lease, ok, hint)
                    }
                }
                last?.let { throw it }
            }
            progress.show(store.update(job) { it.copy(bytes = it.bytes + chunk.size, chunks = it.chunks + 1) })
        }

        val verifying = store.update(job) { it.copy(phase = "verifying") }
        progress.show(verifying)
        val assembled = File(folder, "assembled")
        runInterruptible { assembled.outputStream().use { ChunkIO.assemble(manifest, folder, it) } }
        val location = downloads.save(assembled, manifest, record = { uri ->
            store.update(job) { it.copy(destination = uri) }
        }, beforePublish = { store.current(job) })
        store.complete(job, manifest.copy(state = "verified", updated = timestamp()), location)
    }

    private suspend fun <T> parallel(items: List<T>, action: suspend (T) -> Unit) = coroutineScope {
        val index = AtomicInteger()
        List(minOf(3, items.size)) {
            launch {
                while (true) {
                    val next = index.getAndIncrement()
                    if (next >= items.size) break
                    action(items[next])
                }
            }
        }.joinAll()
    }

    private inner class Progress(private val job: Job) {
        private val start = SystemClock.elapsedRealtime()
        private var initial: Long? = null
        private var last = 0L
        private val lock = kotlinx.coroutines.sync.Mutex()
        suspend fun show(snapshot: Job) = lock.withLock {
            val now = SystemClock.elapsedRealtime()
            val base = initial ?: snapshot.bytes.also { initial = it }
            if (now - last < 500 && snapshot.chunks < snapshot.totalChunks) return@withLock
            last = now
            val updated = store.update(job) { it.copy(bytesPerSecond = ((it.bytes - base) * 1000L /
                (now - start).coerceAtLeast(1)).coerceAtLeast(0)) }
            setForeground(notification(updated))
        }
    }

    private fun notification(job: Job): ForegroundInfo {
        val manager = applicationContext.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel("transfers", "TAMS transfers", NotificationManager.IMPORTANCE_LOW))
        val open = PendingIntent.getActivity(applicationContext, 0, Intent(applicationContext, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val notification = NotificationCompat.Builder(applicationContext, "transfers")
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle("${job.direction} • ${basename(job.name)}")
            .setContentText(if (job.phase == "verifying") "Verifying SHA-256" else "${job.chunks} of ${job.totalChunks} chunks")
            .setContentIntent(open).setOnlyAlertOnce(true).setOngoing(true)
            .setProgress(job.totalChunks, job.chunks, job.totalChunks == 0).build()
        val notificationId = (job.id.hashCode() and Int.MAX_VALUE).coerceAtLeast(1)
        return if (Build.VERSION.SDK_INT >= 29) {
            ForegroundInfo(notificationId, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else ForegroundInfo(notificationId, notification)
    }

    companion object {
        private const val MAX_ATTEMPTS = 5
        private val fileSlots = Semaphore(2)
    }
}

class TelemetryWorker(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    override suspend fun doWork(): Result {
        val store = (applicationContext as TamsApplication).store
        val item = inputData.getString("catalog")?.let { store.dao.catalog(it) } ?: return Result.success()
        if (!item.offline) {
            try {
                store.relay(item.relay).telemetry(ManifestJson.read(item.manifest))
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                // Reporting never affects a transfer.
            }
        }
        return Result.success()
    }
}
