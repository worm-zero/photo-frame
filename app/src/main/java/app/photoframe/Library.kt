package app.photoframe

import android.content.Context
import android.net.Uri
import org.json.JSONObject
import java.io.File
import kotlin.random.Random

/**
 * The list of every photo in your OneDrive.
 *
 * The first sync walks the whole drive using Graph's "delta" feed, keeping only images.
 * Later syncs ask only for what has changed since, so they are quick. The list is saved
 * on the tablet, so a restart doesn't mean starting again.
 */
class Library(context: Context, private val prefs: Prefs, private val graph: Graph) {

    data class Entry(val taken: String, val camera: Boolean, val cTag: String = "")

    private val file = File(context.filesDir, "index.tsv")
    private val hiddenFile = File(context.filesDir, "hidden.txt")
    private val hidden = HashSet<String>()
    /** When each photo was hidden on the frame (photos hidden before build 25 have no time). */
    private val hiddenAt = HashMap<String, Long>()
    private val hiddenAtFile = File(context.filesDir, "hidden_at.tsv")
    private val cloudHiddenFile = File(context.filesDir, "cloud_hidden.txt")
    private val cloudHidden = HashSet<String>()
    /** Dates the review tool worked out for photos OneDrive hasn't dated ("yyyy-MM-dd", or
     *  "yyyy-MM" when only the month is known, e.g. from a folder called "Thailand August 2007"). */
    private val extraDatesFile = File(context.filesDir, "extra_dates.tsv")
    /** Event names from the review tool (from folder names): photo id -> caption, and by stored-file name. */
    private val captionsFile = File(context.filesDir, "captions.txt")
    private var captions: Map<String, String> = emptyMap()
    private var captionsBySafeName: Map<String, String> = emptyMap()
    private val extraDates = HashMap<String, String>()
    private val changed = HashSet<String>()
    private val rotationsFile = File(context.filesDir, "rotations.tsv")
    private val rotations = HashMap<String, Int>()
    private val entries = HashMap<String, Entry>()
    private var allIds = ArrayList<String>()
    private var cameraIds = ArrayList<String>()
    private val syncLock = Any()

    /** Photos available to show, taking the "camera photos only" setting into account. */
    val size: Int
        @Synchronized get() = currentPool().size

    /** Photos taken in the current month (any year), when that setting is on; otherwise 0. */
    val monthCount: Int
        @Synchronized get() = if (prefs.monthOnly) monthPool().size else 0

    /** Per-month lists (index 1..12), for the "this month in past years" setting. */
    private var allByMonth = Array(13) { ArrayList<String>() }
    private var cameraByMonth = Array(13) { ArrayList<String>() }

    /** Photos with a full date, by day of the year ("MM-dd"), for "on this day". */
    private var allByDay = HashMap<String, ArrayList<String>>()
    private var cameraByDay = HashMap<String, ArrayList<String>>()

    /**
     * A photo taken on today's date in an earlier year, avoiding the ones in [avoid].
     * Null if there isn't one. Hidden photos are never picked, and "Camera photos only" is followed.
     */
    @Synchronized
    fun pickOnThisDay(avoid: Set<String>): String? {
        val byDay = if (prefs.cameraOnly) cameraByDay else allByDay
        val choices = todayKeys().flatMap { byDay[it].orEmpty() }
            .filter { it !in avoid && yearsAgoToday(effectiveTaken(it)) > 0 }
        return if (choices.isEmpty()) null else choices[Random.nextInt(choices.size)]
    }

    private fun monthPool(): List<String> {
        val m = java.util.Calendar.getInstance().get(java.util.Calendar.MONTH) + 1
        return if (prefs.cameraOnly) cameraByMonth[m] else allByMonth[m]
    }

    /** What the frame is choosing from right now, given the settings. */
    private fun currentPool(): List<String> {
        val base = if (prefs.cameraOnly) cameraIds else allIds
        if (!prefs.monthOnly) return base
        val month = monthPool()
        return if (month.isEmpty()) base else month // never go blank
    }

