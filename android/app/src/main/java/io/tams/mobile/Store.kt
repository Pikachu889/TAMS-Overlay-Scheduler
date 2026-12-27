package io.tams.mobile

import android.app.Application
import android.content.Context
import android.database.Cursor
import android.net.Uri
import android.os.Build
import android.provider.OpenableColumns
import androidx.room.*
import androidx.work.*
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable
import java.io.File
import java.io.IOException
import java.util.UUID

@Entity
data class Settings(
    @PrimaryKey val id: Int = 0,
    val theme: String = "System",
    val scheduler: String = "TAMS",
    val chunkMiB: Int = 4,
    val relay: String = DEFAULT_RELAY,
)

@Entity
data class Catalog(
    @PrimaryKey val id: String,
    val manifest: String,
    val relay: String,
    val offline: Boolean,
    val localUri: String? = null,
    val favorite: Boolean = false,
    val added: Long = System.currentTimeMillis(),
)

@Entity(indices = [Index("batch"), Index("catalogId")])
data class Job(
    @PrimaryKey val id: String = UUID.randomUUID().toString(),
    val batch: String,
    val catalogId: String,
    val direction: String,
    val name: String,
    val size: Long,
    val totalChunks: Int,
    val relay: String,
    val offline: Boolean,
    val input: String,
    val options: String = "",
    val manifest: String? = null,
    val phase: String = "queued",
    val bytes: Long = 0,
    val chunks: Int = 0,
    val bytesPerSecond: Long = 0,
    val destination: String? = null,
    val error: String? = null,
    val run: String = UUID.randomUUID().toString(),
    val created: Long = System.currentTimeMillis(),
)

@Serializable
data class UploadPlan(
    val routes: List<Route>,
    val scheduler: String,
    val chunkSize: Long,
    val copies: Int,
    val diverse: Boolean,
    val mime: String,
)

data class PickedFile(val uri: Uri, val name: String, val size: Long?, val mime: String)
data class RouteStatus(val routes: List<Route>, val offline: Boolean, val message: String)

@Dao
interface TamsDao {
    @Query("SELECT * FROM Settings WHERE id = 0") fun settingsFlow(): Flow<Settings?>
    @Query("SELECT * FROM Settings WHERE id = 0") suspend fun settings(): Settings?
    @Upsert suspend fun save(settings: Settings)
    @Query("SELECT * FROM Catalog ORDER BY added DESC") fun catalogFlow(): Flow<List<Catalog>>
    @Query("SELECT * FROM Catalog WHERE id = :id") suspend fun catalog(id: String): Catalog?
    @Upsert suspend fun save(catalog: Catalog)
    @Query("UPDATE Catalog SET favorite = :favorite WHERE id = :id") suspend fun favorite(id: String, favorite: Boolean)
    @Query("SELECT * FROM Job ORDER BY created DESC") fun jobsFlow(): Flow<List<Job>>
    @Query("SELECT * FROM Job WHERE phase IN ('queued','running','verifying')") suspend fun active(): List<Job>
    @Query("SELECT * FROM Job WHERE id = :id") suspend fun job(id: String): Job?
    @Insert suspend fun insert(jobs: List<Job>)
    @Update suspend fun update(job: Job)
}

@Database(entities = [Settings::class, Catalog::class, Job::class], version = 1, exportSchema = false)
abstract class TamsDatabase : RoomDatabase() {
    abstract fun dao(): TamsDao
}

class TamsApplication : Application() {
    val store by lazy { Store(this) }
    override fun onCreate() {
        super.onCreate()
        store.scope.launch { store.recover() }
    }
}

class Store(val context: Context) {
    val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    val db = Room.databaseBuilder(context, TamsDatabase::class.java, "tams-mobile.db").build()
    val dao = db.dao()
    private val work by lazy { WorkManager.getInstance(context) }
    private val controls = Mutex()
    private val workspaces = Array(32) { Mutex() }
    val downloads = Downloads(context)
    val offlineChunks = OfflineChunks(File(context.filesDir, "offline"))

    fun relay(url: String) = Relay(url, Build.VERSION.RELEASE, Build.SUPPORTED_ABIS.firstOrNull() ?: "unknown")

    suspend fun routes(url: String): RouteStatus {
        return try {
            val response = relay(url).destinations()
            val routes = response.destinations.filter { it.configured && it.provider != "mock" }
                .map { it.copy(maxMiB = minOf(it.maxMiB, response.limits.maxSize / MIB)) }
            RouteStatus(routes, false, "${routes.size} configured live routes")
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            RouteStatus(listOf(mockRoute), true, "Relay unavailable. Using Offline Mock.")
        }
    }

