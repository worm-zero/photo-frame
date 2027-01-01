package app.photoframe

import android.app.Activity
import android.app.AlertDialog
import android.app.admin.DevicePolicyManager
import android.content.ComponentName
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import android.widget.Toast
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.io.File
import java.text.SimpleDateFormat
import java.util.Locale

/**
 * The slideshow. Tap to skip to the next photo; long-press for settings.
 *
 * While one photo is on screen, the next is already downloaded and decoded, so changes are
 * instant. A separate background loop keeps a few more downloaded ahead.
 */
class FrameActivity : Activity() {

    private data class Loaded(val photo: PhotoQueue.Photo, val bitmap: Bitmap)

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val handler = Handler(Looper.getMainLooper())
    private lateinit var app: FrameApp

    private lateinit var front: ImageView
    private lateinit var back: ImageView
    private lateinit var dateLabel: TextView
    private lateinit var captionLabel: TextView
    /** The photo on screen, so the labels can be redrawn when settings change. */
    private var onScreen: PhotoQueue.Photo? = null
    private lateinit var status: TextView

    private var slideshow: Job? = null
    private var prefetcher: Job? = null
    /** Completed by a tap: -1 to go back, +1 to go forward. */
    private var nav = CompletableDeferred<Int>()
    private var lastTouchX = 0f

    /** Photos already shown, oldest first, and which one is on screen now. */
    private val trail = ArrayList<PhotoQueue.Photo>()
    private var pos = -1
    private var wasDaytime: Boolean? = null
    private var lastReschedule = 0L
    private var nextSyncAttempt = 0L
    private var openedSetup = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        app = application as FrameApp

        val root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        back = newImageView()
        front = newImageView()
        root.addView(back)
        root.addView(front)

        // Bottom right: the event name (from the folder, via the review tool) above the date.
        captionLabel = TextView(this).apply {
            setTextColor(0xDDFFFFFF.toInt())
            textSize = 20f
            setShadowLayer(6f, 0f, 0f, Color.BLACK)
            setPaddingRelative(dp(16), 0, dp(24), 0)
            gravity = Gravity.END
            maxWidth = (resources.displayMetrics.widthPixels * 0.6).toInt()
            maxLines = 2
            ellipsize = android.text.TextUtils.TruncateAt.END
            visibility = View.GONE
        }
        dateLabel = TextView(this).apply {
            setTextColor(0xDDFFFFFF.toInt())
            textSize = 18f
            setShadowLayer(6f, 0f, 0f, Color.BLACK)
            setPaddingRelative(dp(16), dp(4), dp(24), dp(16))
            gravity = Gravity.CENTER_VERTICAL
            compoundDrawablePadding = dp(8)
        }
        val labels = android.widget.LinearLayout(this).apply {
            orientation = android.widget.LinearLayout.VERTICAL
            gravity = Gravity.END
            addView(captionLabel, android.widget.LinearLayout.LayoutParams(WRAP, WRAP).apply { gravity = Gravity.END })
            addView(dateLabel, android.widget.LinearLayout.LayoutParams(WRAP, WRAP).apply { gravity = Gravity.END })
        }
        root.addView(
            labels,
            FrameLayout.LayoutParams(WRAP, WRAP, Gravity.BOTTOM or Gravity.END),
        )

        status = TextView(this).apply {
            setTextColor(Color.WHITE)
            textSize = 20f
            gravity = Gravity.CENTER
            setShadowLayer(6f, 0f, 0f, Color.BLACK)
            setPadding(dp(32), dp(32), dp(32), dp(32))
        }
        root.addView(status, FrameLayout.LayoutParams(MATCH, WRAP, Gravity.CENTER))

        // Tap the left third to go back, anywhere else to go forward.
        root.setOnTouchListener { _, e ->
            if (e.actionMasked == MotionEvent.ACTION_DOWN) lastTouchX = e.x
            false
        }
        root.setOnClickListener { v ->
            val direction = if (lastTouchX < v.width / 3f) -1 else 1
            if (nav.isActive) nav.complete(direction)
        }
        root.setOnLongClickListener {
            showMenu()
            true
        }
        setContentView(root)

