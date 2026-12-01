package app.photoframe

import android.app.Activity
import android.app.AlertDialog
import android.app.TimePickerDialog
import android.app.admin.DevicePolicyManager
import android.content.ComponentName
import android.content.Intent
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.DateFormat
import java.util.Date
import java.util.Locale

class SettingsActivity : Activity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var app: FrameApp
    private lateinit var clientField: EditText
    private lateinit var intervalField: EditText
    private lateinit var accountStatus: TextView
    private lateinit var libraryStatus: TextView
    private lateinit var updateStatus: TextView
    private lateinit var signInButton: Button
    private lateinit var signOutButton: Button
    private lateinit var adminButton: Button
    private lateinit var wakeButton: Button
    private lateinit var installButton: Button
    private lateinit var homeButton: Button
    private var signInJob: Job? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        app = application as FrameApp
        val p = app.prefs

        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(24), dp(16), dp(24), dp(48))
        }
        setContentView(ScrollView(this).apply { addView(col) })

        // OneDrive
        col.addView(heading("OneDrive"))
        col.addView(label("Application (client) ID from your Microsoft app registration"))
        clientField = EditText(this).apply {
            isSingleLine = true
            hint = "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
            setText(p.clientId)
        }
        col.addView(clientField)
        accountStatus = note("")
        col.addView(accountStatus)
        signInButton = button("") {
            p.clientId = clientField.text.toString()
            signIn()
        }
        col.addView(signInButton)
        signOutButton = button("Sign out of OneDrive") {
            app.auth.signOut()
            refreshStatus()
        }
        col.addView(signOutButton)
        libraryStatus = note("")
        col.addView(libraryStatus)
        col.addView(button("Check for new photos now") { syncNow(fromScratch = false) })
        col.addView(button("Rebuild the photo list from scratch") { syncNow(fromScratch = true) })
        col.addView(button("Show the photo list report") { showReport() })
        col.addView(button("Undo all rotations made on the frame") {
            app.library.resetRotations()
            toast("Photos will be shown the way they are stored in OneDrive.")
            refreshStatus()
        })
        col.addView(button("Unhide all hidden photos") {
            app.library.unhideAll()
            toast("All hidden photos will be shown again.")
            refreshStatus()
        })
        col.addView(toggle("Camera photos only (skips screenshots, downloads and saved images)", p.cameraOnly) {
            p.cameraOnly = it
            refreshStatus()
        })

        // Slideshow
        col.addView(heading("Slideshow"))
        col.addView(label("Seconds per photo"))
        intervalField = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(p.intervalSec.toString())
        }
        col.addView(intervalField)
        col.addView(toggle("Only photos taken in the current month, from every year", p.monthOnly) {
            p.monthOnly = it
            app.queue.dropReady()
            refreshStatus()
        })
        col.addView(toggle("Fill the screen (crops the edges of some photos)", p.fillScreen) { p.fillScreen = it })
        col.addView(toggle("Show the date each photo was taken", p.showDate) { p.showDate = it })

        // Schedule
        col.addView(heading("Screen schedule"))
        col.addView(toggle("Turn the screen off overnight", p.scheduleEnabled) {
            p.scheduleEnabled = it
            Scheduler.scheduleNextWake(this)
        })
        col.addView(timeButton("Screen on at", { p.onMinutes }) { p.onMinutes = it })
        col.addView(timeButton("Screen off at", { p.offMinutes }) { p.offMinutes = it })
        col.addView(
            note(
                "For the morning wake-up to work, set the tablet's screen lock to None " +
                    "(Android settings > Security). Without instant screen-off, the screen goes " +
                    "off at bedtime after the tablet's normal screen timeout, so set that to 1 or 2 minutes.",
            ),
        )
        adminButton = button("") { requestAdmin() }
        col.addView(adminButton)
        wakeButton = button("") {
            open(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName")))
        }
        col.addView(wakeButton)
        if (Build.VERSION.SDK_INT in 31..32) {
            col.addView(button("Allow exact alarms") {
                open(Intent(Settings.ACTION_REQUEST_SCHEDULE_EXACT_ALARM, Uri.parse("package:$packageName")))
            })
        }

        // App updates
        col.addView(heading("App updates"))
        updateStatus = note("")
        col.addView(updateStatus)
        col.addView(toggle("Install updates automatically (checks twice a day)", p.autoUpdate) { p.autoUpdate = it })
        col.addView(button("Check for an update now") { checkForUpdate() })
        installButton = button("") {
            open(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName")))
        }
        col.addView(installButton)

        // Tablet
        col.addView(heading("Tablet"))
        homeButton = button("") { open(Intent(Settings.ACTION_HOME_SETTINGS)) }
        col.addView(homeButton)
        col.addView(button("Battery settings") { open(Intent(Intent.ACTION_POWER_USAGE_SUMMARY)) })
        col.addView(button("Open Android settings") { open(Intent(Settings.ACTION_SETTINGS)) })
        col.addView(note("Photo Frame version ${BuildConfig.VERSION_NAME}"))
        col.addView(button("Back to the slideshow") { finish() })
    }

    override fun onResume() {
        super.onResume()
        refreshStatus()
    }

    override fun onPause() {
        super.onPause()
        app.prefs.clientId = clientField.text.toString()
        intervalField.text.toString().toIntOrNull()?.let { app.prefs.intervalSec = it.coerceIn(5, 3600) }
    }

    override fun onDestroy() {
        super.onDestroy()
        scope.cancel()
    }

    private fun refreshStatus() {
        val p = app.prefs
        val when_ = java.text.SimpleDateFormat("d MMM yyyy HH:mm", Locale.UK)
        accountStatus.text = when {
            p.clientId.isBlank() -> "Not set up: paste the client ID above, then sign in."
            app.auth.isSignedIn -> {
                val renewed = if (p.lastRenewed > 0) {
                    " Sign-in renewed ${p.renewals} time(s), last on ${when_.format(Date(p.lastRenewed))}."
                } else {
                    " Sign-in not renewed yet (it renews about once an hour)."
                }
                "Signed in to OneDrive.$renewed"
            }
            p.signOutNote.isNotEmpty() -> "Not signed in. Last sign-out: ${p.signOutNote}"
            else -> "Not signed in."
        }
        refreshPermissionButtons()
        val signedIn = app.auth.isSignedIn
        signInButton.text = if (signedIn) "Signed in to OneDrive (tap to sign in again)" else "Sign in to OneDrive"
        signOutButton.visibility = if (signedIn) View.VISIBLE else View.GONE
        updateStatus.text = "Installed: build ${BuildConfig.VERSION_CODE}. ${Updater.details(this)}" +
            if (p.updateNote.isNotEmpty()) "\nLatest: ${p.updateNote}" else ""
        val last = app.prefs.lastSync
        val hiddenNote = listOfNotNull(
            if (app.library.hiddenCount > 0) "%,d hidden".format(app.library.hiddenCount) else null,
            if (app.library.rotatedCount > 0) "%,d rotated".format(app.library.rotatedCount) else null,
        ).joinToString(", ").let { if (it.isEmpty()) "" else " ($it)" }
        val monthName = java.text.SimpleDateFormat("MMMM", Locale.UK).format(Date())
        val count = if (p.monthOnly) {
            val m = app.library.monthCount
            if (m > 0) {
                "%,d photos in the list$hiddenNote; showing the %,d taken in %s".format(app.library.total, m, monthName)
            } else {
                "%,d photos in the list$hiddenNote; none dated %s, so showing them all".format(app.library.total, monthName)
            }
        } else {
            "%,d photos available$hiddenNote".format(app.library.size)
        }
        libraryStatus.text = if (last > 0) {
            val fmt = DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT, Locale.UK)
            "$count. List last updated ${fmt.format(Date(last))}."
        } else {
            "$count."
        }
    }

    private fun signIn() {
        if (app.prefs.clientId.isBlank()) {
            toast("Paste the Application (client) ID first.")
            return
        }
        signInJob?.cancel()
        val message = TextView(this).apply {
            textSize = 18f
            setPadding(dp(24), dp(16), dp(24), dp(8))
            text = "Contacting Microsoft…"
        }
        val dialog = AlertDialog.Builder(this)
            .setTitle("Sign in to OneDrive")
            .setView(message)
            .setNegativeButton("Close") { _, _ -> signInJob?.cancel() }
            .setCancelable(false)
            .show()

        signInJob = scope.launch {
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
                            refreshStatus()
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

    private fun syncNow(fromScratch: Boolean) {
        if (!app.auth.isSignedIn) {
            toast("Sign in first.")
            return
        }
        if (fromScratch) app.prefs.deltaLink = null
        libraryStatus.text = "Updating the photo list…"
        scope.launch {
            try {
                withContext(Dispatchers.IO) {
                    app.library.sync { n ->
                        runOnUiThread { libraryStatus.text = "Updating the photo list… %,d photos".format(n) }
                    }
                    app.queue.prune()
                }
                refreshStatus()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                libraryStatus.text = "Update failed: ${e.message}"
            }
        }
    }

    private fun showReport() {
        val report = app.prefs.syncReport.ifEmpty {
            "No report yet. Tap \"Rebuild the photo list from scratch\", wait for it to finish, then try again."
        }
        val body = TextView(this).apply {
            text = report
            textSize = 13f
            setTextIsSelectable(true)
            setPadding(dp(24), dp(16), dp(24), dp(8))
        }
        AlertDialog.Builder(this)
            .setTitle("Photo list report")
            .setView(ScrollView(this).apply { addView(body) })
            .setPositiveButton("Copy") { _, _ ->
                val cm = getSystemService(android.content.ClipboardManager::class.java)
                cm?.setPrimaryClip(android.content.ClipData.newPlainText("Photo list report", report))
                toast("Copied. Paste it into your chat with Claude.")
            }
            .setNegativeButton("Close", null)
            .show()
    }

    /** Each permission button shows whether that permission is on; tapping it opens the setting. */
    private fun refreshPermissionButtons() {
        fun label(what: String, on: Boolean, offHint: String = "tap to allow") =
            if (on) "$what: ON" else "$what: OFF ($offHint)"
        val dpm = getSystemService(DevicePolicyManager::class.java)
        val admin = dpm?.isAdminActive(ComponentName(this, AdminReceiver::class.java)) == true
        val home = packageManager.resolveActivity(
            Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME),
            android.content.pm.PackageManager.MATCH_DEFAULT_ONLY,
        )?.activityInfo?.packageName == packageName
        adminButton.text = label("Instant screen-off at bedtime", admin)
        wakeButton.text = label("Wake up and restart by itself", Settings.canDrawOverlays(this))
        installButton.text = label("Install updates", packageManager.canRequestPackageInstalls())
        homeButton.text = if (home) "Photo Frame is the home screen: YES" else "Photo Frame is the home screen: NO (tap to change)"
    }

    private fun checkForUpdate() {
        updateStatus.text = "Installed: build ${BuildConfig.VERSION_CODE}.\nChecking GitHub for a newer build…"
        scope.launch {
            val result = withContext(Dispatchers.IO) { Updater.checkAndInstall(this@SettingsActivity) }
            refreshStatus()
            toast(result)
        }
    }

    private fun requestAdmin() {
        val intent = Intent(DevicePolicyManager.ACTION_ADD_DEVICE_ADMIN)
            .putExtra(DevicePolicyManager.EXTRA_DEVICE_ADMIN, ComponentName(this, AdminReceiver::class.java))
            .putExtra(
                DevicePolicyManager.EXTRA_ADD_EXPLANATION,
                "Lets Photo Frame switch the screen off at your chosen bedtime.",
            )
        open(intent)
    }

    // ---- Small UI helpers ----

    private fun open(intent: Intent) {
        try {
            startActivity(intent)
        } catch (_: Exception) {
            toast("This tablet doesn't offer that setting.")
        }
    }

    private fun heading(text: String) = TextView(this).apply {
        this.text = text
        textSize = 22f
        setTypeface(typeface, Typeface.BOLD)
        setPadding(0, dp(28), 0, dp(8))
    }

    private fun label(text: String) = TextView(this).apply {
        this.text = text
        textSize = 15f
        setPadding(0, dp(8), 0, 0)
    }

    private fun note(text: String) = TextView(this).apply {
        this.text = text
        textSize = 14f
        alpha = 0.8f
        setPadding(0, dp(8), 0, dp(8))
    }

    private fun button(text: String, onClick: () -> Unit) = Button(this).apply {
        this.text = text
        isAllCaps = false
        setOnClickListener { onClick() }
    }

    private fun toggle(text: String, checked: Boolean, onChange: (Boolean) -> Unit) = Switch(this).apply {
        this.text = text
        textSize = 16f
        isChecked = checked
        setPadding(0, dp(12), 0, dp(12))
        setOnCheckedChangeListener { _, value -> onChange(value) }
    }

    private fun timeButton(caption: String, get: () -> Int, set: (Int) -> Unit): View {
        val b = Button(this).apply { isAllCaps = false }
        fun refresh() {
            b.text = "%s %02d:%02d".format(caption, get() / 60, get() % 60)
        }
        refresh()
        b.setOnClickListener {
            TimePickerDialog(this, { _, hour, minute ->
                set(hour * 60 + minute)
                refresh()
                Scheduler.scheduleNextWake(this)
            }, get() / 60, get() % 60, true).show()
        }
        return b
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_LONG).show()

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()
}