    /** Month number (1..12) from a "yyyy-MM-dd" date, or 0 if unknown. */
    private fun monthOf(taken: String): Int =
        if (taken.length >= 7) taken.substring(5, 7).toIntOrNull()?.takeIf { it in 1..12 } ?: 0 else 0

    /**
     * Photos the frame can show (hidden ones left out, and following "Camera photos only"),
     * counted by the month they were taken: [0] is those with no month, [1]..[12] January..December.
     */
    @Synchronized
    fun countByMonth(): IntArray {
        val byMonth = if (prefs.cameraOnly) cameraByMonth else allByMonth
        val base = if (prefs.cameraOnly) cameraIds else allIds
        val out = IntArray(13) { if (it == 0) 0 else byMonth[it].size }
        out[0] = base.size - out.sum()
        return out
    }

    /** Every image found, whatever the settings. */
    val total: Int
        @Synchronized get() = allIds.size

    @Synchronized
    fun load() {
        hidden.clear()
        hiddenAt.clear()
        if (hiddenFile.exists()) hiddenFile.forEachLine { if (it.isNotBlank()) hidden.add(it.trim()) }
        if (hiddenAtFile.exists()) hiddenAtFile.forEachLine { line ->
            val p = line.trim().split('\t')
            val t = p.getOrNull(1)?.toLongOrNull()
            if (p[0] in hidden && t != null) hiddenAt[p[0]] = t
        }
        cloudHidden.clear()
        if (cloudHiddenFile.exists()) cloudHiddenFile.forEachLine { if (it.isNotBlank()) cloudHidden.add(it.trim()) }
        extraDates.clear()
        if (extraDatesFile.exists()) extraDates.putAll(parseExtraDates(extraDatesFile.readText()))
        setCaptions(if (captionsFile.exists()) parseCaptions(captionsFile.readText()) else emptyMap())
        rotations.clear()
        if (rotationsFile.exists()) {
            rotationsFile.forEachLine { line ->
                val p = line.split('\t')
                val deg = p.getOrNull(1)?.toIntOrNull()
                if (p[0].isNotEmpty() && deg != null) rotations[p[0]] = deg
            }
        }
        entries.clear()
        if (file.exists()) {
            file.forEachLine { line ->
                val p = line.split('\t')
                if (p.size >= 3 && p[0].isNotEmpty()) entries[p[0]] = Entry(p[1], p[2] == "1", p.getOrElse(3) { "" })
            }
        }
        rebuild()
    }

    /** When the photo was taken: OneDrive's date, or else the review tool's ("" if neither). */
    @Synchronized
    fun takenDate(id: String): String = effectiveTaken(id)

    private fun effectiveTaken(id: String): String =
        entries[id]?.taken?.takeIf { it.isNotEmpty() } ?: extraDates[id].orEmpty()

    /** How many photos have a date from the review tool. */
    val extraDatesCount: Int
        @Synchronized get() = extraDates.size

    /** A copy of every photo id in the list (hidden photos left out). */
    @Synchronized
    fun allIds(): List<String> = ArrayList(allIds)

    /** How many photos you have hidden on the frame itself. */
    val hiddenCount: Int
        @Synchronized get() = hidden.size

    /** How many photos the photo review tool has hidden (its list in OneDrive). */
    val cloudHiddenCount: Int
        @Synchronized get() = cloudHidden.size

    /** Photos whose files changed in OneDrive since the last check (e.g. fixed rotations). */
    @Synchronized
    fun takeChanged(): Set<String> {
        val out = HashSet(changed)
        changed.clear()
        return out
    }

