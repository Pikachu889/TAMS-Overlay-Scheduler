package io.tams.mobile

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.Image
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.List
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch
import java.util.Locale

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent { Studio((application as TamsApplication).store) }
    }
}

private enum class Screen(val label: String, val icon: ImageVector) {
    Upload("Upload", Icons.Default.Add),
    Library("Library", Icons.AutoMirrored.Filled.List),
    Transfers("Transfers", Icons.Default.Refresh),
    Preferences("Settings", Icons.Default.Settings),
    Admin("Admin", Icons.Default.Lock),
}

private val darkPalette = darkColorScheme(
    primary = Color(0xFFAAA5FF), onPrimary = Color(0xFF21204D), secondary = Color(0xFF50C7E8),
    background = Color(0xFF111318), surface = Color(0xFF1B1E26), surfaceVariant = Color(0xFF252936),
    onSurface = Color(0xFFEBEDF5), onSurfaceVariant = Color(0xFFAEB6CB),
    primaryContainer = Color(0xFF343058), onPrimaryContainer = Color(0xFFE6E2FF),
)
private val lightPalette = lightColorScheme(
    primary = Color(0xFF554ACF), secondary = Color(0xFF066580), background = Color(0xFFF5F6F9),
    surface = Color.White, surfaceVariant = Color(0xFFEEF0F5), onSurface = Color(0xFF1C2130),
    onSurfaceVariant = Color(0xFF505A70), primaryContainer = Color(0xFFEBE9FF), onPrimaryContainer = Color(0xFF393194),
)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun Studio(store: Store) {
    val record by remember(store) { store.dao.settingsFlow().map { it ?: Settings() } }
        .collectAsStateWithLifecycle(null)
    val settings = record ?: Settings()
    val jobs by remember(store) { store.dao.jobsFlow() }.collectAsStateWithLifecycle(emptyList())
    val catalog by remember(store) { store.dao.catalogFlow() }.collectAsStateWithLifecycle(emptyList())
    var screen by rememberSaveable { mutableStateOf(Screen.Library) }
    val snackbar = remember { SnackbarHostState() }
    val scope = rememberCoroutineScope()
    var routeStatus by remember(settings.relay) { mutableStateOf<RouteStatus?>(null) }
    var refresh by remember { mutableIntStateOf(0) }
    val notify: (String) -> Unit = { scope.launch { snackbar.showSnackbar(it) } }
    val dark = when (settings.theme) {
        "Dark" -> true
        "Light" -> false
        else -> isSystemInDarkTheme()
    }
    LaunchedEffect(record?.relay, refresh) {
        if (record == null) return@LaunchedEffect
        routeStatus = null
        try {
            routeStatus = store.routes(settings.relay)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            routeStatus = RouteStatus(emptyList(), false, "Relay returned an invalid destination list")
        }
    }

    MaterialTheme(colorScheme = if (dark) darkPalette else lightPalette) {
        Scaffold(
            containerColor = MaterialTheme.colorScheme.background,
            snackbarHost = { SnackbarHost(snackbar) },
            topBar = {
                TopAppBar(title = {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        Image(painterResource(R.drawable.tams_logo), contentDescription = null, modifier = Modifier.size(32.dp))
                        Text("TAMS Mobile", fontWeight = FontWeight.SemiBold)
                    }
                })
            },
            bottomBar = {
                NavigationBar {
                    Screen.entries.forEach { entry ->
                        NavigationBarItem(selected = entry == screen, onClick = { screen = entry },
                            icon = { Icon(entry.icon, contentDescription = null) },
                            label = { Text(entry.label, maxLines = 1) })
                    }
                }
            },
        ) { padding ->
            Box(Modifier.fillMaxSize().padding(padding)) {
                when (screen) {
                    Screen.Upload -> Upload(store, settings, routeStatus, notify) { screen = Screen.Transfers }
                    Screen.Library -> Library(store, settings, catalog, jobs, notify)
                    Screen.Transfers -> Transfers(jobs) { job, action -> scope.launch {
                        reporting(notify) { store.command(job.id, action) }
                    } }
                    Screen.Preferences -> Preferences(settings, routeStatus, { refresh++ }) { changed ->
                        scope.launch { reporting(notify) { store.dao.save(changed) } }
                    }
                    Screen.Admin -> key(settings.relay) { Admin(store, settings, routeStatus) }
                }
            }
        }
    }
}

@Composable
internal fun Heading(text: String) = Text(text, style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
@Composable
internal fun Subheading(text: String) = Text(text, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)

@Composable
internal fun Panel(content: @Composable ColumnScope.() -> Unit) {
    Card(Modifier.fillMaxWidth(), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp), content = content)
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun Choices(values: List<String>, selected: String, title: (String) -> String = { it }, onSelect: (String) -> Unit) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        values.forEach { value -> FilterChip(value == selected, { onSelect(value) }, label = { Text(title(value)) }) }
    }
}

internal suspend fun reporting(notify: (String) -> Unit, action: suspend () -> Unit) {
    try {
        action()
    } catch (e: CancellationException) {
        throw e
    } catch (e: Exception) {
        notify(when (e) {
            is IllegalArgumentException -> e.message ?: "Invalid selection"
            is SecurityException -> "Android denied access to this file"
            is android.content.ActivityNotFoundException -> "No installed app can open this file"
            else -> "The operation could not finish"
        })
    }
}

internal fun formatBytes(bytes: Long): String {
    val units = listOf("B", "KiB", "MiB", "GiB", "TiB")
    var value = bytes.toDouble()
    var unit = 0
    while (value >= 1024 && unit < units.lastIndex) { value /= 1024; unit++ }
    return if (unit == 0) "$bytes B" else String.format(Locale.ROOT, "%.1f %s", value, units[unit])
}
