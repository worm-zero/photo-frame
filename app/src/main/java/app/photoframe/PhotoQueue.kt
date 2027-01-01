package app.photoframe

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.media.ExifInterface
import android.net.Uri
import java.io.File
import java.io.IOException
import kotlin.random.Random

/**
 * Keeps a few randomly chosen photos downloaded ahead of time, so the next one is
 * always ready. Photos already shown are kept (up to [MAX_HISTORY]) so the frame
 * keeps going if the Wi-Fi drops.
 */
class PhotoQueue(
    context: Context,
    private val prefs: Prefs,
    private val library: Library,
    private val graph: Graph,
) {
    data class Photo(val id: String, val file: File, val taken: String)

    private val readyDir = File(context.cacheDir, "ready")
    private val historyDir = File(context.filesDir, "history")
    private val ready = ArrayDeque<Photo>()

    /** Long edge, in pixels, of the images we ask OneDrive for. Set from the screen size. */
    @Volatile
    var boxSize = 1920

    init {
        readyDir.mkdirs()
        historyDir.mkdirs()
        readyDir.listFiles()?.forEach { it.delete() }
    }

    val readyCount: Int
        get() = synchronized(this) { ready.size }

    /** Downloads one more random photo into the queue. Blocking. Returns false if there is nothing to pick. */
    fun prefetchOne(): Boolean {
        val queued = synchronized(this) { ready.map { it.id }.toSet() }
        // Now and then, a photo taken on today's date in an earlier year ("on this day").
        // These have their own rule against repeats, as there may be only a few of them.
        val every = prefs.onThisDayEvery
        val onThisDay = if (every > 0 && Random.nextInt(every) == 0) {
            library.pickOnThisDay(queued + prefs.onThisDayShownSince(Prefs.ON_THIS_DAY_GAP_MS))
        } else {
            null
        }
        val avoid = HashSet<String>(queued)
        avoid.addAll(prefs.recentIds().takeLast(library.size / 2))

        val id = onThisDay ?: library.pick(avoid) ?: return false
        val taken = library.takenDate(id)
        val out = File(readyDir, "${safeName(id)}~$taken.jpg")
        try {
            fetch(id, out)
        } catch (e: Exception) {
            prefs.addRecent(id) // don't try this one again soon
            if (id == onThisDay) prefs.markOnThisDayShown(id)
            out.delete()
            throw e
        }
        synchronized(this) { ready.addLast(Photo(id, out, taken)) }
        return true
    }

    /** The next photo to show: a fresh one if ready, otherwise one from the offline store. */
    @Synchronized
    fun next(): Photo? {
        ready.removeFirstOrNull()?.let { return it }
        var stored = historyDir.listFiles()?.filter { it.name.endsWith(".jpg") }.orEmpty()
        if (stored.isEmpty()) return null
        val every = prefs.onThisDayEvery
        if (every > 0 && Random.nextInt(every) == 0) {
            // Offline: now and then, a stored photo taken on today's date in an earlier year
            // (not one shown in the last couple of hours).
            val recent = prefs.onThisDayShownSince(Prefs.ON_THIS_DAY_GAP_MS).map { safeFileName(it) }.toSet()
            val onThisDay = stored.filter {
                yearsAgoToday(it.name.substringAfter('~', "")) > 0 && it.name.substringBefore('~') !in recent
            }
            if (onThisDay.isNotEmpty()) stored = onThisDay
        }
        if (prefs.monthOnly) {
            // Offline: still prefer stored photos from the current month, if there are any.
            val m = "%02d".format(java.util.Calendar.getInstance().get(java.util.Calendar.MONTH) + 1)
            val sameMonth = stored.filter { it.name.substringAfter('~', "").let { d -> d.length >= 7 && d.substring(5, 7) == m } }
            if (sameMonth.isNotEmpty()) stored = sameMonth
        }
        val f = stored[Random.nextInt(stored.size)]
        return Photo("", f, f.name.substringAfter('~', "").removeSuffix(".jpg"))
    }

    /**
     * Called once a photo is on screen: remember it, and keep it for offline use.
     * Returns the photo as now stored, so it can be shown again when going back.
     */
    fun markShown(p: Photo): Photo {
        if (p.id.isEmpty()) {
            // Already in the offline store. An "on this day" one still counts towards the 2-hour gap.
            if (yearsAgoToday(p.taken) > 0) {
                library.idForSafeName(p.file.name.substringBefore('~'))?.let { prefs.markOnThisDayShown(it) }
            }
            return p
        }
        prefs.addRecent(p.id)
        if (yearsAgoToday(p.taken) > 0) prefs.markOnThisDayShown(p.id)
        return try {
            val dest = File(historyDir, p.file.name)
            // Any older copy of the same photo (e.g. stored before its date was known) goes.
            val prefix = p.file.name.substringBefore('~') + "~"
            historyDir.listFiles()?.forEach { f -> if (f.name.startsWith(prefix) && f.name != dest.name) f.delete() }
            if (!p.file.renameTo(dest)) {
                p.file.copyTo(dest, overwrite = true)
                p.file.delete()
            }
            dest.setLastModified(System.currentTimeMillis())
            trimHistory()
            Photo(p.id, dest, p.taken)
        } catch (_: Exception) {
            p // the file may have been cleared away meanwhile
        }
    }

    /** Throws away photos queued under the old settings, so a change shows straight away. */
    @Synchronized
    fun dropReady() {
        ready.forEach { it.file.delete() }
        ready.clear()
    }

    /** Removes every stored or queued copy of one photo (used when you hide it). */
    fun forget(id: String, shownFile: File?) {
        val prefix = if (id.isNotEmpty()) safeName(id) else null
        synchronized(this) {
            ready.removeAll { (prefix != null && safeName(it.id) == prefix) || it.file == shownFile }
            shownFile?.delete()
            if (prefix != null) {
                for (dir in listOf(readyDir, historyDir)) {
                    dir.listFiles()?.forEach { f -> if (f.name.substringBefore('~') == prefix) f.delete() }
                }
            }
        }
    }

    /**
     * After the photo list changes, removes stored and queued photos that are no longer in it
     * (deleted from OneDrive, or excluded by new rules) and keeps the rest.
     */
    fun prune() {
        // Files changed in OneDrive (e.g. rotation fixed): drop the old copies so they're re-fetched.
        for (id in library.takeChanged()) forget(id, null)
        val keep = library.allIds().mapTo(HashSet()) { safeName(it) }
        synchronized(this) {
            ready.removeAll { safeName(it.id) !in keep }
            for (dir in listOf(readyDir, historyDir)) {
                dir.listFiles()?.forEach { f ->
                    if (f.name.endsWith(".jpg") && f.name.substringBefore('~') !in keep) f.delete()
                }
            }
            // Offline copies are named with the photo's date; if the date has since changed (e.g.
            // the review tool worked one out), rename them so the offline month filter sees it.
            val byName = library.allIds().associateBy { safeName(it) }
            historyDir.listFiles()?.forEach { f ->
                if (!f.name.endsWith(".jpg")) return@forEach
                val id = byName[f.name.substringBefore('~')] ?: return@forEach
                val want = "${safeName(id)}~${library.takenDate(id)}.jpg"
                if (f.name != want) {
                    val target = File(historyDir, want)
                    if (target.exists()) f.delete() else f.renameTo(target)
                }
            }
        }
    }

    private fun trimHistory() {
        val files = historyDir.listFiles()?.sortedByDescending { it.lastModified() } ?: return
        files.drop(MAX_HISTORY).forEach { it.delete() }
    }

    private fun fetch(id: String, out: File) {
        val tmp = File(out.path + ".part")
        val base = "https://graph.microsoft.com/v1.0/me/drive/items/${Uri.encode(id)}"

        // First choice: OneDrive resizes the photo for us (and converts HEIC to JPEG).
        var good = false
        try {
            graph.download("$base/thumbnails/0/c${boxSize}x$boxSize/content", tmp)
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(tmp.path, bounds)
            good = bounds.outWidth > 0 &&
                maxOf(bounds.outWidth, bounds.outHeight) >= boxSize * 0.6
        } catch (e: HttpException) {
            if (e.code !in 400..499) throw e // network or server trouble: try again later
        }
        if (good) {
            if (!tmp.renameTo(out)) throw IOException("Couldn't save photo")
            return
        }

        // Fallback: download the original and shrink it on the tablet.
        graph.download("$base/content", tmp)
        val bmp = decodeScaled(tmp, boxSize)
        if (bmp == null) {
            tmp.delete()
            throw IOException("Couldn't read photo $id")
        }
        out.outputStream().use { bmp.compress(Bitmap.CompressFormat.JPEG, 90, it) }
        bmp.recycle()
        tmp.delete()
    }

    private fun decodeScaled(f: File, box: Int): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(f.path, bounds)
        if (bounds.outWidth <= 0) return null
        var sample = 1
        while (maxOf(bounds.outWidth, bounds.outHeight) / (sample * 2) >= box) sample *= 2
        val bmp = BitmapFactory.decodeFile(f.path, BitmapFactory.Options().apply { inSampleSize = sample })
            ?: return null

        val rotation = try {
            when (ExifInterface(f.path).getAttributeInt(
                ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL,
            )) {
                ExifInterface.ORIENTATION_ROTATE_90 -> 90f
                ExifInterface.ORIENTATION_ROTATE_180 -> 180f
                ExifInterface.ORIENTATION_ROTATE_270 -> 270f
                else -> 0f
            }
        } catch (_: Exception) {
            0f
        }

        val scale = box.toFloat() / maxOf(bmp.width, bmp.height)
        val m = Matrix()
        if (scale < 1f) m.postScale(scale, scale)
        if (rotation != 0f) m.postRotate(rotation)
        if (m.isIdentity) return bmp
        val result = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, m, true)
        if (result !== bmp) bmp.recycle()
        return result
    }

    private fun safeName(id: String) = safeFileName(id)

    companion object {
        const val MAX_HISTORY = 300
    }
}