    /** Reads the review tool's hidden list (OneDrive: Photo Frame/hidden.txt), if there is one. */
    fun syncCloudHidden() {
        val text = try {
            graph.getText("https://graph.microsoft.com/v1.0/me/drive/root:/Photo%20Frame/hidden.txt:/content")
        } catch (e: HttpException) {
            if (e.code == 404) "" else throw e
        }
        val ids = text.lineSequence().map { it.trim() }.filter { it.isNotEmpty() }.toHashSet()
        synchronized(this) {
            if (ids != cloudHidden) {
                cloudHidden.clear()
                cloudHidden.addAll(ids)
                cloudHiddenFile.writeText(ids.joinToString("\n"))
                rebuild()
            }
        }
    }

    /** The event name for a photo (e.g. "Skiing in Flaine"), or "" if it hasn't got one. */
    @Synchronized
    fun caption(photo: PhotoQueue.Photo): String =
        if (photo.id.isNotEmpty()) captions[photo.id].orEmpty()
        else captionsBySafeName[photo.file.name.substringBefore('~')].orEmpty()

    @Synchronized
    fun caption(id: String): String = captions[id].orEmpty()

    /** How many photos in the list have an event name from the review tool. */
    val captionsCount: Int
        @Synchronized get() = captions.keys.count { it in entries }

    /** Builds the lookups first, then swaps them in, so the slideshow isn't kept waiting. */
    private fun setCaptions(map: Map<String, String>) {
        val bySafeName = HashMap<String, String>(map.size * 2)
        for ((id, caption) in map) bySafeName[safeFileName(id)] = caption
        synchronized(this) {
            captions = map
            captionsBySafeName = bySafeName
        }
    }

    /** Lines of "caption<TAB>id,id,id..." from the review tool. */
    private fun parseCaptions(text: String): Map<String, String> {
        val out = HashMap<String, String>()
        for (line in text.lineSequence()) {
            val tab = line.indexOf('\t')
            if (tab <= 0) continue
            val caption = line.substring(0, tab).trim()
            if (caption.isEmpty()) continue
            for (id in line.substring(tab + 1).split(',')) {
                val i = id.trim()
                if (i.isNotEmpty()) out[i] = caption
            }
        }
        return out
    }

    /**
     * Reads the review tool's event names (OneDrive: Photo Frame/captions.txt), only when the
     * file has changed since last time, as it can be large.
     */
    fun syncCaptions() {
        val base = "https://graph.microsoft.com/v1.0/me/drive/root:/Photo%20Frame/captions.txt"
        val eTag = try {
            graph.getJson("$base?\$select=eTag").optString("eTag")
        } catch (e: HttpException) {
            if (e.code != 404) throw e
            ""
        }
        if (eTag.isEmpty()) {
            // No file (yet, or any more): no captions.
            if (synchronized(this) { captions.isNotEmpty() } || prefs.captionsETag.isNotEmpty()) {
                setCaptions(emptyMap())
                captionsFile.delete()
                prefs.captionsETag = ""
            }
            return
        }
        if (eTag == prefs.captionsETag && captionsFile.exists()) return
        val text = graph.getText("$base:/content")
        val map = parseCaptions(text)
        val tmp = File(captionsFile.path + ".tmp")
        tmp.writeText(text)
        if (!tmp.renameTo(captionsFile)) {
            tmp.copyTo(captionsFile, overwrite = true)
            tmp.delete()
        }
        setCaptions(map)
        prefs.captionsETag = eTag
    }

    /**
     * Reads the review tool's dates for photos OneDrive hasn't dated (OneDrive: Photo Frame/
     * dates.txt, lines of "id<TAB>yyyy-MM-dd" or "id<TAB>yyyy-MM"), if there is one.
     */
    fun syncExtraDates() {
        val text = try {
            graph.getText("https://graph.microsoft.com/v1.0/me/drive/root:/Photo%20Frame/dates.txt:/content")
        } catch (e: HttpException) {
            if (e.code == 404) "" else throw e
        }
        val dates = parseExtraDates(text)
        val lines = text.lineSequence().count { it.isNotBlank() }
        val understood = text.lineSequence().count { dateLine(it) != null }
        prefs.extraDatesNote = when {
            text.isEmpty() -> "No dates from the review tool yet"
            else -> "${"%,d".format(dates.size)} dates from the review tool" +
                (if (understood < lines) " (${lines - understood} lines not understood)" else "")
        } + ", checked at " + java.text.SimpleDateFormat("HH:mm", java.util.Locale.UK).format(java.util.Date())
        synchronized(this) {
            if (dates != extraDates) {
                extraDates.clear()
                extraDates.putAll(dates)
                extraDatesFile.writeText(text)
                rebuild()
            }
        }
    }

