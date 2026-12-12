package app.photoframe

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.BatteryManager
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.CountDownLatch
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
    /** The plug switches itself back on this long after being switched off (a safety net). */
    const val AUTO_ON_HOURS = 12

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
    fun schedule(ctx: Context, inMs: Long = CHECK_EVERY_MS) {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        val am = ctx.getSystemService(AlarmManager::class.java) ?: return
        val pi = PendingIntent.getBroadcast(
            ctx, 3, Intent(ctx, ChargeReceiver::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        am.cancel(pi)
        if (!prefs.chargeEnabled) return
        // Inexact is fine (it's a battery, not a clock), and it still runs while the tablet dozes.
        am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + inMs, pi)
    }

    /**
     * Decides whether the plug should be on or off and switches it. Runs off the main thread.
     * Returns a short description of what happened, also saved for the settings page.
     */
    @Synchronized
    fun check(ctx: Context): String {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        if (!prefs.chargeEnabled) return "Charging control is off."
        val b = battery(ctx) ?: return note(prefs, "Couldn't read the battery level.")
        if (prefs.plugHost.isBlank()) return note(prefs, "No plug set up yet.")
        val low = prefs.chargeLow
        val high = prefs.chargeHigh
        val want: Boolean? = when {
            b.percent <= low && !b.onPower -> true    // running low and not charging: switch on
            b.percent >= high && b.onPower -> false   // charged enough and still charging: switch off
            else -> null                              // nothing to change
        }
        return try {
            ensureConfigured(ctx)
            if (want == null) {
                note(prefs, "Battery ${b.percent}%, ${if (b.onPower) "charging" else "not charging"}. Nothing to change.", quiet = true)
            } else {
                rpc(prefs.plugHost, "Switch.Set", JSONObject().put("id", 0).put("on", want))
                note(prefs, if (want) "Battery ${b.percent}%: switched the plug on to charge."
                            else "Battery ${b.percent}%: switched the plug off.")
            }
        } catch (e: Exception) {
            // The plug may have a new address (e.g. after a router restart): look for it again.
            if (want != null && e !is PlugAnswered && rediscover(ctx)) {
                try {
                    rpc(prefs.plugHost, "Switch.Set", JSONObject().put("id", 0).put("on", want))
                    return note(prefs, "Battery ${b.percent}%: switched the plug ${if (want) "on" else "off"} " +
                        "(found it at its new address ${prefs.plugHost}).")
                } catch (_: Exception) {
                }
            }
            Log.w(TAG, "Charging control failed", e)
            note(prefs, "Battery ${b.percent}%. Couldn't reach the plug: ${e.message}", problem = true)
        }
    }

    private fun note(prefs: Prefs, text: String, quiet: Boolean = false, problem: Boolean = false): String {
        // A routine "nothing to change" doesn't replace a recent action or problem in the log.
        if (!quiet || prefs.chargeNote.isEmpty() || System.currentTimeMillis() - prefs.chargeNoteAt > 6 * 3600_000L) {
            prefs.chargeNote = text
            prefs.chargeNoteAt = System.currentTimeMillis()
        }
        prefs.chargeProblem = problem
        return text
    }

    /**
     * Sets the plug's own safety net once per address: back on [AUTO_ON_HOURS] after being
     * switched off, and on after a power cut.
     */
    fun ensureConfigured(ctx: Context) {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        if (prefs.plugConfiguredHost == prefs.plugHost) return
        val config = JSONObject()
            .put("auto_on", true)
            .put("auto_on_delay", AUTO_ON_HOURS * 3600.0)
            .put("auto_off", false)
            .put("initial_state", "on")
        rpc(prefs.plugHost, "Switch.SetConfig", JSONObject().put("id", 0).put("config", config))
        prefs.plugConfiguredHost = prefs.plugHost
    }

    /** Whether the plug is on now, as the plug itself reports it. */
    fun plugIsOn(host: String): Boolean =
        rpc(host, "Switch.GetStatus", JSONObject().put("id", 0)).optBoolean("output")

    // ---- Talking to the plug ----

    /** The plug answered, but with an error (so it isn't a question of finding it). */
    class PlugAnswered(msg: String) : IOException(msg)

    /** Only addresses on a home network are used, so the app never sends this anywhere else. */
    fun isHomeAddress(host: String): Boolean {
        val m = Regex("""(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})""").matchEntire(host.trim()) ?: return false
        val n = m.groupValues.drop(1).map { it.toInt() }
        if (n.any { it > 255 }) return false
        return n[0] == 10 || (n[0] == 172 && n[1] in 16..31) || (n[0] == 192 && n[1] == 168)
    }

    /**
     * One request to the plug's local RPC interface (POST /rpc). Uses a plain socket rather
     * than the app's normal HTTPS connection, because the plug only speaks plain HTTP on the
     * home network and the app otherwise refuses unencrypted connections.
     */
    fun rpc(host: String, method: String, params: JSONObject = JSONObject()): JSONObject {
        if (!isHomeAddress(host)) throw IOException("\"$host\" isn't a home network address (like 192.168.1.57)")
        val body = JSONObject().put("id", 1).put("method", method).put("params", params).toString().toByteArray()
        Socket().use { s ->
            s.connect(InetSocketAddress(host.trim(), 80), 4000)
            s.soTimeout = 6000
            val head = "POST /rpc HTTP/1.0\r\nHost: ${host.trim()}\r\nContent-Type: application/json\r\n" +
                "Content-Length: ${body.size}\r\nConnection: close\r\n\r\n"
            s.getOutputStream().apply { write(head.toByteArray()); write(body); flush() }
            val raw = s.getInputStream().readNBytesCompat(64 * 1024).toString(Charsets.UTF_8)
            val status = raw.substringBefore("\r\n").split(" ").getOrNull(1)?.toIntOrNull() ?: 0
            if (status == 401) {
                throw PlugAnswered("the plug has a password. In the Shelly app, turn off the plug's login protection.")
            }
            if (status !in 200..299) throw PlugAnswered("the plug answered with error $status")
            val json = try {
                JSONObject(raw.substringAfter("\r\n\r\n", ""))
            } catch (e: Exception) {
                throw PlugAnswered("the plug's answer couldn't be read (is it a Shelly Plus/Gen2 plug?)")
            }
            json.optJSONObject("error")?.let { throw PlugAnswered("the plug said: ${it.optString("message")}") }
            return json.optJSONObject("result") ?: JSONObject()
        }
    }

    private fun java.io.InputStream.readNBytesCompat(max: Int): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        val buf = ByteArray(4096)
        while (out.size() < max) {
            val n = read(buf)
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
        val found = java.util.concurrent.ConcurrentHashMap<String, Found>()
        val toResolve = java.util.concurrent.LinkedBlockingQueue<NsdServiceInfo>()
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
                        val ip = r.host?.hostAddress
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
        return found.values.toList()
    }

    /** If the plug isn't at its saved address, looks for it by name and saves the new address. */
    private fun rediscover(ctx: Context): Boolean {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        val name = prefs.plugName
        if (name.isBlank()) return false
        val match = discover(ctx, 6000).firstOrNull { it.name.equals(name, ignoreCase = true) } ?: return false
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
