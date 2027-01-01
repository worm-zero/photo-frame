package app.photoframe

import android.app.admin.DevicePolicyManager
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import androidx.preference.EditTextPreference
import androidx.preference.Preference
import androidx.preference.PreferenceCategory
import androidx.preference.PreferenceFragmentCompat
import androidx.preference.PreferenceGroup
import androidx.preference.SwitchPreferenceCompat
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.timepicker.MaterialTimePicker
import com.google.android.material.timepicker.TimeFormat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.Dispatchers
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Settings, in the standard Android style: a main screen of grouped options, with
 * "Account" and "Photo list" on their own sub-pages. Switches read and write the same
 * stored values as [Prefs], so nothing is lost when moving from the old settings page.
 */
class SettingsActivity : AppCompatActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        supportActionBar?.setDisplayHomeAsUpEnabled(true)
        if (savedInstanceState == null) {
            supportFragmentManager.beginTransaction()
                .replace(android.R.id.content, MainSettingsFragment())
                .commit()
        }
    }

    /** Opens a sub-page; the back arrow returns to the previous one. */
    fun openPage(page: PreferenceFragmentCompat) {
        supportFragmentManager.beginTransaction()
            .replace(android.R.id.content, page)
            .addToBackStack(null)
            .commit()
    }

    override fun onSupportNavigateUp(): Boolean {
        if (!supportFragmentManager.popBackStackImmediate()) finish()
        return true
    }
}

/** Shared helpers for building each settings page in code. */
abstract class BaseSettingsFragment : PreferenceFragmentCompat() {

    protected val app: FrameApp get() = requireActivity().application as FrameApp
    protected val p: Prefs get() = app.prefs

    /** Title shown in the bar at the top of this page. */
    abstract val pageTitle: String

    /** Adds this page's options to [preferenceScreen]. */
    abstract fun build()

    /** Updates summaries to show the current state. Called whenever the page is shown. */
    open fun refresh() {}

    override fun onCreatePreferences(savedInstanceState: Bundle?, rootKey: String?) {
        // Use the same stored settings as the rest of the app.
        preferenceManager.sharedPreferencesName = "frame"
        preferenceScreen = preferenceManager.createPreferenceScreen(requireContext())
        build()
    }

    override fun onResume() {
        super.onResume()
        requireActivity().title = pageTitle
        refresh()
    }

    // ---- Building blocks ----

    protected fun category(title: String): PreferenceCategory {
        val c = PreferenceCategory(requireContext())
        c.title = title
        c.isIconSpaceReserved = false
        preferenceScreen.addPreference(c)
        return c
    }

    protected fun PreferenceGroup.item(
        title: String,
        summary: String? = null,
        onClick: (() -> Unit)? = null,
    ): Preference {
        val item = Preference(requireContext())
        item.title = title
        item.summary = summary
        item.isIconSpaceReserved = false
        item.isPersistent = false
        if (onClick != null) {
            item.setOnPreferenceClickListener { onClick(); true }
        } else {
            item.isSelectable = false
        }
        addPreference(item)
        return item
    }

    /** An on/off switch stored under [key]. [onChange] runs after the new value is saved. */
    protected fun PreferenceGroup.switch(
        key: String,
        title: String,
        summary: String?,
        default: Boolean,
        onChange: (Boolean) -> Unit = {},
    ): SwitchPreferenceCompat {
        val s = SwitchPreferenceCompat(requireContext())
        s.key = key
        s.title = title
        s.summary = summary
        s.setDefaultValue(default)
        s.isIconSpaceReserved = false
        s.setOnPreferenceChangeListener { _, value ->
            // Save now, so anything reading the setting in onChange sees the new value.
            preferenceManager.sharedPreferences?.edit()?.putBoolean(key, value as Boolean)?.commit()
            onChange(value as Boolean)
            true
        }
        addPreference(s)
        return s
    }

    protected fun open(intent: Intent) {
        try {
            startActivity(intent)
        } catch (_: Exception) {
            toast("This tablet doesn't offer that setting.")
        }
    }

