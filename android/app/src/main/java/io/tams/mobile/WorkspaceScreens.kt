package io.tams.mobile

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun Transfers(jobs: List<Job>, command: (Job, String) -> Unit) {
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item { Heading("Transfers") }
        if (jobs.isEmpty()) item { Text("Queued uploads and downloads appear here.") }
        jobs.groupBy { it.batch }.forEach { (batch, group) ->
            item(key = batch) {
                Panel {
                    val complete = group.count { it.phase == "complete" }
                    Subheading(if (group.size > 1) "Batch • ${group.size} files" else group.first().direction)
                    Text("$complete of ${group.size} complete")
                    if (group.size > 1) {
                        StatusProgress(group.sumOf { it.bytes }, group.sumOf { it.size.coerceAtLeast(0) },
                            group.sumOf { it.chunks }, group.sumOf { it.totalChunks }, group.sumOf { it.bytesPerSecond })
                    }
                }
            }
            items(group, key = { it.id }) { job ->
                Panel {
                    Subheading(job.name)
                    Text("${job.phase.replaceFirstChar { it.uppercase() }} • ${if (job.offline) "Offline Mock" else "Live"}")
                    StatusProgress(job.bytes, job.size, job.chunks, job.totalChunks, job.bytesPerSecond)
                    job.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        if (job.phase in Store.activePhases) {
                            TextButton(onClick = { command(job, "Pause") }) { Text("Pause") }
                            TextButton(onClick = { command(job, "Cancel") }) { Text("Cancel") }
                        } else if (job.phase in Store.resumablePhases) {
                            val action = if (job.phase == "paused" || job.phase == "interrupted") "Resume" else "Retry"
                            TextButton(onClick = { command(job, action) }) { Text(action) }
                            if (job.phase != "cancelled") TextButton(onClick = { command(job, "Cancel") }) { Text("Cancel") }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun StatusProgress(bytes: Long, total: Long, chunks: Int, count: Int, speed: Long) {
    if (total > 0) LinearProgressIndicator(progress = { bytes.toFloat().div(total).coerceIn(0f, 1f) }, modifier = Modifier.fillMaxWidth())
    Text("${formatBytes(bytes)} / ${if (total >= 0) formatBytes(total) else "unknown"} • $chunks / $count chunks")
    if (speed > 0 && total > bytes) Text("${formatBytes(speed)}/s • about ${(total - bytes + speed - 1) / speed}s remaining")
}

@Composable
internal fun Preferences(settings: Settings, routes: RouteStatus?, refresh: () -> Unit, save: (Settings) -> Unit) {
    var url by remember(settings.relay) { mutableStateOf(settings.relay) }
    var error by remember { mutableStateOf<String?>(null) }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Heading("Preferences")
        Panel {
            Subheading("Appearance")
            Choices(listOf("System", "Light", "Dark"), settings.theme) { save(settings.copy(theme = it)) }
        }
        Panel {
            Subheading("Upload defaults")
            Text("Scheduler")
            Choices(listOf("TAMS", "RR"), settings.scheduler) { save(settings.copy(scheduler = it)) }
            Text("Chunk size")
            Choices(listOf("1", "2", "4", "8", "16"), settings.chunkMiB.toString(), { "$it MiB" }) {
                save(settings.copy(chunkMiB = it.toInt()))
            }
        }
        Panel {
            Subheading("Relay")
            OutlinedTextField(url, { url = it; error = null }, label = { Text("Relay URL") },
                singleLine = true, isError = error != null, modifier = Modifier.fillMaxWidth())
            error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            Button(onClick = {
                try {
                    val next = relayUrl(url)
                    if (next == settings.relay) refresh() else save(settings.copy(relay = next))
                } catch (e: IllegalArgumentException) {
                    error = e.message
                }
            }) { Text("Save and check relay") }
            Text(routes?.message ?: "Checking relay…")
        }
        Panel {
            Subheading("About TAMS Mobile")
            Text("Version 1.2.0 • Token-Aware Multipath Scheduling")
            Text("MIT License. The software is provided as is, without warranty. Availability depends on the relay and configured storage providers.")
            Text("Live activity may include IP, device, coarse location and upload metadata. Offline Mock stores chunks locally.")
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun Admin(store: Store, settings: Settings, routes: RouteStatus?) {
    val scope = rememberCoroutineScope()
    val relay = remember(settings.relay) { store.relay(settings.relay) }
    var token by remember { mutableStateOf<String?>(null) }
    var activity by remember { mutableStateOf<Activity?>(null) }
    var username by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var message by remember { mutableStateOf<String?>(null) }
    var busy by remember { mutableStateOf(false) }
    var request by remember { mutableStateOf<kotlinx.coroutines.Job?>(null) }
    fun load(signIn: Boolean) {
        if (busy) return
        val submitted = password
        val user = username
        if (signIn) password = ""
        busy = true
        request = scope.launch {
            message = null
            try {
                if (signIn) token = relay.login(user, submitted)
                activity = relay.activity(requireNotNull(token))
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (e is RelayException && e.status == 401) {
                    token = null
                    activity = null
                    message = if (signIn) "Sign-in failed. Check your credentials." else "Session expired. Sign in again."
                } else message = "Admin activity is unavailable."
            } finally {
                busy = false
            }
        }
    }
    val entries = activity
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item { Heading("Admin Studio"); Text("Live relay activity") }
        item {
            Panel {
                if (token == null) {
                    OutlinedTextField(username, { username = it }, label = { Text("Username") }, singleLine = true, modifier = Modifier.fillMaxWidth())
                    OutlinedTextField(password, { password = it }, label = { Text("Password") }, singleLine = true,
                        visualTransformation = PasswordVisualTransformation(), modifier = Modifier.fillMaxWidth())
                    Button(enabled = !busy && username.isNotBlank() && password.isNotEmpty(), onClick = { load(true) }) { Text("Sign in") }
                } else FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Button(enabled = !busy, onClick = { load(false) }) { Text("Refresh activity") }
                    TextButton(onClick = {
                        request?.cancel()
                        token = null
                        activity = null
                        password = ""
                        message = null
                    }) { Text("Sign out") }
                }
                if (busy) LinearProgressIndicator(Modifier.fillMaxWidth())
                message?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            }
        }
        if (token != null) {
            item {
                Panel {
                    Subheading("Provider status")
                    Text(routes?.message ?: "Checking relay…")
                    routes?.routes.orEmpty().forEach { route ->
                        Text(if (route.provider == "mock") "Offline Mock • local simulator" else "${route.provider} / ${route.alias} • configured")
                    }
                }
            }
            if (entries != null) {
                item { Subheading("Guest session activity"); if (entries.sessions.isEmpty()) Text("No sessions reported.") }
                items(entries.sessions) { session ->
                    Panel {
                        Text(session.device, fontWeight = FontWeight.SemiBold)
                        Text("${session.ip} • ${session.location}")
                        Text("Last seen ${session.lastSeen}")
                    }
                }
                item { Subheading("Guest file upload log"); if (entries.uploads.isEmpty()) Text("No uploads reported.") }
                items(entries.uploads) { upload ->
                    Panel {
                        Text(upload.filename, fontWeight = FontWeight.SemiBold)
                        Text("${upload.extension.ifEmpty { "No extension" }} • ${formatBytes(upload.size)}")
                        Text("${upload.ip} • ${upload.device} • ${upload.location}")
                        Text("Uploaded ${upload.uploaded}")
                    }
                }
            }
        }
    }
}
