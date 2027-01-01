package app.photoframe

import android.content.Context

/** All settings and saved state, kept in the app's private storage. */
class Prefs(context: Context) {
    private val sp = context.getSharedPreferences("frame", Context.MODE_PRIVATE)

    var clientId: String
        get() = sp.getString("clientId", null)?.takeIf { it.isNotBlank() } ?: BuildConfig.DEFAULT_CLIENT_ID
        set(v) { sp.edit().putString("clientId", v.trim()).apply() }

    // OneDrive sign-in
    val accessToken: String? get() = sp.getString("accessToken", null)
    val accessExpiry: Long get() = sp.getLong("accessExpiry", 0L)
    val refreshToken: String? get() = sp.getString("refreshToken", null)

    /** Sign-in diagnostics, shown in Settings. */
    val lastRenewed: Long get() = sp.getLong("lastRenewed", 0L)
    val renewals: Int get() = sp.getInt("renewals", 0)
    val signOutNote: String get() = sp.getString("signOutNote", "") ?: ""

    /**
     * Saves a new sign-in straight to disk before returning. Microsoft may retire the
     * previous renewal key once it issues a new one, so losing the new key (for instance
     * if Android closes the app mid-update) would mean signing in again.
     */
    fun saveTokens(access: String, expiry: Long, refresh: String?, renewed: Boolean) {
        val e = sp.edit()
            .putString("accessToken", access)
            .putLong("accessExpiry", expiry)
            .putString("signOutNote", "")
        if (!refresh.isNullOrEmpty()) e.putString("refreshToken", refresh)
        if (renewed) {
            e.putLong("lastRenewed", System.currentTimeMillis())
            e.putInt("renewals", renewals + 1)
        }
        e.commit()
    }

    fun clearTokens(note: String) {
        sp.edit()
            .remove("accessToken")
            .remove("refreshToken")
            .putLong("accessExpiry", 0L)
            .putString("signOutNote", note)
            .commit()
    }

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
    /** What happened the last time the review tool's dates were fetched (shown in Settings). */
    var extraDatesNote: String
        get() = sp.getString("extraDatesNote", "") ?: ""
        set(v) { sp.edit().putString("extraDatesNote", v).apply() }
    var cameraOnly: Boolean
        get() = sp.getBoolean("cameraOnly", false)
        set(v) { sp.edit().putBoolean("cameraOnly", v).apply() }

    // App updates
    var autoUpdate: Boolean
        get() = sp.getBoolean("autoUpdate", true)
        set(v) { sp.edit().putBoolean("autoUpdate", v).apply() }
    var lastUpdateCheck: Long
        get() = sp.getLong("lastUpdateCheck", 0L)
        set(v) { sp.edit().putLong("lastUpdateCheck", v).apply() }
    var updateNote: String
        get() = sp.getString("updateNote", "") ?: ""
        set(v) { sp.edit().putString("updateNote", v).commit() }
    var lastSeenBuild: Int
        get() = sp.getInt("lastSeenBuild", 0)
        set(v) { sp.edit().putInt("lastSeenBuild", v).apply() }

    // Slideshow
    var intervalSec: Int
        get() = sp.getInt("intervalSec", 60)
        set(v) { sp.edit().putInt("intervalSec", v).apply() }
    var monthOnly: Boolean
        get() = sp.getBoolean("monthOnly", false)
        set(v) { sp.edit().putBoolean("monthOnly", v).apply() }
    var fillScreen: Boolean
        get() = sp.getBoolean("fillScreen", false)
        set(v) { sp.edit().putBoolean("fillScreen", v).apply() }
    var showCaptions: Boolean
        get() = sp.getBoolean("showCaptions", true)
        set(v) { sp.edit().putBoolean("showCaptions", v).apply() }

    /** Version (eTag) of the review tool's captions file last read, so it's only fetched when it changes. */
    var captionsETag: String
        get() = sp.getString("captionsETag", "") ?: ""
        set(v) { sp.edit().putString("captionsETag", v).apply() }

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

    // Charging with a Shelly plug
    var chargeEnabled: Boolean
        get() = sp.getBoolean("chargeEnabled", false)
        set(v) { sp.edit().putBoolean("chargeEnabled", v).apply() }
    var plugHost: String
        get() = sp.getString("plugHost", "") ?: ""
        set(v) { sp.edit().putString("plugHost", v.trim()).commit() }
    var plugName: String
        get() = sp.getString("plugName", "") ?: ""
        set(v) { sp.edit().putString("plugName", v).apply() }
    var plugConfiguredHost: String
        get() = sp.getString("plugConfiguredHost", "") ?: ""
        set(v) { sp.edit().putString("plugConfiguredHost", v).apply() }
    var plugConfiguredAt: Long
        get() = sp.getLong("plugConfiguredAt", 0L)
        set(v) { sp.edit().putLong("plugConfiguredAt", v).apply() }
    var plugConfigOk: Boolean
        get() = sp.getBoolean("plugConfigOk", false)
        set(v) { sp.edit().putBoolean("plugConfigOk", v).apply() }
    var chargeFailures: Int
        get() = sp.getInt("chargeFailures", 0)
        set(v) { sp.edit().putInt("chargeFailures", v).apply() }
    var chargeLow: Int
        get() = sp.getInt("chargeLow", 30)
        set(v) { sp.edit().putInt("chargeLow", v).apply() }
    var chargeHigh: Int
        get() = sp.getInt("chargeHigh", 80)
        set(v) { sp.edit().putInt("chargeHigh", v).apply() }
    var chargeNote: String
        get() = sp.getString("chargeNote", "") ?: ""
        set(v) { sp.edit().putString("chargeNote", v).apply() }
    var chargeNoteAt: Long
        get() = sp.getLong("chargeNoteAt", 0L)
        set(v) { sp.edit().putLong("chargeNoteAt", v).apply() }
    var chargeProblem: Boolean
        get() = sp.getBoolean("chargeProblem", false)
        set(v) { sp.edit().putBoolean("chargeProblem", v).apply() }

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

    /** How often an "on this day" photo is picked: 1 in this many, or 0 for never. */
    var onThisDayEvery: Int
        get() = sp.getInt("onThisDayEvery", 5)
        set(v) { sp.edit().putInt("onThisDayEvery", v).apply() }

    /** "On this day" photos shown within the last [withinMs], so they aren't repeated too soon. */
    @Synchronized
    fun onThisDayShownSince(withinMs: Long): Set<String> {
        val cutoff = System.currentTimeMillis() - withinMs
        return onThisDayShown().filterValues { it >= cutoff }.keys
    }

    @Synchronized
    fun markOnThisDayShown(id: String) {
        val now = System.currentTimeMillis()
        val kept = onThisDayShown().filterValues { now - it < ON_THIS_DAY_GAP_MS }.toMutableMap()
        kept[id] = now
        sp.edit().putString("onThisDayShown", kept.entries.joinToString("\n") { "${it.key}\t${it.value}" }).apply()
    }

    private fun onThisDayShown(): Map<String, Long> =
        (sp.getString("onThisDayShown", "") ?: "").split('\n').mapNotNull { line ->
            val p = line.split('\t')
            val t = p.getOrNull(1)?.toLongOrNull()
            if (p[0].isNotEmpty() && t != null) p[0] to t else null
        }.toMap()

    companion object {
        const val MAX_RECENT = 1000
        /** The same "on this day" photo isn't picked again within this time. */
        const val ON_THIS_DAY_GAP_MS = 2 * 60 * 60 * 1000L
    }
}
