package app.photoframe

import android.content.Context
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

    data class Entry(val taken: String, val camera: Boolean)

    private val file = File(context.filesDir, "index.tsv")
    private val entries = HashMap<String, Entry>()
    private var allIds = ArrayList<String>()
    private var cameraIds = ArrayList<String>()
    private val syncLock = Any()

    /** Photos available to show, taking the "camera photos only" setting into account. */
    val size: Int
        @Synchronized get() = if (prefs.cameraOnly) cameraIds.size else allIds.size

    /** Every image found, whatever the settings. */
    val total: Int
        @Synchronized get() = allIds.size

    @Synchronized
    fun load() {
        entries.clear()
        if (file.exists()) {
            file.forEachLine { line ->
                val p = line.split('\t')
                if (p.size >= 3 && p[0].isNotEmpty()) entries[p[0]] = Entry(p[1], p[2] == "1")
            }
        }
        rebuild()
    }

    @Synchronized
    fun takenDate(id: String): String = entries[id]?.taken ?: ""

    /** A random photo, avoiding the ones in [avoid] where possible. */
    @Synchronized
    fun pick(avoid: Set<String>): String? {
        val pool = if (prefs.cameraOnly) cameraIds else allIds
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
            val savedLink = prefs.deltaLink
            val incremental = savedLink != null
            var url = savedLink ?: START
            val working: HashMap<String, Entry> =
                if (incremental) synchronized(this) { HashMap(entries) } else HashMap()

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

                val items = page.optJSONArray("value")
                if (items != null) {
                    for (i in 0 until items.length()) {
                        val item = items.getJSONObject(i)
                        val id = item.optString("id")
                        if (id.isEmpty()) continue
                        val entry = toEntry(item)
                        if (entry == null) working.remove(id) else working[id] = entry
                    }
                }
                progress(working.size)

                val next = page.optString("@odata.nextLink")
                if (next.isNotEmpty()) {
                    url = next
                    continue
                }

                synchronized(this) {
                    entries.clear()
                    entries.putAll(working)
                    rebuild()
                    save()
                }
                val delta = page.optString("@odata.deltaLink")
                if (delta.isNotEmpty()) prefs.deltaLink = delta
                prefs.lastSync = System.currentTimeMillis()
                return
            }
        }
    }

    private fun toEntry(item: JSONObject): Entry? {
        if (item.has("deleted") || item.has("folder") || item.has("video")) return null
        val fileFacet = item.optJSONObject("file") ?: return null
        val mime = fileFacet.optString("mimeType")
        val isImage = mime.startsWith("image/") || item.has("image") || item.has("photo")
        if (!isImage) return null

        val photo = item.optJSONObject("photo")
        val takenRaw = photo?.optString("takenDateTime") ?: ""
        val taken = if (takenRaw.length >= 10 && takenRaw != "null") takenRaw.substring(0, 10) else ""
        val make = photo?.optString("cameraMake") ?: ""
        val camera = make.isNotEmpty() && make != "null"
        return Entry(taken, camera)
    }

    private fun rebuild() {
        allIds = ArrayList(entries.keys)
        cameraIds = ArrayList(entries.filterValues { it.camera }.keys)
    }

    private fun save() {
        val tmp = File(file.path + ".tmp")
        tmp.bufferedWriter().use { w ->
            for ((id, e) in entries) {
                w.write(id); w.write("\t")
                w.write(e.taken); w.write("\t")
                w.write(if (e.camera) "1" else "0"); w.write("\n")
            }
        }
        if (!tmp.renameTo(file)) {
            tmp.copyTo(file, overwrite = true)
            tmp.delete()
        }
    }

    companion object {
        private const val START =
            "https://graph.microsoft.com/v1.0/me/drive/root/delta" +
                "?\$select=id,name,file,folder,image,photo,video,deleted"
    }
}
