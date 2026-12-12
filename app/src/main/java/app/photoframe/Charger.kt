package app.photoframe

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.BatteryManager
import android.os.Build
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/**
 * Looks after the battery with a Shelly Plus Plug (Gen2 or later) on the same Wi-Fi: the plug
 * is switched on when the battery runs low and off when it's well charged, so the tablet
 * doesn't sit at 100% all day. Talks to the plug directly on the home network (no Shelly
 * account or cloud). The plug is also set to switch itself back on a while after being
 * switched off, and to come on after a power cut, so the tablet still charges if this app
 * ever stops working.
 */
object Charger {
    private const val TAG = "PhotoFrame"
    private const val CHECK_EVERY_MS = 15 * 60_000L
    private const val CHECK_SOON_MS = 5 * 60_000L      // near a level, so it doesn't overshoot much
    private const val SETTLE_MS = 15_000L              // longest wait for the tablet to notice power on/off
    private const val RECHECK_CONFIG_MS = 24 * 3600_000L

    /** The plug switches itself back on this long after being switched off (a safety net). */
    const val AUTO_ON_HOURS = 3

    data class Battery(val percent: Int, val onPower: Boolean)

    fun battery(ctx: Context): Battery? {
        val i = ctx.applicationContext.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)) ?: return null
        val level = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
        val scale = i.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
        if (level < 0 || scale <= 0) return null
        val plugged = i.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0
        return Battery(level * 100 / scale, plugged)
    }

    // ---- Checking regularly ----

    /** Arranges the next check (or cancels checks if the feature is off). */
    fun schedule(ctx: Context, inMs: Long? = null) {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        val am = ctx.getSystemService(AlarmManager::class.java) ?: return
        val pi = PendingIntent.getBroadcast(
            ctx, 3, Intent(ctx, ChargeReceiver::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        am.cancel(pi)
        if (!prefs.chargeEnabled) return
        val delay = inMs ?: run {
            // Check more often when the battery is close to a level.
            val b = battery(ctx)
            val near = b != null && ((b.onPower && b.percent >= prefs.chargeHigh - 10) ||
                (!b.onPower && b.percent <= prefs.chargeLow + 5))
            if (near) CHECK_SOON_MS else CHECK_EVERY_MS
        }
        val at = SystemClock.elapsedRealtime() + delay
        // Exact, so a check isn't put off for long while the tablet dozes (allowed by USE_EXACT_ALARM).
        val exactAllowed = Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms()
        if (exactAllowed) {
            am.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pi)
        } else {
            am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, at, pi)
        }
    }

    /** Whether the tablet has Wi-Fi now (it may be asleep, or paused while the tablet dozes). */
    private fun onWifi(ctx: Context): Boolean {
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return true
        val net = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(net) ?: return false
        return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)
    }

    /**
     * Decides whether the plug should be on or off and switches it. Runs off the main thread.
     * Returns a short description of what happened, also saved for the settings page.
     */
    @Synchronized
    fun check(ctx: Context): String {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        if (!prefs.chargeEnabled) return "Charging control is off."
        val b = battery(ctx) ?: return note(prefs, "Couldn't read the battery level.", problem = true)
        if (prefs.plugHost.isBlank()) return note(prefs, "No plug set up yet.")
        val state = "Battery ${b.percent}%, ${if (b.onPower) "charging" else "not charging"}"
        val wifi = onWifi(ctx)
        return try {
            act(ctx, prefs, b, state).also { prefs.chargeFailures = 0 }
        } catch (e: Exception) {
            // The plug may have a new address (e.g. after a router restart): look for it again.
            if (wifi && e !is PlugAnswered && rediscover(ctx)) {
                try {
                    prefs.chargeFailures = 0
                    return act(ctx, prefs, b, state) + " (Found the plug at its new address, ${prefs.plugHost}.)"
                } catch (_: Exception) {
                }
            }
            Log.w(TAG, "Charging control failed", e)
            val fails = prefs.chargeFailures + 1
            prefs.chargeFailures = fails
            val why = if (!wifi) "the tablet's Wi-Fi was asleep or paused" else e.message
            // Android can pause the network briefly at night, so a single miss isn't a problem
            // unless the battery needed the plug switching.
            val needed = (b.percent <= prefs.chargeLow && !b.onPower) || (b.percent >= prefs.chargeHigh && b.onPower)
            note(prefs, "$state. Couldn't reach the plug ($why). It switches itself back on after " +
                "$AUTO_ON_HOURS hours anyway.", quiet = !needed && fails < 3, problem = needed || fails >= 3)
        }
    }

    private fun act(ctx: Context, prefs: Prefs, b: Battery, state: String): String {
        val host = prefs.plugHost
        if (prefs.plugName.isBlank()) {
            // Learn the plug's own name, so it can be found again if its address changes.
            runCatching { deviceId(host) }.getOrNull()?.takeIf { it.isNotBlank() }?.let { prefs.plugName = it }
        }
        ensureConfigured(ctx)
        // Decide on what the plug itself says, so a tablet that reports "not charging" when
        // full can't leave the plug on for good.
        val plugOn = plugIsOn(host)
        val want: Boolean? = when {
            b.percent <= prefs.chargeLow && !plugOn -> true     // running low: switch on
            b.percent >= prefs.chargeHigh && plugOn -> false    // charged enough: switch off
            else -> null                                        // nothing to change
        }
        if (want == null) {
            if (plugOn && !b.onPower && b.percent < prefs.chargeHigh) {
                return note(prefs, "$state, but the plug is on. Is the tablet's charger plugged into this plug?", problem = true)
            }
            if (!plugOn && b.onPower) {
                return note(prefs, "$state, but the plug is off. Is the tablet charging from somewhere else?", problem = true)
            }
            return note(prefs, "$state. Nothing to change.", quiet = true)
        }
        switch(host, want)
        // Check the tablet noticed (some take a while), so a charger that isn't in this plug
        // doesn't go unnoticed.
        var after = battery(ctx)
        val until = SystemClock.elapsedRealtime() + SETTLE_MS
        while (after != null && after.onPower != want && SystemClock.elapsedRealtime() < until) {
            Thread.sleep(1000)
            after = battery(ctx)
        }
        if (after != null && after.onPower != want) {
            return note(
                prefs,
                if (want) "Battery ${b.percent}%: switched the plug on, but the tablet isn't charging. " +
                    "Is its charger plugged into this plug?"
                else "Battery ${b.percent}%: switched the plug off, but the tablet is still charging. " +
                    "Is it charging from somewhere else?",
                problem = true,
            )
        }
        return note(prefs, if (want) "Battery ${b.percent}%: switched the plug on to charge."
                           else "Battery ${b.percent}%: switched the plug off.")
    }

    /**
     * Switches the plug. Every switch-off also tells the plug to come back on by itself after
     * [AUTO_ON_HOURS] hours, so the tablet can't be left without power, whatever happens next.
     */
    private fun switch(host: String, on: Boolean) {
        val params = JSONObject().put("id", 0).put("on", on)
        if (!on) params.put("toggle_after", AUTO_ON_HOURS * 3600.0)
        rpc(host, "Switch.Set", params)
    }

    private fun note(prefs: Prefs, text: String, quiet: Boolean = false, problem: Boolean = false): String {
        // A routine "nothing to change" doesn't replace a recent action in the log, but it does
        // replace a problem that has since cleared.
        if (!quiet || prefs.chargeProblem || prefs.chargeNote.isEmpty() ||
            System.currentTimeMillis() - prefs.chargeNoteAt > 6 * 3600_000L) {
            prefs.chargeNote = text
            prefs.chargeNoteAt = System.currentTimeMillis()
        }
        prefs.chargeProblem = problem
        return text
    }

    /**
     * Sets the plug's own safety net (back on [AUTO_ON_HOURS] after being switched off, and on
     * after a power cut), checking it once a day in case it was changed in the Shelly app.
     * Returns whether it's in place. If the plug refuses, that's remembered for a day, and
     * the plug is still switched (each switch-off carries its own "back on" timer anyway).
     */
    private fun ensureConfigured(ctx: Context): Boolean {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        if (prefs.plugConfiguredHost == prefs.plugHost &&
            System.currentTimeMillis() - prefs.plugConfiguredAt < RECHECK_CONFIG_MS
        ) return prefs.plugConfigOk
        val ok = try {
            val current = rpc(prefs.plugHost, "Switch.GetConfig", JSONObject().put("id", 0))
            val good = current.optBoolean("auto_on") &&
                current.optDouble("auto_on_delay", 0.0) in 1800.0..(AUTO_ON_HOURS * 3600.0) &&
                current.optString("initial_state") == "on" && !current.optBoolean("auto_off")
            if (!good) {
                val config = JSONObject()
                    .put("auto_on", true)
                    .put("auto_on_delay", AUTO_ON_HOURS * 3600.0)
                    .put("auto_off", false)
                    .put("initial_state", "on")
                rpc(prefs.plugHost, "Switch.SetConfig", JSONObject().put("id", 0).put("config", config))
            }
            true
        } catch (e: PlugAnswered) {
            Log.w(TAG, "Couldn't set the plug's safety net", e)
            false
        }
        prefs.plugConfiguredHost = prefs.plugHost
        prefs.plugConfiguredAt = System.currentTimeMillis()
        prefs.plugConfigOk = ok
        return ok
    }

    /** Whether the plug is on now, as the plug itself reports it. */
    fun plugIsOn(host: String): Boolean =
        rpc(host, "Switch.GetStatus", JSONObject().put("id", 0)).optBoolean("output")

    /**
     * Switches the plug from the settings page. Shares the lock with [check], so the two can't
     * send opposite commands at the same moment.
     */
    @Synchronized
    fun switchNow(host: String, on: Boolean) = switch(host, on)

    /** The plug's own name (e.g. shellyplusplugukm-a1b2c3d4e5f6); also confirms it's a Gen2 Shelly. */
    fun deviceId(host: String): String = rpc(host, "Shelly.GetDeviceInfo").optString("id")

    // ---- Talking to the plug ----

    /**
     * The plug itself answered with an error (a password, a refused command), so there's no
     * point looking for it elsewhere. Anything else that answers at the address isn't the plug.
     */
    class PlugAnswered(msg: String) : IOException(msg)

    /**
     * Only a plain home-network address (10.x, 172.16–31.x, 192.168.x) is used, so the app
     * never sends anything elsewhere. Leading zeros are refused (some systems read them as octal).
     */
    fun isHomeAddress(host: String): Boolean = homeAddress(host) != null

    private fun homeAddress(host: String): InetAddress? {
        val parts = host.trim().split('.')
        if (parts.size != 4) return null
        if (parts.any { it.isEmpty() || it.length > 3 || !it.all(Char::isDigit) || (it.length > 1 && it[0] == '0') }) return null
        val n = parts.map { it.toInt() }
        if (n.any { it > 255 }) return null
        if (!(n[0] == 10 || (n[0] == 172 && n[1] in 16..31) || (n[0] == 192 && n[1] == 168))) return null
        return InetAddress.getByAddress(n.map { it.toByte() }.toByteArray())
    }

    /**
     * One request to the plug's local RPC interface (POST /rpc). Uses a plain socket rather
     * than the app's normal HTTPS connection, because the plug only speaks plain HTTP on the
     * home network and the app otherwise refuses unencrypted connections.
     */
    fun rpc(host: String, method: String, params: JSONObject = JSONObject()): JSONObject {
        val addr = homeAddress(host) ?: throw IOException("\"$host\" isn't a home network address (like 192.168.1.57)")
        val body = JSONObject().put("id", 1).put("method", method).put("params", params).toString().toByteArray()
        Socket().use { s ->
            s.connect(InetSocketAddress(addr, 80), 4000)
            s.soTimeout = 6000
            val head = "POST /rpc HTTP/1.0\r\nHost: ${addr.hostAddress}\r\nContent-Type: application/json\r\n" +
                "Content-Length: ${body.size}\r\nConnection: close\r\n\r\n"
            val out = s.getOutputStream()
            out.write(head.toByteArray())
            out.write(body)
            out.flush()
            val input = s.getInputStream()
            val headers = readHeaders(input)
            val status = headers.firstOrNull()?.split(" ")?.getOrNull(1)?.toIntOrNull() ?: 0
            fun field(name: String): String? =
                headers.drop(1).firstOrNull { it.startsWith("$name:", ignoreCase = true) }?.substringAfter(':')?.trim()
            if (field("Transfer-Encoding")?.contains("chunked", ignoreCase = true) == true) {
                throw IOException("the device at $host isn't answering like a Shelly plug")
            }
            val text = readBody(input, field("Content-Length")?.toIntOrNull()).toString(Charsets.UTF_8)
            val json = try { JSONObject(text) } catch (_: Exception) { null }
            // A Shelly answers with its own name in "src", or a JSON-RPC error with a numeric code;
            // anything else isn't the plug.
            val err = json?.optJSONObject("error")
            val isShelly = json != null && (json.optString("src").isNotBlank() || (err != null && err.has("code")))
            // A Shelly's password prompt names the plug (realm "shelly…"); a router's doesn't.
            if (status == 401 && (isShelly || field("WWW-Authenticate")?.contains("shelly", ignoreCase = true) == true)) {
                throw PlugAnswered("the plug has a password. In the Shelly app, turn off the plug's login protection.")
            }
            if (json == null || !isShelly) throw IOException("the device at $host isn't answering like a Shelly plug")
            err?.let { throw PlugAnswered("the plug said: ${it.optString("message")}") }
            if (status !in 200..299) throw PlugAnswered("the plug answered with error $status")
            return json.optJSONObject("result") ?: JSONObject()
        }
    }

    private fun readHeaders(input: InputStream): List<String> {
        val buf = ByteArrayOutputStream()
        var last4 = 0
        while (buf.size() < 16 * 1024) {
            val c = input.read()
            if (c < 0) break
            buf.write(c)
            last4 = (last4 shl 8) or c
            if (last4 == 0x0D0A0D0A) break  // end of the headers
        }
        return String(buf.toByteArray(), Charsets.ISO_8859_1).split("\r\n").filter { it.isNotEmpty() }
    }

    private fun readBody(input: InputStream, length: Int?): ByteArray {
        val want = (length ?: Int.MAX_VALUE).coerceAtMost(64 * 1024)
        val out = ByteArrayOutputStream()
        val buf = ByteArray(4096)
        while (out.size() < want) {
            val n = input.read(buf, 0, minOf(buf.size, want - out.size()))
            if (n < 0) break
            out.write(buf, 0, n)
        }
        return out.toByteArray()
    }

    // ---- Finding the plug on the network ----

    data class Found(val name: String, val host: String)

    /**
     * Looks for Shelly devices on the Wi-Fi (they announce themselves), for up to [waitMs].
     * Runs off the main thread.
     */
    fun discover(ctx: Context, waitMs: Long = 8000): List<Found> {
        val nsd = ctx.getSystemService(NsdManager::class.java) ?: return emptyList()
        val found = ConcurrentHashMap<String, Found>()
        val toResolve = LinkedBlockingQueue<NsdServiceInfo>()
        val listeners = mutableListOf<NsdManager.DiscoveryListener>()
        for (type in listOf("_shelly._tcp.", "_http._tcp.")) {
            val l = object : NsdManager.DiscoveryListener {
                override fun onServiceFound(info: NsdServiceInfo) {
                    if (info.serviceName.contains("shelly", ignoreCase = true)) toResolve.add(info)
                }
                override fun onServiceLost(info: NsdServiceInfo) {}
                override fun onDiscoveryStarted(serviceType: String) {}
                override fun onDiscoveryStopped(serviceType: String) {}
                override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {}
                override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
            }
            try {
                nsd.discoverServices(type, NsdManager.PROTOCOL_DNS_SD, l)
                listeners.add(l)
            } catch (e: Exception) {
                Log.w(TAG, "Couldn't look for $type", e)
            }
        }
        val deadline = SystemClock.elapsedRealtime() + waitMs
        try {
            // Android resolves one service at a time.
            while (SystemClock.elapsedRealtime() < deadline) {
                val info = toResolve.poll(250, TimeUnit.MILLISECONDS) ?: continue
                if (found.containsKey(info.serviceName.lowercase())) continue
                val done = CountDownLatch(1)
                @Suppress("DEPRECATION")
                nsd.resolveService(info, object : NsdManager.ResolveListener {
                    override fun onServiceResolved(r: NsdServiceInfo) {
                        val ip = ipv4Of(r)
                        if (ip != null && isHomeAddress(ip)) found[r.serviceName.lowercase()] = Found(r.serviceName, ip)
                        done.countDown()
                    }
                    override fun onResolveFailed(r: NsdServiceInfo, errorCode: Int) { done.countDown() }
                })
                done.await(3, TimeUnit.SECONDS)
            }
        } finally {
            for (l in listeners) try { nsd.stopServiceDiscovery(l) } catch (_: Exception) {}
        }
        // The same plug can announce itself under both types: keep one entry per address.
        return found.values.distinctBy { it.host }
    }

    /** The plug's IPv4 address (newer Android versions may list an IPv6 address first). */
    private fun ipv4Of(r: NsdServiceInfo): String? {
        if (Build.VERSION.SDK_INT >= 34) {
            r.hostAddresses.firstOrNull { it is Inet4Address }?.let { return it.hostAddress }
        }
        @Suppress("DEPRECATION")
        return (r.host as? Inet4Address)?.hostAddress
    }

    /** If the plug isn't at its saved address, looks for it by name and saves the new address. */
    private fun rediscover(ctx: Context): Boolean {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        val name = prefs.plugName
        if (name.isBlank()) return false
        val match = discover(ctx, 6000).firstOrNull { f ->
            f.name.equals(name, ignoreCase = true) ||
                runCatching { deviceId(f.host).equals(name, ignoreCase = true) }.getOrDefault(false)
        } ?: return false
        if (match.host == prefs.plugHost) return false
        prefs.plugHost = match.host
        return true
    }
}

/** The regular check: switch the plug if the battery needs it, then arrange the next check. */
class ChargeReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val pending = goAsync()
        Thread {
            try {
                Charger.check(context)
            } catch (e: Exception) {
                Log.w("PhotoFrame", "Charging check failed", e)
            } finally {
                Charger.schedule(context)
                pending.finish()
            }
        }.start()
    }
}