    fun pick(uri: Uri): PickedFile {
        val resolver = context.contentResolver
        resolver.takePersistableUriPermission(uri, android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION)
        return resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)
            ?.use { cursor ->
                if (!cursor.moveToFirst()) null else PickedFile(
                    uri,
                    basename(cursor.string(OpenableColumns.DISPLAY_NAME) ?: "file"),
                    cursor.getColumnIndex(OpenableColumns.SIZE).takeIf { it >= 0 && !cursor.isNull(it) }?.let {
                        cursor.getLong(it).takeIf { value -> value >= 0 }
                    },
                    resolver.getType(uri) ?: "application/octet-stream",
                )
            } ?: PickedFile(uri, "file", null, resolver.getType(uri) ?: "application/octet-stream")
    }

    private fun Cursor.string(name: String): String? = getColumnIndex(name).takeIf { it >= 0 }?.let(::getString)

    suspend fun upload(files: List<PickedFile>, status: RouteStatus, plan: UploadPlan, base: String) = controls.withLock {
        val batch = UUID.randomUUID().toString()
        val jobs = files.map { file ->
            val id = UUID.randomUUID().toString()
            val size = file.size ?: -1L
            val count = if (size >= 0) chunkCount(size, plan.chunkSize) else 0
            require(count <= Int.MAX_VALUE) { "File has too many chunks" }
            Job(id, batch, id, "Upload", file.name, size, count.toInt(), relayUrl(base), status.offline,
                file.uri.toString(), wire.encodeToString(plan.copy(mime = file.mime)))
        }
        dao.insert(jobs)
        jobs.forEach(::enqueue)
    }

    suspend fun download(item: Catalog) = controls.withLock {
        if (dao.active().any { it.direction == "Download" && it.catalogId == item.id }) return@withLock
        val manifest = ManifestJson.read(item.manifest)
        val job = Job(batch = UUID.randomUUID().toString(), catalogId = item.id,
            direction = "Download", name = manifest.filename, size = manifest.size,
            totalChunks = manifest.count, relay = item.relay, offline = item.offline, input = "",
            manifest = item.manifest)
        dao.insert(listOf(job))
        enqueue(job)
    }

    suspend fun command(id: String, action: String) = controls.withLock {
        var stopped: String? = null
        val next = db.withTransaction {
            val job = dao.job(id) ?: return@withTransaction null
            val updated = when (action) {
                "Pause" -> if (job.phase in activePhases) job.copy(phase = "paused") else null
                "Cancel" -> if (job.phase in activePhases || job.phase in resumablePhases) job.copy(phase = "cancelled") else null
                "Resume", "Retry" -> if (job.phase in resumablePhases) {
                    job.copy(phase = "queued", run = UUID.randomUUID().toString(), error = null, bytesPerSecond = 0)
                } else null
                else -> null
            } ?: return@withTransaction null
            if (updated.phase != "queued") stopped = job.run
            dao.update(updated.copy(bytesPerSecond = 0))
            updated
        }
        stopped?.let { withContext(Dispatchers.IO) { work.cancelWorkById(UUID.fromString(it)).result.get() } }
        if (next?.phase == "queued") enqueue(next)
    }

    suspend fun recover() = controls.withLock {
        dao.active().forEach { job ->
            val info = work.getWorkInfoById(UUID.fromString(job.run)).get()
            when {
                info == null && job.phase == "queued" -> enqueue(job)
                info == null || info.state.isFinished -> update(job) { it.copy(phase = "interrupted", bytesPerSecond = 0) }
            }
        }
    }

    private fun enqueue(job: Job) {
        val req = OneTimeWorkRequestBuilder<TransferWorker>().setId(UUID.fromString(job.run))
            .setInputData(workDataOf("job" to job.id)).addTag("transfer-${job.id}").build()
        work.enqueueUniqueWork("transfer-${job.id}", ExistingWorkPolicy.REPLACE, req)
    }

    suspend fun update(job: Job, edit: (Job) -> Job): Job = db.withTransaction {
        val latest = current(job)
        edit(latest).also { dao.update(it) }
    }

    suspend fun current(job: Job): Job {
        val latest = dao.job(job.id)
        if (latest == null || latest.run != job.run || latest.phase !in activePhases) {
            throw CancellationException("Transfer stopped")
        }
        return latest
    }

    suspend fun complete(job: Job, manifest: Manifest? = null, local: String? = null) = db.withTransaction {
        val latest = current(job)
        if (manifest != null) {
            val json = ManifestJson.write(manifest)
            val existing = dao.catalog(job.catalogId)
            dao.save(existing?.copy(manifest = json, localUri = local ?: existing.localUri)
                ?: Catalog(job.catalogId, json, job.relay, job.offline, localUri = local))
        }
        dao.update(latest.copy(phase = "complete", bytes = latest.size, chunks = latest.totalChunks, bytesPerSecond = 0))
    }

    suspend fun importManifest(uri: Uri, base: String) = withContext(Dispatchers.IO) {
        val raw = requireNotNull(context.contentResolver.openInputStream(uri)).use {
            val output = java.io.ByteArrayOutputStream()
            val buffer = ByteArray(32 * 1024)
            var read = it.read(buffer)
            while (read > 0) {
                require(output.size() + read <= 32 * 1024 * 1024) { "Manifest exceeds 32 MiB" }
                output.write(buffer, 0, read)
                read = it.read(buffer)
            }
            output.toString(Charsets.UTF_8.name())
        }
        val manifest = ManifestJson.read(raw)
        val existing = dao.catalog(manifest.id)
        require(existing == null || dao.active().none { it.catalogId == manifest.id }) { "This file has an active transfer" }
        dao.save(Catalog(manifest.id, ManifestJson.write(manifest), relayUrl(base), manifest.offline || existing?.offline == true,
            favorite = existing?.favorite ?: false))
    }

    fun parts(job: Job) = File(context.filesDir, "transfers/${job.id}")
    fun workspace(id: String): Mutex = workspaces[(id.hashCode() and Int.MAX_VALUE) % workspaces.size]
    companion object {
        val activePhases = setOf("queued", "running", "verifying")
        val resumablePhases = setOf("paused", "interrupted", "failed", "cancelled")
    }
}