    private val dateFormat = Regex("""(19|20)\d\d-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?""")

    /** One "id<tab>date" line from the review tool, or null if it isn't one. */
    private fun dateLine(line: String): Pair<String, String>? {
        val p = line.trim().split('\t')
        return if (p.size >= 2 && p[0].isNotEmpty() && dateFormat.matches(p[1])) p[0] to p[1] else null
    }

    private fun parseExtraDates(text: String): Map<String, String> =
        text.lineSequence().mapNotNull { dateLine(it) }.toMap()

    /** Stops a photo ever being shown again. Nothing is changed in OneDrive. */
    @Synchronized
    fun hide(id: String) {
        if (id.isNotEmpty() && hidden.add(id)) {
            hiddenAt[id] = System.currentTimeMillis()
            saveHidden()
            rebuild()
        }
    }

    /** Lets a photo hidden on the frame be shown again. */
    @Synchronized
    fun unhide(id: String) {
        if (hidden.remove(id)) {
            hiddenAt.remove(id)
            saveHidden()
            rebuild()
        }
    }

    @Synchronized
    fun unhideAll() {
        hidden.clear()
        hiddenAt.clear()
        saveHidden()
        rebuild()
    }

    /** A photo hidden on the frame: when it was hidden (0 if not known) and when it was taken. */
    data class HiddenPhoto(val id: String, val hiddenAt: Long, val taken: String)

    /** Photos hidden on the frame, most recently hidden first, then the rest by date taken (newest first). */
    @Synchronized
    fun hiddenPhotos(): List<HiddenPhoto> =
        hidden.map { HiddenPhoto(it, hiddenAt[it] ?: 0L, effectiveTaken(it)) }
            .sortedWith(compareByDescending<HiddenPhoto> { it.hiddenAt }.thenByDescending { it.taken })

    /** Extra rotation (0, 90, 180 or 270 degrees clockwise) set on the frame for a photo. */
    @Synchronized
    fun rotationOf(id: String): Int = rotations[id] ?: 0

    @Synchronized
    fun setRotation(id: String, degrees: Int) {
        if (id.isEmpty()) return
        val d = ((degrees % 360) + 360) % 360
        if (d == 0) rotations.remove(id) else rotations[id] = d
        saveRotations()
    }

    val rotatedCount: Int
        @Synchronized get() = rotations.size

    @Synchronized
    fun resetRotations() {
        rotations.clear()
        saveRotations()
    }

    private fun saveRotations() {
        rotationsFile.writeText(rotations.entries.joinToString("\n") { "${it.key}\t${it.value}" })
    }

    /** Finds the photo id behind a stored file's name. */
    @Synchronized
    fun idForSafeName(name: String): String? = entries.keys.firstOrNull { safeFileName(it) == name }

    private fun saveHidden() {
        hiddenFile.writeText(hidden.joinToString("\n"))
        hiddenAtFile.writeText(hiddenAt.entries.joinToString("\n") { "${it.key}\t${it.value}" })
    }

    /** A random photo, avoiding the ones in [avoid] where possible. */
    @Synchronized
    fun pick(avoid: Set<String>): String? {
        val pool = currentPool()
        if (pool.isEmpty()) return null
        repeat(40) {
            val id = pool[Random.nextInt(pool.size)]
            if (id !in avoid) return id
        }
        return pool[Random.nextInt(pool.size)]
    }