        if (Build.VERSION.SDK_INT >= 27) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        }

        val m = resources.displayMetrics
        app.queue.boxSize = maxOf(m.widthPixels, m.heightPixels).coerceIn(1024, 2560)
    }

    override fun onStart() {
        super.onStart()
        hideSystemBars()
        val scale = if (app.prefs.fillScreen) ImageView.ScaleType.CENTER_CROP else ImageView.ScaleType.FIT_CENTER
        front.scaleType = scale
        back.scaleType = scale
        // Settings may have changed (e.g. Show the date, Show event names): redraw the labels.
        onScreen?.let { showLabels(it) } ?: showLabels(null)
        handler.post(tick)
        startSlideshow()
    }

    override fun onStop() {
        super.onStop()
        handler.removeCallbacks(tick)
        slideshow?.cancel()
        prefetcher?.cancel()
    }

    override fun onDestroy() {
        super.onDestroy()
        scope.cancel()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) hideSystemBars()
    }

    // ---- Slideshow ----

    private fun startSlideshow() {
        slideshow?.cancel()
        if (app.prefs.clientId.isBlank() || !app.auth.isSignedIn) {
            status.text = "Photo Frame isn't connected to OneDrive yet.\nLong-press anywhere to open settings."
            if (!openedSetup) {
                openedSetup = true
                startActivity(Intent(this, SettingsActivity::class.java))
            }
            return
        }
        slideshow = scope.launch {
            ensureLibrary()
            startPrefetcher()
            var upcoming = async(Dispatchers.IO) { loadNext() }
            var direction = 1
            while (isActive) {
                var shown = false
                if (direction < 0) {
                    // Back through photos already shown. At the oldest one, stay put.
                    while (!shown && pos > 0) shown = showFromTrail(pos - 1)
                } else {
                    // Forward: retrace the trail first (after going back), then new photos.
                    while (!shown && pos < trail.size - 1) shown = showFromTrail(pos + 1)
                    if (!shown) {
                        val loaded = upcoming.await()
                        if (loaded == null) {
                            status.text = if (app.library.total == 0) {
                                "No photos found in OneDrive yet."
                            } else {
                                "Getting photos ready…"
                            }
                            delay(5_000)
                            upcoming = async(Dispatchers.IO) { loadNext() }
                            continue
                        }
                        show(loaded.bitmap, loaded.photo)
                        status.text = ""
                        val kept = withContext(Dispatchers.IO) { app.queue.markShown(loaded.photo) }
                        trail.add(kept)
                        while (trail.size > TRAIL_MAX) trail.removeAt(0)
                        pos = trail.size - 1
                        // Preload and decode the next photo while this one is on screen.
                        upcoming = async(Dispatchers.IO) { loadNext() }
                    }
                }
                // Wait for the interval, or a tap. A tap restarts the timer.
                nav = CompletableDeferred()
                direction = withTimeoutOrNull(app.prefs.intervalSec.coerceAtLeast(5) * 1000L) {
                    nav.await()
                } ?: 1
            }
        }
    }

    /** Long-press menu. The photo is captured now, in case the slideshow moves on while it is open. */
    private fun showMenu() {
        val current = trail.getOrNull(pos)
        val whereLabel = "Where is this photo?"
        val rotateLabel = "Rotate this photo"
        val hideLabel = "Hide this photo from the frame"
        val settingsLabel = "Settings"
        val items = if (current != null) {
            arrayOf(whereLabel, rotateLabel, hideLabel, settingsLabel)
        } else {
            arrayOf(settingsLabel)
        }
        AlertDialog.Builder(this)
            .setItems(items) { _, which ->
                when {
                    current != null && items[which] == whereLabel -> showWhere(current)
                    current != null && items[which] == rotateLabel -> showRotateMenu(current)
                    current != null && items[which] == hideLabel -> hide(current)
                    else -> startActivity(Intent(this, SettingsActivity::class.java))
                }
            }
            .show()
    }

    /** Looks the photo up in OneDrive and shows its folder, name, date and size. */
    private fun showWhere(photo: PhotoQueue.Photo) {
        val dialog = AlertDialog.Builder(this)
            .setTitle("Where is this photo?")
            .setMessage("Looking it up in OneDrive…")
            .setPositiveButton("Close", null)
            .show()
        scope.launch {
            val text = withContext(Dispatchers.IO) {
                try {
                    val id = idOf(photo)
                    if (id.isEmpty()) {
                        "This photo is no longer in your OneDrive photo list."
                    } else {
                        describe(
                            id,
                            app.graph.getJson(
                                "https://graph.microsoft.com/v1.0/me/drive/items/${android.net.Uri.encode(id)}" +
                                    "?\$select=name,size,parentReference,photo",
                            ),
                        )
                    }
                } catch (e: Exception) {
                    "Couldn't reach OneDrive to look it up. Check the Wi-Fi and try again.\n\n(${e.message})"
                }
            }
            if (dialog.isShowing) dialog.setMessage(text)
        }
    }

    private fun describe(id: String, item: org.json.JSONObject): String {
        // e.g. "/drive/root:/Pictures/Andy's%20Photos/2009%20Cornwall"
        val rawPath = item.optJSONObject("parentReference")?.optString("path").orEmpty()
        val folder = android.net.Uri.decode(rawPath.substringAfter("root:", rawPath))
            .trim('/')
            .split('/')
            .filter { it.isNotEmpty() }
            .joinToString(" › ")
            .ifEmpty { "OneDrive (top level)" }
        val sb = StringBuilder()
        sb.append("Folder\n").append(folder).append("\n\n")
        val caption = app.library.caption(id)
        if (caption.isNotEmpty()) sb.append("Event name (from the review tool)\n").append(caption).append("\n\n")
        sb.append("File\n").append(item.optString("name")).append("\n\n")
        val taken = item.optJSONObject("photo")?.optString("takenDateTime").orEmpty()
        if (taken.length >= 10 && taken != "null") {
            sb.append("Taken\n").append(formatDate(taken.substring(0, 10))).append("\n\n")
        } else {
            val extra = app.library.takenDate(id)
            if (extra.isNotEmpty()) {
                sb.append("Taken (worked out by the review tool)\n").append(formatDate(extra)).append("\n\n")
            }
        }
        val mb = item.optLong("size") / 1_048_576.0
        if (mb > 0) sb.append("Size\n").append("%.1f MB".format(mb))
        return sb.toString().trimEnd()
    }

    /** Turns a photo on the frame only; nothing is changed in OneDrive. */
    private fun showRotateMenu(photo: PhotoQueue.Photo) {
        val choices = arrayOf(
            "Turn clockwise ↻",
            "Turn anticlockwise ↺",
            "Turn upside down",
            "Back to how it was",
        )
        AlertDialog.Builder(this)
            .setTitle("Rotate this photo")
            .setItems(choices) { _, which ->
                scope.launch {
                    val bmp = withContext(Dispatchers.IO) {
                        val id = idOf(photo)
                        val now = app.library.rotationOf(id)
                        val next = when (which) {
                            0 -> now + 90
                            1 -> now + 270
                            2 -> now + 180
                            else -> 0
                        }
                        app.library.setRotation(id, next)
                        try { decodeFor(photo) } catch (e: Exception) { null } catch (e: OutOfMemoryError) { null }
                    }
                    // Redraw it straight away, if it is still the photo on screen.
                    if (bmp != null && trail.getOrNull(pos) == photo) show(bmp, photo)
                }
            }
            .show()
    }

    /** Hides a photo for good (nothing is changed in OneDrive) and moves on if it was on screen. */
    private fun hide(photo: PhotoQueue.Photo) {
        val index = trail.indexOf(photo)
        val wasOnScreen = index >= 0 && index == pos
        if (index >= 0) {
            trail.removeAt(index)
            if (index <= pos) pos--
        }
        scope.launch(Dispatchers.IO) {
            val id = photo.id.ifEmpty {
                app.library.idForSafeName(photo.file.name.substringBefore('~')) ?: ""
            }
            app.library.hide(id)
            app.queue.forget(id, photo.file)
        }
        Toast.makeText(this, "Hidden. Settings › Photo list › Hidden on this frame lets you show it again.", Toast.LENGTH_LONG).show()
        if (wasOnScreen && nav.isActive) nav.complete(1)
    }

    /** Shows an earlier photo from the trail. If its file has gone, drops it and returns false. */
    private suspend fun showFromTrail(index: Int): Boolean {
        val p = trail[index]
        val bmp = withContext(Dispatchers.IO) {
            try {
                decodeFor(p)
            } catch (e: Exception) {
                null
            } catch (e: OutOfMemoryError) {
                null
            }
        }
        if (bmp == null) {
            trail.removeAt(index)
            if (index < pos) pos--
            return false
        }
        pos = index
        show(bmp, p)
        return true
    }

    private suspend fun ensureLibrary() {
        val rebuild = app.library.needsRebuild
        if (app.library.total > 0 && !rebuild) return
        status.text = "Finding the photos in your OneDrive…"
        while (currentCoroutineContext().isActive) {
            try {
                withContext(Dispatchers.IO) {
                    app.library.sync { n ->
                        runOnUiThread {
                            status.text = "Finding the photos in your OneDrive…\n%,d found so far".format(n)
                        }
                    }
                    // Drop stored photos that are no longer in the list.
                    app.queue.prune()
                }
                return
            } catch (e: CancellationException) {
                throw e
            } catch (e: NotSignedInException) {
                status.text = "Signed out of OneDrive.\nLong-press anywhere to sign in again."
                return
            } catch (e: Exception) {
                Log.w(TAG, "Photo list sync failed", e)
                if (app.library.total > 0) return // carry on with the list we have; retried later
                status.text = "Couldn't reach OneDrive. Trying again shortly…"
                delay(30_000)
            }
        }
    }

    private fun startPrefetcher() {
        if (prefetcher?.isActive == true) return
        prefetcher = scope.launch(Dispatchers.IO) {
            var backoff = 5_000L
            while (isActive) {
                try {
                    if (app.queue.readyCount >= READY_AHEAD) {
                        delay(2_000)
                    } else if (app.queue.prefetchOne()) {
                        backoff = 5_000L
                    } else {
                        delay(10_000)
                    }
                    maybeRefreshLibrary()
                    maybeCheckForUpdate()
                } catch (e: CancellationException) {
                    throw e
                } catch (e: NotSignedInException) {
                    withContext(Dispatchers.Main) {
                        status.text = "Signed out of OneDrive.\nLong-press anywhere to sign in again."
                    }
                    delay(60_000)
                } catch (e: Exception) {
                    Log.w(TAG, "Download failed", e)
                    delay(backoff)
                    backoff = (backoff * 2).coerceAtMost(300_000L)
                }
            }
        }
    }

    /** Picks up new photos every few hours. */
    /** Twice a day, looks for a newer build of the app and installs it. */
    private fun maybeCheckForUpdate() {
        val prefs = app.prefs
        if (!prefs.autoUpdate) return
        if (System.currentTimeMillis() - prefs.lastUpdateCheck < UPDATE_EVERY_MS) return
        try {
            Updater.checkAndInstall(this, manual = false)
        } catch (e: Exception) {
            Log.w(TAG, "Update check failed", e)
        }
    }

    private fun maybeRefreshLibrary() {
        val now = System.currentTimeMillis()
        if (now < nextSyncAttempt) return
        val rebuild = app.library.needsRebuild
        if (!rebuild && now - app.prefs.lastSync < SYNC_EVERY_MS) return
        try {
            app.library.sync()
            app.queue.prune()
        } catch (e: Exception) {
            Log.w(TAG, "Background sync failed", e)
            nextSyncAttempt = now + 30 * 60_000L
        }
    }

    private fun loadNext(): Loaded? {
        try {
            repeat(3) {
                val photo = app.queue.next() ?: return null
                val bmp = decodeFor(photo)
                if (bmp != null) return Loaded(photo, bmp)
                photo.file.delete()
            }
        } catch (e: Exception) {
            Log.w(TAG, "Couldn't load the next photo", e)
        } catch (e: OutOfMemoryError) {
            Log.w(TAG, "Out of memory loading a photo", e)
        }
        return null
    }

    /** The OneDrive id of a photo, including ones shown from the offline store. */
    private fun idOf(photo: PhotoQueue.Photo): String =
        photo.id.ifEmpty { app.library.idForSafeName(photo.file.name.substringBefore('~')) ?: "" }

    /** Decodes a photo for the screen, applying any rotation set on the frame. */
    private fun decodeFor(photo: PhotoQueue.Photo): Bitmap? {
        val bmp = decodeForScreen(photo.file) ?: return null
        val degrees = app.library.rotationOf(idOf(photo))
        if (degrees == 0) return bmp
        val m = android.graphics.Matrix().apply { postRotate(degrees.toFloat()) }
        val rotated = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, m, true)
        if (rotated !== bmp) bmp.recycle()
        return rotated
    }

    private fun decodeForScreen(f: File): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(f.path, bounds)
        if (bounds.outWidth <= 0) return null
        val target = app.queue.boxSize
        var sample = 1
        while (maxOf(bounds.outWidth, bounds.outHeight) / (sample * 2) >= target) sample *= 2
        return BitmapFactory.decodeFile(f.path, BitmapFactory.Options().apply { inSampleSize = sample })
    }

    /** Cross-fades from the current photo to the new one. */
    /**
     * True cross-fade: the new photo fades in while the old one fades out, at the same time.
     * (The bars beside a portrait photo are see-through, so fading only the old photo
     * out would let the new one show through them before the fade began.)
     */
    private fun show(bmp: Bitmap, photo: PhotoQueue.Photo) {
        val incoming = back
        val outgoing = front
        incoming.animate().cancel()
        outgoing.animate().cancel()

        incoming.setImageBitmap(bmp)
        incoming.alpha = 0f
        incoming.animate().alpha(1f).setDuration(FADE_MS).start()
        outgoing.animate().alpha(0f).setDuration(FADE_MS).withEndAction {
            outgoing.setImageDrawable(null)
        }.start()

        // The incoming view is now the one on show.
        front = incoming
        back = outgoing
        onScreen = photo
        showLabels(photo)
    }

    /** The event name and date at the bottom right, for [photo] (nothing if null). */
    private fun showLabels(photo: PhotoQueue.Photo?) {
        val taken = photo?.taken.orEmpty()
        // Taken on today's date in an earlier year: a small "history" icon and "N years ago".
        val ago = if (app.prefs.showDate) yearsAgoToday(taken) else 0
        val date = if (app.prefs.showDate) formatDate(taken) else ""
        dateLabel.text = when {
            ago == 1 -> "$date · 1 year ago"
            ago > 1 -> "$date · $ago years ago"
            else -> date
        }
        dateLabel.setCompoundDrawablesRelativeWithIntrinsicBounds(
            if (ago > 0) R.drawable.ic_on_this_day else 0, 0, 0, 0,
        )
        dateLabel.visibility = if (dateLabel.text.isEmpty()) View.GONE else View.VISIBLE
        val caption = if (app.prefs.showCaptions && photo != null) app.library.caption(photo) else ""
        captionLabel.text = caption
        captionLabel.visibility = if (caption.isEmpty()) View.GONE else View.VISIBLE
        // With no date line below it, the caption needs the bottom margin itself.
        captionLabel.setPaddingRelative(dp(16), 0, dp(24), if (dateLabel.visibility == View.GONE) dp(16) else 0)
    }

    private fun formatDate(iso: String): String {
        if (iso.length == 7) {  // only the month is known (from the review tool), e.g. "August 2007"
            return try {
                val d = SimpleDateFormat("yyyy-MM", Locale.UK).parse(iso) ?: return ""
                SimpleDateFormat("MMMM yyyy", Locale.UK).format(d)
            } catch (_: Exception) {
                ""
            }
        }
        if (iso.length < 10) return ""
        return try {
            val d = SimpleDateFormat("yyyy-MM-dd", Locale.UK).parse(iso) ?: return ""
            SimpleDateFormat("d MMMM yyyy", Locale.UK).format(d)
        } catch (_: Exception) {
            ""
        }
    }

    // ---- Screen schedule ----

    private val tick = object : Runnable {
        override fun run() {
            applySchedule()
            handler.postDelayed(this, 30_000L)
        }
    }

    private fun applySchedule() {
        val now = System.currentTimeMillis()
        if (now - lastReschedule > 3_600_000L) { // also copes with clock changes
            Scheduler.scheduleNextWake(this)
            lastReschedule = now
        }
        val day = Scheduler.isDaytime(app.prefs)
        if (day) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        if (wasDaytime == true && !day) goToSleep()
        wasDaytime = day
    }

    /** At bedtime: switch off now if allowed, otherwise the normal screen timeout does it. */
    private fun goToSleep() {
        val dpm = getSystemService(DevicePolicyManager::class.java) ?: return
        val admin = ComponentName(this, AdminReceiver::class.java)
        if (dpm.isAdminActive(admin)) {
            try {
                dpm.lockNow()
            } catch (e: SecurityException) {
                Log.w(TAG, "lockNow refused", e)
            }
        }
    }

    // ---- Helpers ----

    private fun newImageView() = ImageView(this).apply {
        scaleType = ImageView.ScaleType.FIT_CENTER
        layoutParams = FrameLayout.LayoutParams(MATCH, MATCH)
    }

    private fun hideSystemBars() {
        if (Build.VERSION.SDK_INT >= 30) {
            window.insetsController?.let {
                it.hide(WindowInsets.Type.systemBars())
                it.systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY or
                    View.SYSTEM_UI_FLAG_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or
                    View.SYSTEM_UI_FLAG_LAYOUT_STABLE or
                    View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION or
                    View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                )
        }
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    companion object {
        private const val TAG = "PhotoFrame"
        private const val MATCH = android.view.ViewGroup.LayoutParams.MATCH_PARENT
        private const val WRAP = android.view.ViewGroup.LayoutParams.WRAP_CONTENT
        private const val READY_AHEAD = 3
        private const val TRAIL_MAX = 50
        private const val FADE_MS = 1500L
        private const val SYNC_EVERY_MS = 6 * 60 * 60 * 1000L
        private const val UPDATE_EVERY_MS = 12 * 60 * 60 * 1000L
    }
}
