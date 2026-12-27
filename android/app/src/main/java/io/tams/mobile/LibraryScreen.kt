package io.tams.mobile

import android.Manifest.permission.POST_NOTIFICATIONS
import android.Manifest.permission.WRITE_EXTERNAL_STORAGE
import android.content.ClipData
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Star
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.Locale

@OptIn(ExperimentalLayoutApi::class, ExperimentalMaterial3Api::class)
@Composable
internal fun Library(store: Store, settings: Settings, catalog: List<Catalog>, jobs: List<Job>, notify: (String) -> Unit) {
    val scope = rememberCoroutineScope()
    val context = LocalContext.current
    var search by rememberSaveable { mutableStateOf("") }
    var filter by rememberSaveable { mutableStateOf("All") }
    var sort by rememberSaveable { mutableStateOf("Recent") }
    var detail by rememberSaveable { mutableStateOf<String?>(null) }
    var export by remember { mutableStateOf<Catalog?>(null) }
    var waiting by remember { mutableStateOf<Catalog?>(null) }
    val importer = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) scope.launch { reporting(notify) {
            store.importManifest(uri, settings.relay)
            notify("Manifest imported")
        } }
    }
    val exporter = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("application/json")) { uri ->
        val item = export
        export = null
        if (uri != null && item != null) scope.launch {
            reporting(notify) {
                withContext(Dispatchers.IO) {
                    requireNotNull(context.contentResolver.openOutputStream(uri, "wt")).use {
                        it.write(item.manifest.toByteArray(Charsets.UTF_8))
                    }
                }
                notify("Manifest exported")
            }
        }
    }
    val legacyPermission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val item = waiting
        waiting = null
        if (granted && item != null) scope.launch { reporting(notify) { store.download(item) } }
        else if (item != null) notify("Storage access is needed to save to Downloads")
    }
    val notificationPermission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { }
    fun download(item: Catalog) {
        if (Build.VERSION.SDK_INT < 29 && context.checkSelfPermission(WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
            waiting = item
            legacyPermission.launch(WRITE_EXTERNAL_STORAGE)
        } else {
            if (Build.VERSION.SDK_INT >= 33 && context.checkSelfPermission(POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                notificationPermission.launch(POST_NOTIFICATIONS)
            }
            scope.launch { reporting(notify) {
                store.download(item)
                notify("Download queued. Progress is in Transfers.")
            } }
        }
    }
    fun open(item: Catalog, manifest: Manifest, share: Boolean) = scope.launch {
        reporting(notify) {
            val local = item.localUri?.takeIf { withContext(Dispatchers.IO) { store.downloads.valid(it, manifest) } }
            if (local == null) {
                notify("The local copy is missing or changed. Use Download to recover it.")
                return@reporting
            }
            val uri = Uri.parse(local)
            val intent = if (share) Intent(Intent.ACTION_SEND).setType(manifest.mime).putExtra(Intent.EXTRA_STREAM, uri)
                else Intent(Intent.ACTION_VIEW).setDataAndType(uri, manifest.mime)
            intent.clipData = ClipData.newRawUri(manifest.filename, uri)
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            context.startActivity(if (share) Intent.createChooser(intent, "Share file") else intent)
        }
    }

    val records = remember(catalog) {
        catalog.mapNotNull { item -> runCatching { item to ManifestJson.read(item.manifest) }.getOrNull() }
    }
    val visible = records.filter { (item, manifest) ->
        manifest.filename.contains(search.trim(), ignoreCase = true) && when (filter) {
            "Favorites" -> item.favorite
            "Live" -> !item.offline
            "Offline Mock" -> item.offline
            else -> true
        }
    }.let { entries ->
        when (sort) {
            "Name" -> entries.sortedBy { it.second.filename.lowercase(Locale.ROOT) }
            "Size" -> entries.sortedByDescending { it.second.size }
            else -> entries
        }
    }

    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item {
            Heading("File library")
            TextButton(onClick = { importer.launch(arrayOf("application/json", "application/octet-stream", "text/plain")) }) {
                Text("Import manifest")
            }
            OutlinedTextField(search, { search = it }, label = { Text("Search files") }, singleLine = true, modifier = Modifier.fillMaxWidth())
            Choices(listOf("All", "Favorites", "Live", "Offline Mock"), filter) { filter = it }
            Choices(listOf("Recent", "Name", "Size"), sort) { sort = it }
        }
        if (visible.isEmpty()) item { Text(if (records.isEmpty()) "Files appear here after an upload or manifest import." else "No files match the current filters.") }
        items(visible, key = { it.first.id }) { (item, file) ->
            Panel {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Subheading(file.filename)
                        Text("${formatBytes(file.size)} • ${if (item.offline) "Offline Mock" else "Live"}")
                    }
                    IconButton(onClick = { scope.launch { reporting(notify) { store.dao.favorite(item.id, !item.favorite) } } }) {
                        Icon(Icons.Default.Star, if (item.favorite) "Remove favorite" else "Add favorite",
                            tint = if (item.favorite) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.outline)
                    }
                }
                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    val busy = jobs.any { it.catalogId == item.id && it.direction == "Download" && it.phase in Store.activePhases }
                    Button(enabled = !busy, onClick = { download(item) }) { Text(if (busy) "Downloading" else "Download") }
                    if (item.localUri != null) {
                        TextButton(onClick = { open(item, file, false) }) { Text("Open") }
                        TextButton(onClick = { open(item, file, true) }) { Text("Share") }
                    }
                    TextButton(onClick = { detail = item.id }) { Text("Details") }
                }
            }
        }
    }
    records.firstOrNull { it.first.id == detail }?.let { (item, file) ->
        ModalBottomSheet(onDismissRequest = { detail = null }) {
            LazyColumn(contentPadding = PaddingValues(18.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                item {
                    Heading(file.filename)
                    Text("${formatBytes(file.size)} • ${file.count} chunks")
                    Text(if (file.sha == null) "Whole-file digest unavailable" else "SHA-256  ${file.sha}")
                    TextButton(onClick = {
                        export = item
                        exporter.launch("${basename(file.filename)}.tams.json")
                    }) { Text("Export manifest") }
                    Subheading("Chunk map")
                    Text("Filled tiles have stored references. Select a chunk for its routes.", style = MaterialTheme.typography.bodySmall)
                }
                items(file.chunks.sortedBy { it.id }.chunked(8)) { row ->
                    var expanded by remember { mutableStateOf<Int?>(null) }
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        row.forEach { chunk ->
                            FilterChip(selected = chunk.refs.isNotEmpty(), onClick = { expanded = chunk.id },
                                label = { Text((chunk.id + 1).toString()) })
                        }
                    }
                    row.firstOrNull { it.id == expanded }?.let { chunk ->
                        Text("Chunk ${chunk.id + 1} • ${formatBytes(chunk.size)}")
                        Text(chunk.refs.joinToString { "${it.provider} / ${it.alias}" }.ifEmpty { "No stored references" })
                    }
                }
            }
        }
    }
}