    /** Brings the list up to date with OneDrive. Blocking: call it off the main thread. */
    fun sync(progress: (Int) -> Unit = {}) {
        synchronized(syncLock) {
            // A list built under older rules (e.g. the whole drive) is rebuilt from scratch.
            if (needsRebuild) prefs.deltaLink = null
            val savedLink = prefs.deltaLink
            if (savedLink == null) prefs.extraDatesNote = ""
            val incremental = savedLink != null
            var url = savedLink ?: startUrl()
            val working: HashMap<String, Entry> =
                if (incremental) synchronized(this) { HashMap(entries) } else HashMap()
            val report = SyncReport(incremental, prefs.syncFolder)

            while (true) {
                val page = try {
                    graph.getJson(url)
                } catch (e: HttpException) {
                    if (incremental && (e.code == 410 || e.code == 404)) {
                        // OneDrive says the change feed has expired: start again from scratch.
                        prefs.deltaLink = null
                        sync(progress)
                        return
                    }
                    throw e
                }

                report.pages++
                val items = page.optJSONArray("value")
                if (items != null) {
                    for (i in 0 until items.length()) {
                        val item = items.getJSONObject(i)
                        val id = item.optString("id")
                        if (id.isEmpty()) continue
                        report.items++
                        val (entry, kind) = classify(item)
                        report.count(kind)
                        when {
                            entry != null -> {
                                working[id] = entry
                                if (report.imageIds.add(id)) report.countType(item)
                            }
                            // Listed again without enough detail to judge: keep what we had.
                            kind == UNCLEAR && working.containsKey(id) -> report.unclearKept++
                            working.remove(id) != null -> report.removed(kind, item)
                        }
                    }
                }
                progress(working.size)

                val next = page.optString("@odata.nextLink")
                if (next.isNotEmpty()) {
                    url = next
                    continue
                }

                synchronized(this) {
                    // A file whose contents changed (e.g. its rotation was fixed) gets a fresh
                    // copy on the frame, and any rotation set on the frame is dropped.
                    var rotationsDropped = false
                    for ((id, e) in working) {
                        val old = entries[id] ?: continue
                        if (old.cTag.isNotEmpty() && e.cTag.isNotEmpty() && old.cTag != e.cTag) {
                            changed.add(id)
                            if (rotations.remove(id) != null) rotationsDropped = true
                        }
                    }
                    // Photos deleted from OneDrive (or moved out of Pictures) needn't stay hidden
                    // or rotated: they're gone from the list anyway.
                    if (rotations.keys.retainAll(working.keys)) rotationsDropped = true
                    if (rotationsDropped) saveRotations()
                    if (hidden.retainAll(working.keys)) {
                        hiddenAt.keys.retainAll(hidden)
                        saveHidden()
                    }
                    entries.clear()
                    entries.putAll(working)
                    rebuild()
                    save()
                }
                val delta = page.optString("@odata.deltaLink")
                if (delta.isNotEmpty()) prefs.deltaLink = delta
                prefs.lastSync = System.currentTimeMillis()
                prefs.syncScope = SCOPE
                try {
                    syncCloudHidden()
                } catch (_: Exception) {
                    // Not essential; picked up next time.
                }
                try {
                    syncExtraDates()
                } catch (e: Exception) {
                    // Not essential; picked up next time. Noted, so Settings can show what went wrong.
                    val why = if (e is HttpException) "error ${e.code}" else e.message ?: e.javaClass.simpleName
                    prefs.extraDatesNote = "Couldn't read the review tool's dates ($why) at " +
                        java.text.SimpleDateFormat("HH:mm", java.util.Locale.UK).format(java.util.Date())
                }
                try {
                    syncCaptions()
                } catch (_: Exception) {
                    // Not essential; picked up next time.
                }
                val cameraCount = working.values.count { it.camera }
                prefs.syncReport = report.text(working.size, cameraCount)
                return
            }
        }
    }

    /** True when the saved list was built under different rules and must be rebuilt. */
    val needsRebuild: Boolean
        get() = prefs.syncScope != SCOPE

