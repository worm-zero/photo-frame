package app.photoframe

import android.annotation.SuppressLint
import android.content.Intent
import android.net.Uri
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.widget.EditText
import android.widget.FrameLayout
import androidx.lifecycle.lifecycleScope
import androidx.preference.Preference
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** One line for the main settings page. */
fun chargeSummary(app: FrameApp): String {
    val p = app.prefs
    val exempt = app.getSystemService(android.os.PowerManager::class.java)?.isIgnoringBatteryOptimizations(app.packageName) == true
    val b = Charger.battery(app)
    val level = b?.let { "Battery ${it.percent}%${if (it.onPower) ", charging" else ""}" } ?: "Battery level unknown"
    return when {
        !p.chargeEnabled -> "Off. $level"
        p.plugHost.isBlank() -> "On, but no plug set up yet. $level"
        p.chargeProblem -> "Problem: ${p.chargeNote}"
        !exempt -> "Needs permission to work in the background. Tap to fix. $level"
        else -> "On: charges from ${p.chargeLow}% to ${p.chargeHigh}%. $level"
    }
}

/** Settings for switching a Shelly plug on and off to keep the battery between two levels. */
class ChargeFragment : BaseSettingsFragment() {
    override val pageTitle = "Charging with a Shelly plug"

    private lateinit var status: Preference
    private lateinit var address: Preference
    private lateinit var findPlug: Preference
    private lateinit var lowPref: Preference
    private lateinit var highPref: Preference
    private lateinit var test: Preference
    private lateinit var battery: Preference

    override fun build() {
        category("Charging").apply {
            item(
                "How it works",
                "Plug the tablet's charger into a Shelly Plus Plug on the same Wi-Fi. The frame switches the " +
                    "plug on when the battery runs low and off when it's charged, so the battery isn't kept at " +
                    "100% all day. If the frame ever stops doing this, the plug switches itself back on after " +
                    "${Charger.AUTO_ON_HOURS} hours, and after a power cut.",
            )
            switch("chargeEnabled", "Control charging with the plug", null, false) { on ->
                Charger.schedule(requireContext(), 5_000L)
                if (!on && p.plugHost.isNotBlank()) {
                    // Turning control off: leave the plug on, so the tablet charges as normal.
                    plugOnAfterwards(p.plugHost, "Charging control is off, but the plug couldn't be switched back on")
                }
                refresh()
            }
            status = item("Status")
        }
        category("The plug").apply {
            findPlug = item("Find the plug", "Looks for Shelly plugs on the Wi-Fi") { find() }
            address = item("Plug address") { editAddress() }
            test = item("Test the plug", "Switch it off or on to check it works") { testPlug() }
        }
        category("Levels").apply {
            lowPref = item("Start charging at") { pickLevel(true) }
            highPref = item("Stop charging at") { pickLevel(false) }
        }
        category("Tablet").apply {
            battery = item("Let the frame work in the background") { allowBackground() }
        }
    }

    override fun refresh() {
        val ctx = requireContext()
        val b = Charger.battery(ctx)
        val level = b?.let { "Battery ${it.percent}%, ${if (it.onPower) "charging" else "not charging"}." } ?: "Battery level unknown."
        val pm0 = ctx.getSystemService(PowerManager::class.java)
        val exempt = pm0?.isIgnoringBatteryOptimizations(ctx.packageName) == true
        status.summary = when {
            !p.chargeEnabled -> "Off. $level"
            !exempt -> "Needs one more permission: tap \"Let the frame work in the background\" below, " +
                "or Android may stop the checks overnight. $level"
            p.plugHost.isBlank() -> "On, but no plug set up yet: tap Find the plug. $level"
            p.chargeNote.isNotEmpty() -> "$level\nLast: ${p.chargeNote} (${dateTime(p.chargeNoteAt)})"
            else -> "$level Checks every 5–15 minutes."
        }
        address.summary = when {
            p.plugHost.isBlank() -> "Not set. Tap Find the plug, or type its address"
            p.plugName.isNotBlank() -> "${p.plugHost} (${p.plugName})"
            else -> p.plugHost
        }
        lowPref.summary = "${p.chargeLow}%"
        highPref.summary = "${p.chargeHigh}%"
        test.isEnabled = p.plugHost.isNotBlank()
        val pm = ctx.getSystemService(PowerManager::class.java)
        battery.summary = if (pm?.isIgnoringBatteryOptimizations(ctx.packageName) == true) {
            "On: checks continue overnight"
        } else {
            "Off. Tap to allow, so Android doesn't stop the checks overnight"
        }
    }

