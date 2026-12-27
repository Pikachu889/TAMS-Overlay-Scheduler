package io.tams.mobile

import kotlinx.coroutines.delay

class Scheduler(
    routes: List<Route>,
    private val roundRobin: Boolean = false,
    private val clock: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    private class Estimate(val route: Route) {
        var latency = 250.0
        var bytesPerMs = MIB / 500.0
        var failure = 0.0
        var cooldown = 0L
        var pendingBytes = 0L
        var pending = 0
        fun completion(bytes: Long) =
            ((pending + 1) * latency + (pendingBytes + bytes) / bytesPerMs) * (1 + 1.5 * failure)
    }

    private val estimates = routes.distinctBy { it.key }.map(::Estimate)
    private var globalCooldown = 0L
    private var cursor = 0

    data class Lease(val route: Route, val bytes: Long, val started: Long)
    data class Selection(val lease: Lease?, val waitMs: Long)

    @Synchronized
    fun select(bytes: Long, allowed: Set<String>): Selection {
        val now = clock()
        val eligible = estimates.filter { it.route.key in allowed && it.route.maxBytes >= bytes }
        require(eligible.isNotEmpty()) { "No eligible route for this chunk" }
        val ready = eligible.filter { maxOf(it.cooldown, globalCooldown) <= now }
        if (ready.isEmpty()) return Selection(null, eligible.minOf { maxOf(it.cooldown, globalCooldown) } - now)
        val route = if (roundRobin) {
            val index = (estimates.indices).asSequence().map { (cursor + it) % estimates.size }
                .first { estimates[it] in ready }
            cursor = (index + 1) % estimates.size
            estimates[index]
        } else {
            ready.minBy { it.completion(bytes) }
        }
        route.pending++
        route.pendingBytes += bytes
        return Selection(Lease(route.route, bytes, now), 0)
    }

    suspend fun acquire(bytes: Long, allowed: Set<String>): Lease {
        while (true) {
            val selection = select(bytes, allowed)
            selection.lease?.let { return it }
            delay(selection.waitMs.coerceAtLeast(1))
        }
    }

    @Synchronized
    fun finish(lease: Lease, success: Boolean?, rate: RateHint = RateHint(), replayed: Boolean = false) {
        val state = estimates.first { it.route.key == lease.route.key }
        state.pending--
        state.pendingBytes -= lease.bytes
        val elapsed = (clock() - lease.started).coerceAtLeast(1).toDouble()
        if (success != null && !replayed) {
            state.failure = state.failure * 0.75 + if (success) 0.0 else 0.25
            if (success) {
                state.latency = state.latency * 0.75 + elapsed * 0.25
                state.bytesPerMs = state.bytesPerMs * 0.75 + (lease.bytes.coerceAtLeast(1) / elapsed) * 0.25
            }
        }
        if (rate.exhausted) {
            val until = clock() + rate.delayMs
            if (rate.global) globalCooldown = maxOf(globalCooldown, until)
            else state.cooldown = maxOf(state.cooldown, until)
        }
    }
}

fun placementRoutes(routes: List<Route>, refs: List<RemoteRef>, bytes: Long, diverse: Boolean): List<Route> =
    routes.filter { route ->
        route.maxBytes >= bytes &&
            refs.none { it.route.key == route.key || diverse && it.provider == route.provider }
    }