/** "MM-dd" from a date taken that includes the day ("yyyy-MM-dd…"), or null. */
fun dayKey(taken: String): String? {
    if (taken.length < 10 || taken[4] != '-' || taken[7] != '-') return null
    val m = taken.substring(5, 7).toIntOrNull() ?: return null
    val d = taken.substring(8, 10).toIntOrNull() ?: return null
    return if (m in 1..12 && d in 1..31) taken.substring(5, 10) else null
}

/**
 * How many years ago a photo was taken, if it was taken on today's day and month in an
 * earlier year ("on this day"); otherwise 0. Needs the full date, not just the month.
 */
fun yearsAgoToday(taken: String, now: java.util.Calendar = java.util.Calendar.getInstance()): Int {
    val key = dayKey(taken) ?: return 0
    val year = taken.substring(0, 4).toIntOrNull() ?: return 0
    val ago = now.get(java.util.Calendar.YEAR) - year
    return if (key in todayKeys(now) && ago > 0) ago else 0
}

/** Today as "MM-dd"; on 28 February in a year without a 29th, photos from 29 February count too. */
fun todayKeys(now: java.util.Calendar = java.util.Calendar.getInstance()): Set<String> {
    val today = "%02d-%02d".format(now.get(java.util.Calendar.MONTH) + 1, now.get(java.util.Calendar.DAY_OF_MONTH))
    val leap = (now as? java.util.GregorianCalendar)?.isLeapYear(now.get(java.util.Calendar.YEAR)) ?: true
    return if (today == "02-28" && !leap) setOf(today, "02-29") else setOf(today)
}

/** File-name-safe form of a OneDrive item id, used to name stored photos. */
fun safeFileName(id: String): String = id.replace(NOT_SAFE, "_")

private val NOT_SAFE = Regex("[^A-Za-z0-9]")