    private fun setPlug(host: String, name: String) {
        val old = p.plugHost
        if (old.isNotBlank() && old != host) {
            // Leave the previous plug on, so whatever is in it isn't left without power.
            plugOnAfterwards(old, "The previous plug couldn't be switched back on")
        }
        p.plugHost = host
        p.plugName = name
        p.plugConfiguredHost = ""  // set the plug's own safety net at the next check
        p.chargeProblem = false
        p.chargeNote = ""
        Charger.schedule(requireContext(), 5_000L)
        refresh()
        if (host.isNotBlank() && name.isBlank()) {
            // Learn the plug's own name, so it can be found again if its address changes.
            lifecycleScope.launch {
                val id = withContext(Dispatchers.IO) { runCatching { Charger.deviceId(host) } }
                val got = id.getOrNull().orEmpty()
                if (got.isNotBlank() && p.plugHost == host) {
                    p.plugName = got
                } else if (id.isFailure && isAdded) {
                    toast("Saved, but no Shelly plug answered at $host: ${id.exceptionOrNull()?.message}")
                }
                if (isAdded) refresh()
            }
        }
    }

    /** Switches a plug on in the background; shows [failNote] if it can't. */
    private fun plugOnAfterwards(host: String, failNote: String) {
        val ctx = requireContext().applicationContext
        // Not tied to this page, so it finishes even if the page is closed.
        Thread {
            val r = runCatching { Charger.switchNow(host, true) }
            if (r.isFailure) {
                android.os.Handler(android.os.Looper.getMainLooper()).post {
                    android.widget.Toast.makeText(ctx, "$failNote: ${r.exceptionOrNull()?.message}", android.widget.Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }

    private fun find() {
        findPlug.summary = "Looking on the Wi-Fi (about 8 seconds)…"
        val ctx = requireContext().applicationContext
        lifecycleScope.launch {
            val found = withContext(Dispatchers.IO) { Charger.discover(ctx) }
            if (!isAdded) return@launch
            findPlug.summary = "Looks for Shelly plugs on the Wi-Fi"
            when (found.size) {
                0 -> MaterialAlertDialogBuilder(requireContext())
                    .setTitle("No Shelly plug found")
                    .setMessage("Check the plug is on the same Wi-Fi as the tablet (it should work in the Shelly app), " +
                        "or type its address instead: it's in the Shelly app under the plug's settings, Device information.")
                    .setPositiveButton("Type the address") { _, _ -> editAddress() }
                    .setNegativeButton("Cancel", null)
                    .show()
                else -> MaterialAlertDialogBuilder(requireContext())
                    .setTitle(if (found.size == 1) "Use this plug?" else "Which plug charges the tablet?")
                    .setItems(found.map { "${it.name}\n${it.host}" }.toTypedArray()) { _, which ->
                        // The announced name is normally the plug's own id; the frame confirms it later.
                        setPlug(found[which].host, found[which].name)
                        toast("Plug set. Test it below to check.")
                    }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }
    }

    private fun editAddress() {
        val input = EditText(requireContext()).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            hint = "e.g. 192.168.1.57"
            setText(p.plugHost)
        }
        val box = FrameLayout(requireContext()).apply {
            val pad = (20 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad / 2, pad, 0)
            addView(input)
        }
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("Plug address")
            .setMessage("In the Shelly app: the plug's settings, Device information, IP address.")
            .setView(box)
            .setPositiveButton("Save") { _, _ ->
                val host = input.text.toString().trim()
                when {
                    host.isEmpty() -> setPlug("", "")
                    Charger.isHomeAddress(host) -> setPlug(host, "")
                    else -> toast("That doesn't look like a home network address (like 192.168.1.57).")
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun testPlug() {
        val host = p.plugHost
        test.summary = "Asking the plug…"
        lifecycleScope.launch {
            val on = withContext(Dispatchers.IO) { runCatching { Charger.plugIsOn(host) } }
            if (!isAdded) return@launch
            test.summary = "Switch it off or on to check it works"
            on.onFailure {
                toast("Couldn't reach the plug: ${it.message}")
                return@launch
            }
            val isOn = on.getOrThrow()
            MaterialAlertDialogBuilder(requireContext())
                .setTitle("The plug is ${if (isOn) "on" else "off"}")
                .setMessage("Switch it ${if (isOn) "off" else "on"}? The tablet should show it " +
                    "${if (isOn) "stops" else "starts"} charging within a few seconds. Afterwards the frame " +
                    "switches it as usual when the battery reaches ${p.chargeLow}% or ${p.chargeHigh}% " +
                    "(after switching off, the plug switches itself back on within ${Charger.AUTO_ON_HOURS} hours).")
                .setPositiveButton("Switch ${if (isOn) "off" else "on"}") { _, _ -> switchPlug(host, !isOn) }
                .setNegativeButton("Cancel", null)
                .show()
        }
    }

    private fun switchPlug(host: String, on: Boolean) {
        val ctx = requireContext().applicationContext
        test.summary = "Switching the plug ${if (on) "on" else "off"}…"
        lifecycleScope.launch {
            val r = withContext(Dispatchers.IO) { runCatching { Charger.switchNow(host, on) } }
            if (!isAdded) return@launch
            test.summary = "Switch it off or on to check it works"
            r.onFailure { toast("Couldn't switch the plug: ${it.message}"); return@launch }
            // Give the tablet up to 15 seconds to notice the power change.
            var b = Charger.battery(ctx)
            for (i in 0 until 15) {
                if (b == null || b.onPower == on) break
                delay(1000)
                b = Charger.battery(ctx)
            }
            if (!isAdded) return@launch
            toast(when {
                b == null -> "Done."
                b.onPower == on -> "It works: the tablet is ${if (on) "now charging" else "no longer charging"}."
                else -> "The plug switched ${if (on) "on" else "off"}, but the tablet ${if (on) "isn't charging" else "is still charging"}. " +
                    "Is the tablet's charger in this plug?"
            })
            refresh()
        }
    }

    private fun pickLevel(low: Boolean) {
        val options = if (low) intArrayOf(20, 25, 30, 35, 40, 50) else intArrayOf(60, 70, 75, 80, 85, 90)
        val current = options.indexOfFirst { it == if (low) p.chargeLow else p.chargeHigh }
        MaterialAlertDialogBuilder(requireContext())
            .setTitle(if (low) "Start charging when the battery falls to" else "Stop charging when the battery reaches")
            .setSingleChoiceItems(options.map { "$it%" }.toTypedArray(), current) { d, which ->
                if (low) p.chargeLow = options[which] else p.chargeHigh = options[which]
                d.dismiss()
                Charger.schedule(requireContext(), 5_000L)
                refresh()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    @SuppressLint("BatteryLife")  // not a Play Store app; the frame needs this to work overnight
    private fun allowBackground() {
        val ctx = requireContext()
        try {
            // A one-tap "Allow" from Android.
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${ctx.packageName}")))
        } catch (_: Exception) {
            // Otherwise the list, where Photo Frame can be set to "Don't optimise" / "Unrestricted".
            open(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }
    }
}