    /** The change feed for the Pictures folder and everything beneath it. */
    private fun startUrl(): String {
        val folder = try {
            graph.getJson("$GRAPH/me/drive/special/photos?\$select=id,name")
        } catch (e: HttpException) {
            if (e.code != 404) throw e
            graph.getJson("$GRAPH/me/drive/root:/Pictures?\$select=id,name")
        }
        prefs.syncFolder = folder.optString("name", "Pictures")
        return "$GRAPH/me/drive/items/${Uri.encode(folder.getString("id"))}/delta?\$select=$FIELDS"
    }

    /** Decides whether an item is a photo, and if not, what kind of thing it is. */
    private fun classify(item: JSONObject): Pair<Entry?, String> {
        if (item.has("deleted")) return null to "deleted"
        if (item.has("folder")) return null to "folder"
        if (item.has("video")) return null to "video"
        val fileFacet = item.optJSONObject("file") ?: return null to UNCLEAR
        val name = item.optString("name").lowercase()
        if ("screenshot" in name || "screen shot" in name) return null to "screenshot"
        val mime = fileFacet.optString("mimeType")
        val isImage = mime.startsWith("image/") || item.has("image") || item.has("photo")
        if (!isImage) {
            val ext = item.optString("name").substringAfterLast('.', "").lowercase()
            return null to "other:" + ext.ifEmpty { mime.ifEmpty { "unknown" } }
        }

        val photo = item.optJSONObject("photo")
        val takenRaw = photo?.optString("takenDateTime") ?: ""
        val taken = if (takenRaw.length >= 10 && takenRaw != "null") takenRaw.substring(0, 10) else ""
        val make = photo?.optString("cameraMake") ?: ""
        val camera = make.isNotEmpty() && make != "null"
        return Entry(taken, camera, item.optString("cTag").takeIf { it != "null" } ?: "") to "image"
    }

    /** Tally of what one sync saw, shown in Settings as the photo list report. */
    private class SyncReport(val incremental: Boolean, val folder: String) {
        var pages = 0
        var items = 0
        var unclearKept = 0
        val imageIds = HashSet<String>()
        private val kinds = HashMap<String, Int>()
        private val removedKinds = HashMap<String, Int>()
        private val samples = ArrayList<String>()

        private val imageTypes = HashMap<String, Int>()

        fun count(kind: String) {
            kinds[kind] = (kinds[kind] ?: 0) + 1
        }

        fun countType(item: JSONObject) {
            val ext = item.optString("name").substringAfterLast('.', "").lowercase()
            val type = when (ext) {
                "jpeg", "jpe" -> "jpg"
                "heif" -> "heic"
                "tif" -> "tiff"
                "" -> item.optJSONObject("file")?.optString("mimeType")?.removePrefix("image/") ?: "unknown"
                else -> ext
            }
            imageTypes[type] = (imageTypes[type] ?: 0) + 1
        }

        fun removed(kind: String, item: JSONObject) {
            removedKinds[kind] = (removedKinds[kind] ?: 0) + 1
            if (samples.size < 3) samples.add(item.toString().take(500))
        }

