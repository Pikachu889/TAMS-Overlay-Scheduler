package io.tams.mobile

import android.Manifest.permission.POST_NOTIFICATIONS
import android.content.pm.PackageManager
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@Composable
internal fun Upload(store: Store, settings: Settings, routes: RouteStatus?, notify: (String) -> Unit, showTransfers: () -> Unit) {
    val scope = rememberCoroutineScope()
    var files by remember { mutableStateOf(emptyList<PickedFile>()) }
    var scheduler by remember(settings.scheduler) { mutableStateOf(settings.scheduler) }
    var chunkMiB by remember(settings.chunkMiB) { mutableIntStateOf(settings.chunkMiB) }
    var replicas by remember { mutableIntStateOf(1) }
    var diverse by remember { mutableStateOf(false) }
    var selected by remember(routes) { mutableStateOf(routes?.routes?.map { it.key }?.toSet().orEmpty()) }
    var confirming by remember { mutableStateOf(false) }
    var starting by remember { mutableStateOf(false) }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        scope.launch { reporting(notify) {
            val additions = withContext(Dispatchers.IO) { uris.map(store::pick) }
            files = (files + additions).distinctBy { it.uri }
        } }
    }
    val notificationPermission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { }
    val part = chunkMiB * MIB
    val largest = files.maxOfOrNull { minOf(it.size ?: part, part) } ?: part
    val eligible = routes?.routes.orEmpty().filter { it.key in selected && it.maxBytes >= largest }
    val count = if (diverse) eligible.distinctBy { it.provider }.size else eligible.size
    val plannedCopies = if (diverse) maxOf(2, replicas) else replicas
    val known = files.mapNotNull { it.size }

    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Heading("Upload")
        Panel {
            Button(onClick = { picker.launch(arrayOf("*/*")) }) { Text("Add files") }
            if (files.isEmpty()) Text("Choose files to plan a transfer.")
            files.forEach { file ->
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text(file.name, maxLines = 2, overflow = TextOverflow.Ellipsis)
                        Text(file.size?.let(::formatBytes) ?: "Size measured during preparation", style = MaterialTheme.typography.bodySmall)
                    }
                    IconButton(onClick = { files = files - file }) { Icon(Icons.Default.Close, "Remove ${file.name}") }
                }
            }
        }
        Panel {
            Subheading("Transfer plan")
            Text(if (known.size != files.size) "${formatBytes(known.sum())} known • additional files have unknown size"
                else "${formatBytes(known.sum())} • ${known.sumOf { chunkCount(it, part) }} chunks")
            Text("${eligible.size} eligible routes • $plannedCopies copies per chunk")
            Text("Scheduler")
            Choices(listOf("TAMS", "RR"), scheduler) { scheduler = it }
            Text("Chunk size")
            Choices(listOf("1", "2", "4", "8", "16"), chunkMiB.toString(), { "$it MiB" }) { chunkMiB = it.toInt() }
            Text("Replication")
            Choices(if (diverse) listOf("2", "3") else listOf("1", "2", "3"), plannedCopies.toString(), { "$it copies" }) { replicas = it.toInt() }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = diverse, onCheckedChange = { diverse = it })
                Text("Provider-diverse placement")
            }
            if (diverse && routes?.offline == false) Text("All live providers share the same relay access path.",
                style = MaterialTheme.typography.bodySmall)
        }
        Panel {
            Subheading(if (routes?.offline == true) "Offline Mock" else "Live destinations")
            Text(routes?.message ?: "Checking relay…")
            routes?.routes.orEmpty().forEach { route ->
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(checked = route.key in selected, onCheckedChange = { enabled ->
                        selected = if (enabled) selected + route.key else selected - route.key
                    })
                    Column {
                        Text(route.alias)
                        Text("${route.provider} • up to ${route.maxMiB} MiB", style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
            if (files.isNotEmpty() && count < plannedCopies) Text("Select more eligible ${if (diverse) "providers" else "routes"} or change the plan.")
        }
        Button(enabled = routes != null && files.isNotEmpty() && count >= plannedCopies && !starting, onClick = {
            confirming = true
        }, modifier = Modifier.fillMaxWidth()) { Text("Start upload") }
    }
    if (confirming && routes != null) AlertDialog(
        onDismissRequest = { confirming = false },
        title = { Text(if (routes.offline) "Upload to Offline Mock" else "Upload to live destinations") },
        text = {
            Text(if (routes.offline) "Chunks are stored privately on this device."
            else "File chunks go to the selected storage routes. The relay can record your IP, device, coarse location and file metadata.")
        },
        confirmButton = { TextButton(onClick = {
            confirming = false
            starting = true
            if (Build.VERSION.SDK_INT >= 33 && store.context.checkSelfPermission(POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                notificationPermission.launch(POST_NOTIFICATIONS)
            }
            scope.launch {
                try {
                    reporting(notify) {
                        store.upload(files, routes, UploadPlan(eligible, scheduler, part, plannedCopies, diverse, ""), settings.relay)
                        files = emptyList()
                        showTransfers()
                    }
                } finally {
                    starting = false
                }
            }
        }) { Text("Upload") } },
        dismissButton = { TextButton(onClick = { confirming = false }) { Text("Go back") } },
    )
}