    protected fun toast(msg: String) = Toast.makeText(requireContext(), msg, Toast.LENGTH_LONG).show()

    protected fun openPage(page: PreferenceFragmentCompat) = (requireActivity() as SettingsActivity).openPage(page)

    protected fun dateTime(millis: Long): String =
        SimpleDateFormat("d MMM yyyy, HH:mm", Locale.UK).format(Date(millis))

    protected fun count(n: Int): String = "%,d".format(n)
}

// =====================================================================================
// Main page
// =====================================================================================

class MainSettingsFragment : BaseSettingsFragment() {
    override val pageTitle = "Photo Frame settings"

    private lateinit var account: Preference
    private lateinit var photos: Preference
    private lateinit var interval: Preference
    private lateinit var onThisDay: Preference
    private lateinit var onAt: Preference
    private lateinit var offAt: Preference
    private lateinit var screenOff: Preference
    private lateinit var wake: Preference
    private lateinit var checkUpdate: Preference
    private lateinit var installs: Preference
    private lateinit var version: Preference
    private lateinit var home: Preference
    private lateinit var charging: Preference

    override fun build() {
        category("OneDrive").apply {
            account = item("Account") { openPage(AccountFragment()) }
            photos = item("Photo list") { openPage(PhotoListFragment()) }
        }

        category("Slideshow").apply {
            interval = item("Time per photo") { pickInterval() }
            switch(
                "monthOnly", "This month in past years",
                "Only show photos taken in the current month, from every year", false,
            ) {
                app.queue.dropReady()
                refresh()
            }
            onThisDay = item("On this day photos") { pickOnThisDay() }
            switch("fillScreen", "Fill the screen", "Crops the edges of some photos", false)
            switch("showDate", "Show the date", "Shows when each photo was taken", true)
            switch(
                "showCaptions", "Show event names",
                "Shows where a photo came from above the date, from its folder name (set in the review tool)", true,
            )
        }

        category("Screen schedule").apply {
            switch(
                "scheduleEnabled", "Turn the screen off overnight",
                "Off at bedtime, back on in the morning", true,
            ) {
                Scheduler.scheduleNextWake(requireContext())
                refresh()
            }
            onAt = item("Screen on at") { pickTime(true) }
            offAt = item("Screen off at") { pickTime(false) }
            screenOff = item("Instant screen-off at bedtime") { requestAdmin() }
            wake = item("Wake up and restart by itself") {
                open(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:${requireContext().packageName}")))
            }
            if (Build.VERSION.SDK_INT in 31..32) {
                item("Exact alarms", "Needed for the morning wake-up on this Android version") {
                    open(Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, Uri.parse("package:${requireContext().packageName}")))
                }
            }
            item(
                "Tips",
                "Set the tablet's screen lock to None so the morning wake-up isn't blocked, " +
                    "and its screen timeout to 1–2 minutes.",
            )
        }

        category("App updates").apply {
            switch(
                "autoUpdate", "Install updates automatically",
                "Checks twice a day while the slideshow is showing", true,
            )
            checkUpdate = item("Check for an update now") { checkForUpdate() }
            installs = item("Allow installing updates") {
                open(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${requireContext().packageName}")))
            }
            version = item("Version")
        }

        category("Tablet").apply {
            home = item("Home screen") { open(Intent(Settings.ACTION_HOME_SETTINGS)) }
            charging = item("Charging with a Shelly plug") { openPage(ChargeFragment()) }
            item("Battery", "Open the tablet's battery settings") { open(Intent(Intent.ACTION_POWER_USAGE_SUMMARY)) }
            item("Android settings", "Open the tablet's own settings") { open(Intent(Settings.ACTION_SETTINGS)) }
            item("Restart Photo Frame", "Closes and reopens the app, e.g. if something seems stuck") { restartApp() }
        }
    }

    /** Restarts the app: as it's the home screen, it can't be swiped away like other apps. */
    private fun restartApp() {
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("Restart Photo Frame?")
            .setMessage("The app closes and opens again in a few seconds.")
            .setPositiveButton("Restart") { _, _ ->
                val ctx = requireContext().applicationContext
                val isHome = ctx.packageManager.resolveActivity(
                    Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME),
                    PackageManager.MATCH_DEFAULT_ONLY,
                )?.activityInfo?.packageName == ctx.packageName
                if (!isHome) {
                    // As the home screen, Android reopens it by itself once the app has closed.
                    val launch = ctx.packageManager.getLaunchIntentForPackage(ctx.packageName)?.component
                    if (launch == null) {
                        toast("Couldn't restart the app.")
                        return@setPositiveButton
                    }
                    ctx.startActivity(Intent.makeRestartActivityTask(launch))
                } else {
                    // Closes Settings too, so the frame comes back rather than this page.
                    requireActivity().finishAffinity()
                }
                // A moment for settings still being saved to reach the disk.
                android.os.Handler(android.os.Looper.getMainLooper()).postDelayed({ Runtime.getRuntime().exit(0) }, 500)
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    override fun refresh() {
        val ctx = requireContext()
        account.summary = when {
            p.clientId.isBlank() -> "Not set up"
            app.auth.isSignedIn -> "Signed in to OneDrive"
            else -> "Not signed in. Tap to sign in"
        }
        photos.summary = photoListSummary(app)
        interval.summary = intervalLabel(p.intervalSec)
        onThisDay.summary = onThisDayLabel(p.onThisDayEvery)
        onAt.summary = hhmm(p.onMinutes)
        offAt.summary = hhmm(p.offMinutes)
        onAt.isEnabled = p.scheduleEnabled
        offAt.isEnabled = p.scheduleEnabled

        val dpm = ctx.getSystemService(DevicePolicyManager::class.java)
        val admin = dpm?.isAdminActive(ComponentName(ctx, AdminReceiver::class.java)) == true
        screenOff.summary = if (admin) "On" else "Off. Tap to allow (otherwise the normal screen timeout is used)"
        wake.summary = if (Settings.canDrawOverlays(ctx)) "On" else "Off. Tap to allow \"Display over other apps\""
        installs.summary = if (ctx.packageManager.canRequestPackageInstalls()) "On" else "Off. Tap to allow"
        checkUpdate.summary = p.updateNote.ifEmpty { "Not checked yet" }
        version.summary = "Build ${BuildConfig.VERSION_CODE}. ${Updater.details(ctx)}"

        charging.summary = chargeSummary(app)

        val isHome = ctx.packageManager.resolveActivity(
            Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME),
            PackageManager.MATCH_DEFAULT_ONLY,
        )?.activityInfo?.packageName == ctx.packageName
        home.summary = if (isHome) {
            "Photo Frame is the home screen. Tap to change"
        } else {
            "Photo Frame isn't the home screen. Tap to choose it"
        }
    }

    private fun onThisDayLabel(every: Int): String = when (every) {
        0 -> "Off"
        5 -> "Often: about 1 photo in 5 is from today's date in an earlier year"
        else -> "Sometimes: about 1 photo in $every is from today's date in an earlier year"
    }

    private fun pickOnThisDay() {
        val options = intArrayOf(0, 10, 5)
        val labels = arrayOf("Off", "Sometimes (about 1 in 10)", "Often (about 1 in 5)")
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("On this day photos")
            .setSingleChoiceItems(labels, options.indexOfFirst { it == p.onThisDayEvery }) { d, which ->
                p.onThisDayEvery = options[which]
                app.queue.dropReady()
                d.dismiss()
                refresh()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun pickInterval() {
        val options = intArrayOf(10, 20, 30, 60, 120, 300, 600)
        val labels = options.map { intervalLabel(it) }.toTypedArray()
        val current = options.indexOfFirst { it == p.intervalSec }
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("Time per photo")
            .setSingleChoiceItems(labels, current) { d, which ->
                p.intervalSec = options[which]
                d.dismiss()
                refresh()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun pickTime(on: Boolean) {
        val minutes = if (on) p.onMinutes else p.offMinutes
        val picker = MaterialTimePicker.Builder()
            .setTimeFormat(TimeFormat.CLOCK_24H)
            .setHour(minutes / 60)
            .setMinute(minutes % 60)
            .setTitleText(if (on) "Screen on at" else "Screen off at")
            .build()
        picker.addOnPositiveButtonClickListener {
            val value = picker.hour * 60 + picker.minute
            if (on) p.onMinutes = value else p.offMinutes = value
            Scheduler.scheduleNextWake(requireContext())
            refresh()
        }
        picker.show(childFragmentManager, "time")
    }

    private fun requestAdmin() {
        val ctx = requireContext()
        open(
            Intent(DevicePolicyManager.ACTION_ADD_DEVICE_ADMIN)
                .putExtra(DevicePolicyManager.EXTRA_DEVICE_ADMIN, ComponentName(ctx, AdminReceiver::class.java))
                .putExtra(
                    DevicePolicyManager.EXTRA_ADD_EXPLANATION,
                    "Lets Photo Frame switch the screen off at your chosen bedtime.",
                ),
        )
    }

    private fun checkForUpdate() {
        checkUpdate.summary = "Checking GitHub for a newer build…"
        val ctx = requireContext().applicationContext
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) { Updater.checkAndInstall(ctx) }
            if (isAdded) {
                refresh()
                toast(result)
            }
        }
    }

    private fun hhmm(minutes: Int) = "%02d:%02d".format(minutes / 60, minutes % 60)

    private fun intervalLabel(seconds: Int): String = when {
        seconds < 60 -> "$seconds seconds"
        seconds == 60 -> "1 minute"
        seconds % 60 == 0 -> "${seconds / 60} minutes"
        else -> "$seconds seconds"
    }
}

/** One-line summary of the photo list, shared by the main page and the Photo list page. */
fun photoListSummary(app: FrameApp): String {
    val lib = app.library
    val extras = listOfNotNull(
        if (lib.hiddenCount > 0) "%,d hidden".format(lib.hiddenCount) else null,
        if (lib.cloudHiddenCount > 0) "%,d hidden by the review tool".format(lib.cloudHiddenCount) else null,
        if (lib.extraDatesCount > 0) "%,d dated by the review tool".format(lib.extraDatesCount) else null,
        if (lib.captionsCount > 0) "%,d with event names".format(lib.captionsCount) else null,
        if (lib.rotatedCount > 0) "%,d rotated".format(lib.rotatedCount) else null,
    ).joinToString(", ").let { if (it.isEmpty()) "" else " ($it)" }
    if (!app.prefs.monthOnly) return "%,d photos$extras".format(lib.size)
    val month = SimpleDateFormat("MMMM", Locale.UK).format(Date())
    val m = lib.monthCount
    return if (m > 0) {
        "%,d photos$extras. Showing the %,d taken in %s".format(lib.total, m, month)
    } else {
        "%,d photos$extras. None dated %s, so showing them all".format(lib.total, month)
    }
}

// =====================================================================================
// Account page
// =====================================================================================

class AccountFragment : BaseSettingsFragment() {
    override val pageTitle = "Account"

    private lateinit var status: Preference
    private lateinit var signIn: Preference
    private lateinit var signOut: Preference
    private var signInJob: Job? = null

    override fun build() {
        category("OneDrive").apply {
            status = item("Status")
            signIn = item("Sign in") { signIn() }
            signOut = item("Sign out", "Photo Frame will stop updating from OneDrive") {
                MaterialAlertDialogBuilder(requireContext())
                    .setTitle("Sign out of OneDrive?")
                    .setMessage("The frame will keep showing the photos it has stored, but won't fetch any more until you sign in again.")
                    .setPositiveButton("Sign out") { _, _ ->
                        app.auth.signOut()
                        refresh()
                    }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }
        category("Advanced").apply {
            val id = EditTextPreference(requireContext())
            id.key = "clientId"
            id.title = "Microsoft app ID"
            id.dialogTitle = "Application (client) ID"
            id.setDefaultValue(BuildConfig.DEFAULT_CLIENT_ID)
            id.isIconSpaceReserved = false
            id.summaryProvider = Preference.SummaryProvider<EditTextPreference> { pref ->
                pref.text?.takeIf { it.isNotBlank() } ?: "Not set"
            }
            addPreference(id)
        }
    }

    override fun refresh() {
        val signedIn = app.auth.isSignedIn
        status.summary = when {
            p.clientId.isBlank() -> "Not set up: enter the Microsoft app ID below, then sign in."
            signedIn && p.lastRenewed > 0 ->
                "Signed in. Sign-in renewed ${p.renewals} time(s), last on ${dateTime(p.lastRenewed)}."
            signedIn -> "Signed in. Not renewed yet (it renews about once an hour)."
            p.signOutNote.isNotEmpty() -> "Not signed in. Last sign-out: ${p.signOutNote}"
            else -> "Not signed in."
        }
        signIn.title = if (signedIn) "Sign in again" else "Sign in"
        signIn.summary = if (signedIn) "Only needed if photos stop updating" else "Uses a code you enter on your phone"
        signOut.isVisible = signedIn
    }

    override fun onDestroy() {
        signInJob?.cancel()
        super.onDestroy()
    }

    private fun signIn() {
        if (p.clientId.isBlank()) {
            toast("Enter the Microsoft app ID first.")
            return
        }
        signInJob?.cancel()
        val ctx = requireContext()
        val message = TextView(ctx).apply {
            textSize = 17f
            val pad = (24 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad / 2, pad, 0)
            text = "Contacting Microsoft…"
        }
        val dialog = MaterialAlertDialogBuilder(ctx)
            .setTitle("Sign in to OneDrive")
            .setView(message)
            .setNegativeButton("Close") { _, _ -> signInJob?.cancel() }
            .setCancelable(false)
            .show()

        signInJob = lifecycleScope.launch {
            try {
                val dc = withContext(Dispatchers.IO) { app.auth.startDeviceCode() }
                message.text = "On your phone or computer, go to\n\n${dc.verificationUri}\n\n" +
                    "and enter this code:\n\n${dc.userCode}\n\n" +
                    "Then sign in with your personal Microsoft account and allow access."
                var waitMs = dc.intervalSec * 1000L
                while (isActive && System.currentTimeMillis() < dc.expiresAt) {
                    delay(waitMs)
                    when (withContext(Dispatchers.IO) { app.auth.poll(dc) }) {
                        Auth.Poll.DONE -> {
                            dialog.dismiss()
                            toast("Signed in")
                            refresh()
                            return@launch
                        }
                        Auth.Poll.SLOW_DOWN -> waitMs += 5_000L
                        Auth.Poll.PENDING -> Unit
                    }
                }
                message.text = "The code has expired. Close this and try again."
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                message.text = "Sign-in failed:\n\n${e.message}"
            }
        }
    }
}

// =====================================================================================
// Photo list page
// =====================================================================================

class PhotoListFragment : BaseSettingsFragment() {
    override val pageTitle = "Photo list"

    private lateinit var status: Preference
    private lateinit var checkNow: Preference
    private lateinit var undoRotations: Preference
    private lateinit var unhide: Preference
    private lateinit var hiddenList: Preference
    private var busy = false

    override fun build() {
        category("Your photos").apply {
            status = item("Photos")
            item("Photos by month", "How many photos each month has to choose from") { showByMonth() }
            checkNow = item("Check for new photos now", "Picks up photos added or deleted in OneDrive") {
                sync(fromScratch = false)
            }
            item(
                "Rebuild the photo list from scratch",
                "Only needed if something looks wrong. Takes a few minutes",
            ) {
                MaterialAlertDialogBuilder(requireContext())
                    .setTitle("Rebuild the photo list?")
                    .setMessage("This re-reads your whole Pictures folder in OneDrive. The slideshow carries on meanwhile.")
                    .setPositiveButton("Rebuild") { _, _ -> sync(fromScratch = true) }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
            item("Photo list report", "What the last scan found, and what it left out") { showReport() }
        }

        category("Which photos").apply {
            switch(
                "cameraOnly", "Camera photos only",
                "Skips screenshots, downloads and saved images", false,
            ) {
                app.queue.dropReady()
                refresh()
            }
        }

        category("Changes made on the frame").apply {
            undoRotations = item("Undo all rotations") {
                app.library.resetRotations()
                toast("Photos will be shown the way they are stored in OneDrive.")
                refresh()
            }
            hiddenList = item("Hidden on this frame", "See which photos are hidden, and show any again") {
                openPage(HiddenPhotosFragment())
            }
            unhide = item("Unhide all hidden photos") {
                app.library.unhideAll()
                toast("All hidden photos will be shown again.")
                refresh()
            }
        }
    }

    override fun refresh() {
        if (!busy) {
            val last = p.lastSync
            status.summary = photoListSummary(app) +
                (if (last > 0) ". Last updated ${dateTime(last)}" else "") +
                (if (p.extraDatesNote.isNotEmpty()) ".\n${p.extraDatesNote}" else "")
        }
        checkNow.isEnabled = app.auth.isSignedIn && !busy
        val r = app.library.rotatedCount
        undoRotations.summary = if (r > 0) "${count(r)} photo(s) rotated on the frame" else "No photos rotated"
        undoRotations.isEnabled = r > 0
        val h = app.library.hiddenCount
        unhide.summary = if (h > 0) "${count(h)} photo(s) hidden on the frame" else "No photos hidden on the frame"
        unhide.isEnabled = h > 0
        hiddenList.isEnabled = h > 0
    }

    private fun showByMonth() {
        val c = app.library.countByMonth()
        val names = java.text.DateFormatSymbols(java.util.Locale.UK).months
        val shown = c.sum()
        val text = buildString {
            for (m in 1..12) append("${names[m - 1]}: ${"%,d".format(c[m])}\n")
            append("\nNo month known: ${"%,d".format(c[0])}")
            append("\nTotal: ${"%,d".format(shown)}")
            if (p.cameraOnly) append("\n\nCounting camera photos only, as set below.")
            append("\nHidden photos aren't counted.")
        }
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("Photos by month")
            .setMessage(text)
            .setPositiveButton("OK", null)
            .show()
    }

    private fun sync(fromScratch: Boolean) {
        if (!app.auth.isSignedIn) {
            toast("Sign in first (Settings › Account).")
            return
        }
        if (fromScratch) p.deltaLink = null
        busy = true
        status.summary = "Updating the photo list…"
        refresh()
        lifecycleScope.launch {
            try {
                withContext(Dispatchers.IO) {
                    app.library.sync { n ->
                        activity?.runOnUiThread {
                            if (isAdded) status.summary = "Updating the photo list… ${count(n)} photos so far"
                        }
                    }
                    app.queue.prune()
                }
                busy = false
                if (isAdded) refresh()
            } catch (e: CancellationException) {
                busy = false
                throw e
            } catch (e: Exception) {
                busy = false
                if (isAdded) {
                    refresh()
                    status.summary = "Update failed: ${e.message}"
                }
            }
        }
    }

    private fun showReport() {
        val ctx = requireContext()
        val report = p.syncReport.ifEmpty {
            "No report yet. Use \"Rebuild the photo list from scratch\", wait for it to finish, then try again."
        }
        val body = TextView(ctx).apply {
            text = report
            textSize = 13f
            setTextIsSelectable(true)
            val pad = (24 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad / 2, pad, 0)
        }
        MaterialAlertDialogBuilder(ctx)
            .setTitle("Photo list report")
            .setView(ScrollView(ctx).apply { addView(body) })
            .setPositiveButton("Copy") { _, _ ->
                ctx.getSystemService(ClipboardManager::class.java)
                    ?.setPrimaryClip(ClipData.newPlainText("Photo list report", report))
                toast("Copied. Paste it into your chat with Claude.")
            }
            .setNegativeButton("Close", null)
            .show()
    }
}
