package app.photoframe

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import android.util.Log
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Over-the-air updates. The app asks GitHub for the latest published build and, if it is
 * newer, downloads and installs it. Android only accepts the update if it is signed with
 * the same key as the installed app, so a tampered file is always rejected.
 *
 * The first update asks you to confirm. On Android 12 and later, later updates can then
 * install without asking.
 */
object Updater {

    data class Release(val build: Int, val apkUrl: String)

    /** The latest build published on GitHub, or null if there is none. Blocking. */
    fun latest(): Release? {
        val c = Http.open("https://api.github.com/repos/${BuildConfig.UPDATE_REPO}/releases/latest")
        c.setRequestProperty("Accept", "application/vnd.github+json")
        try {
            val code = c.responseCode
            val body = Http.readBody(c, code)
            if (code == 404) return null
            if (code !in 200..299) throw HttpException(code, body, null)
            val j = JSONObject(body)
            val build = j.optString("tag_name").removePrefix("build-").toIntOrNull() ?: return null
            val assets = j.optJSONArray("assets") ?: return null
            for (i in 0 until assets.length()) {
                val a = assets.getJSONObject(i)
                if (a.optString("name").endsWith(".apk")) {
                    return Release(build, a.getString("browser_download_url"))
                }
            }
            return null
        } finally {
            c.disconnect()
        }
    }

    const val EXTRA_MANUAL = "app.photoframe.MANUAL"
    const val EXTRA_BUILD = "app.photoframe.BUILD"

    /**
     * Checks for a newer build and starts installing it if there is one. Blocking.
     * [manual] is true when you tapped the button; automatic checks never leave a
     * confirmation prompt on the frame.
     */
    fun checkAndInstall(ctx: Context, manual: Boolean = true): String {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        prefs.lastUpdateCheck = System.currentTimeMillis()
        val current = BuildConfig.VERSION_CODE
        var found: Release? = null
        try {
            found = latest()
        } catch (e: Exception) {
            return note(prefs, "Couldn't check for updates: ${e.message}")
        }
        val release = found ?: return note(
            prefs,
            "Couldn't see any published builds. If the GitHub repository is private, the tablet can't reach it.",
        )
        if (release.build <= current) return note(prefs, "Up to date (build $current).")

        if (!ctx.packageManager.canRequestPackageInstalls()) {
            return note(
                prefs,
                "Build ${release.build} is available, but Photo Frame isn't allowed to install updates yet. " +
                    "Tap \"Allow Photo Frame to install updates\" below, then check again.",
            )
        }

        val apk = File(ctx.cacheDir, "update.apk")
        try {
            Http.downloadTo(release.apkUrl, apk)
        } catch (e: Exception) {
            apk.delete()
            return note(prefs, "Couldn't download build ${release.build}: ${e.message}")
        }
        val info = ctx.packageManager.getPackageArchiveInfo(apk.path, 0)
        if (info == null || info.packageName != ctx.packageName) {
            apk.delete()
            return note(prefs, "The downloaded file wasn't a Photo Frame update, so it was ignored.")
        }

        return try {
            install(ctx, apk, release.build, manual)
            note(prefs, "Installing build ${release.build}… The slideshow will restart by itself.")
        } catch (e: Exception) {
            Log.w("PhotoFrame", "Update install failed", e)
            note(prefs, "Couldn't start installing build ${release.build}: ${e.message}")
        } finally {
            apk.delete()
        }
    }

    private fun install(ctx: Context, apk: File, build: Int, manual: Boolean) {
        val installer = ctx.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
        params.setAppPackageName(ctx.packageName)
        if (Build.VERSION.SDK_INT >= 31) {
            params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val sessionId = installer.createSession(params)
        val session = installer.openSession(sessionId)
        try {
            session.openWrite("update.apk", 0, apk.length()).use { out ->
                apk.inputStream().use { it.copyTo(out) }
                session.fsync(out)
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val callback = Intent(ctx, UpdateReceiver::class.java)
                .putExtra(EXTRA_MANUAL, manual)
                .putExtra(EXTRA_BUILD, build)
            val result = PendingIntent.getBroadcast(ctx, sessionId, callback, flags)
            session.commit(result.intentSender)
        } catch (e: Exception) {
            session.abandon()
            throw e
        } finally {
            session.close()
        }
    }

    /** Android version and which app Android records as having installed Photo Frame. */
    fun details(ctx: Context): String {
        val pm = ctx.packageManager
        val installer = try {
            if (Build.VERSION.SDK_INT >= 30) {
                pm.getInstallSourceInfo(ctx.packageName).installingPackageName
            } else {
                @Suppress("DEPRECATION")
                pm.getInstallerPackageName(ctx.packageName)
            }
        } catch (_: Exception) {
            null
        }
        val who = when (installer) {
            null -> "unknown"
            ctx.packageName -> "Photo Frame itself"
            else -> installer
        }
        return "Android ${Build.VERSION.RELEASE} (API ${Build.VERSION.SDK_INT}). Installed by: $who."
    }

    /** Records the latest update status, shown in Settings, and returns it. */
    fun note(prefs: Prefs, text: String): String {
        val stamp = SimpleDateFormat("d MMM HH:mm", Locale.UK).format(Date())
        prefs.updateNote = "$stamp: $text"
        return text
    }
}

/** Hears back from Android about an update that is being installed. */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val prefs = (context.applicationContext as FrameApp).prefs
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -999)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                val build = intent.getIntExtra(Updater.EXTRA_BUILD, 0)
                if (!intent.getBooleanExtra(Updater.EXTRA_MANUAL, true)) {
                    // Don't leave a prompt sitting on the frame: wait for you instead.
                    Updater.note(
                        prefs,
                        "Build $build is ready, but Android wants you to confirm it. " +
                            "Tap \"Check for an update now\" to install it.",
                    )
                    return
                }
                Updater.note(prefs, "Waiting for you to confirm the update on screen.")
                val confirm = confirmIntent(intent)
                if (confirm != null) {
                    confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    try {
                        context.startActivity(confirm)
                    } catch (e: Exception) {
                        Updater.note(prefs, "An update needs confirming. Open Settings and tap \"Check for an update now\".")
                    }
                }
            }
            PackageInstaller.STATUS_SUCCESS -> Updater.note(prefs, "Update installed.")
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "status $status"
                Updater.note(prefs, "Update didn't install: $msg")
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun confirmIntent(intent: Intent): Intent? =
        if (Build.VERSION.SDK_INT >= 33) {
            intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
        } else {
            intent.getParcelableExtra(Intent.EXTRA_INTENT)
        }
}
