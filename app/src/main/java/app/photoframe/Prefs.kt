package app.photoframe

import android.content.Context

/** All settings and saved state, kept in the app's private storage. */
class Prefs(context: Context) {
    private val sp = context.getSharedPreferences("frame", Context.MODE_PRIVATE)

    var clientId: String
        get() = sp.getString("clientId", null)?.takeIf { it.isNotBlank() } ?: BuildConfig.DEFAULT_CLIENT_ID
        set(v) { sp.edit().putString("clientId", v.trim()).apply() }

    // OneDrive sign-in
    var accessToken: String?
        get() = sp.getString("accessToken", null)
        set(v) { sp.edit().putString("accessToken", v).apply() }
    var accessExpiry: Long
        get() = sp.getLong("accessExpiry", 0L)
        set(v) { sp.edit().putLong("accessExpiry", v).apply() }
    var refreshToken: String?
        get() = sp.getString("refreshToken", null)
        set(v) { sp.edit().putString("refreshToken", v).apply() }

    // Photo list
    var deltaLink: String?
        get() = sp.getString("deltaLink", null)
        set(v) { sp.edit().putString("deltaLink", v).apply() }
    var lastSync: Long
        get() = sp.getLong("lastSync", 0L)
        set(v) { sp.edit().putLong("lastSync", v).apply() }
    var syncScope: String
        get() = sp.getString("syncScope", "") ?: ""
        set(v) { sp.edit().putString("syncScope", v).apply() }
    var syncFolder: String
        get() = sp.getString("syncFolder", "") ?: ""
        set(v) { sp.edit().putString("syncFolder", v).apply() }
    var syncReport: String
        get() = sp.getString("syncReport", "") ?: ""
        set(v) { sp.edit().putString("syncReport", v).apply() }
    var cameraOnly: Boolean
        get() = sp.getBoolean("cameraOnly", false)
        set(v) { sp.edit().putBoolean("cameraOnly", v).apply() }

    // Slideshow
    var intervalSec: Int
        get() = sp.getInt("intervalSec", 60)
        set(v) { sp.edit().putInt("intervalSec", v).apply() }
    var fillScreen: Boolean
        get() = sp.getBoolean("fillScreen", false)
        set(v) { sp.edit().putBoolean("fillScreen", v).apply() }
    var showDate: Boolean
        get() = sp.getBoolean("showDate", true)
        set(v) { sp.edit().putBoolean("showDate", v).apply() }

    // Screen schedule, as minutes after midnight
    var scheduleEnabled: Boolean
        get() = sp.getBoolean("scheduleEnabled", true)
        set(v) { sp.edit().putBoolean("scheduleEnabled", v).apply() }
    var onMinutes: Int
        get() = sp.getInt("onMinutes", 7 * 60)
        set(v) { sp.edit().putInt("onMinutes", v).apply() }
    var offMinutes: Int
        get() = sp.getInt("offMinutes", 22 * 60 + 30)
        set(v) { sp.edit().putInt("offMinutes", v).apply() }

    /** Recently shown photos, oldest first, so the random pick avoids repeats. */
    @Synchronized
    fun recentIds(): List<String> =
        (sp.getString("recent", "") ?: "").split('\n').filter { it.isNotEmpty() }

    @Synchronized
    fun addRecent(id: String) {
        val list = ArrayDeque(recentIds())
        list.remove(id)
        list.addLast(id)
        while (list.size > MAX_RECENT) list.removeFirst()
        sp.edit().putString("recent", list.joinToString("\n")).apply()
    }

    companion object {
        const val MAX_RECENT = 1000
    }
}