        fun text(inList: Int, camera: Int): String {
            val fmt = java.text.DateFormat.getDateTimeInstance(
                java.text.DateFormat.MEDIUM, java.text.DateFormat.SHORT, java.util.Locale.UK,
            )
            val others = kinds.filterKeys { it.startsWith("other:") }
            val sb = StringBuilder()
            sb.append(if (incremental) "Update" else "Full rebuild")
                .append(", ").append(fmt.format(java.util.Date())).append('\n')
            sb.append("Looking in: ").append(folder.ifEmpty { "Pictures" })
                .append(" and everything beneath it\n")
            sb.append("Pages from OneDrive: ").append(n(pages)).append('\n')
            sb.append("Items listed (including repeats): ").append(n(items)).append('\n')
            sb.append("Folders: ").append(n(kinds["folder"] ?: 0)).append('\n')
            sb.append("Videos: ").append(n(kinds["video"] ?: 0)).append('\n')
            sb.append("Screenshots skipped: ").append(n(kinds["screenshot"] ?: 0)).append('\n')
            sb.append("Deleted: ").append(n(kinds["deleted"] ?: 0)).append('\n')
            sb.append("Unclear (no file details): ").append(n(kinds[UNCLEAR] ?: 0))
                .append(", kept as before: ").append(n(unclearKept)).append('\n')
            sb.append("Other files: ").append(n(others.values.sum()))
            val top = others.entries.sortedByDescending { it.value }.take(8)
            if (top.isNotEmpty()) {
                sb.append(" (").append(top.joinToString(", ") { "${it.key.removePrefix("other:")} ${n(it.value)}" })
                    .append(")")
            }
            sb.append('\n')
            sb.append("Image listings: ").append(n(kinds["image"] ?: 0))
                .append(", different images: ").append(n(imageIds.size)).append('\n')
            sb.append("Photos removed again later: ").append(n(removedKinds.values.sum()))
            if (removedKinds.isNotEmpty()) {
                sb.append(" (").append(removedKinds.entries.joinToString(", ") { "${it.key} ${n(it.value)}" })
                    .append(")")
            }
            sb.append('\n')
            sb.append("Photos in the list now: ").append(n(inList))
                .append(", of which from a camera: ").append(n(camera)).append('\n')
            if (imageTypes.isNotEmpty()) {
                sb.append("File types found in this scan: ")
                    .append(imageTypes.entries.sortedByDescending { it.value }
                        .joinToString(", ") { "${it.key} ${n(it.value)}" })
                    .append('\n')
            }
            if (samples.isNotEmpty()) {
                sb.append("\nExamples of removed items:\n")
                samples.forEach { sb.append(it).append("\n\n") }
            }
            return sb.toString()
        }

        private fun n(v: Int) = "%,d".format(v)
    }

    private fun rebuild() {
        allIds = ArrayList(entries.keys.filter { it !in hidden && it !in cloudHidden })
        cameraIds = ArrayList(entries.filter { it.value.camera && it.key !in hidden && it.key !in cloudHidden }.keys)
        val byAll = Array(13) { ArrayList<String>() }
        val byCamera = Array(13) { ArrayList<String>() }
        val dayAll = HashMap<String, ArrayList<String>>()
        val dayCamera = HashMap<String, ArrayList<String>>()
        for (id in allIds) {
            val e = entries[id] ?: continue
            val taken = effectiveTaken(id)
            val m = monthOf(taken)
            if (m == 0) continue
            byAll[m].add(id)
            if (e.camera) byCamera[m].add(id)
            dayKey(taken)?.let { k ->
                dayAll.getOrPut(k) { ArrayList() }.add(id)
                if (e.camera) dayCamera.getOrPut(k) { ArrayList() }.add(id)
            }
        }
        allByMonth = byAll
        cameraByMonth = byCamera
        allByDay = dayAll
        cameraByDay = dayCamera
    }

    private fun save() {
        val tmp = File(file.path + ".tmp")
        tmp.bufferedWriter().use { w ->
            for ((id, e) in entries) {
                w.write(id); w.write("\t")
                w.write(e.taken); w.write("\t")
                w.write(if (e.camera) "1" else "0"); w.write("\t")
                w.write(e.cTag); w.write("\n")
            }
        }
        if (!tmp.renameTo(file)) {
            tmp.copyTo(file, overwrite = true)
            tmp.delete()
        }
    }

    companion object {
        private const val UNCLEAR = "unclear"
        private const val GRAPH = "https://graph.microsoft.com/v1.0"
        private const val FIELDS = "id,name,file,folder,image,photo,video,deleted,cTag"

        /** Change this whenever the rules for what counts as a photo change, to force a rebuild. */
        private const val SCOPE = "pictures-v1"
    }
}
