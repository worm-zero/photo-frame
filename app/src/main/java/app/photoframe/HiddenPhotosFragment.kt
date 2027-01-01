package app.photoframe

import android.graphics.BitmapFactory
import android.graphics.drawable.BitmapDrawable
import android.net.Uri
import androidx.lifecycle.lifecycleScope
import androidx.preference.Preference
import androidx.preference.PreferenceCategory
import androidx.preference.SwitchPreferenceCompat
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Locale

/**
 * Lists the photos hidden on the frame (newest hides first), with each one's name, folder,
 * date taken and a small picture fetched from OneDrive, and lets any of them be shown again.
 */
class HiddenPhotosFragment : BaseSettingsFragment() {
    override val pageTitle = "Hidden on this frame"

    /**
     * Name and folder of a photo, looked up in OneDrive. A null name means it's gone from
     * OneDrive; [error] is set if it couldn't be looked up (tried again next time).
     */
    private data class Details(val name: String?, val folder: String, val error: String? = null)

    private val details = HashMap<String, Details>()
    private lateinit var monthOnly: SwitchPreferenceCompat
    private lateinit var list: PreferenceCategory
    private var loading: Job? = null

    private val monthName: String
        get() = SimpleDateFormat("MMMM", Locale.UK).format(Calendar.getInstance().time)

    override fun build() {
        monthOnly = SwitchPreferenceCompat(requireContext()).apply {
            isPersistent = false
            isIconSpaceReserved = false
            title = "Only photos taken in $monthName"
            // The new value is stored after this returns, so fill the list a moment later.
            setOnPreferenceChangeListener { _, _ -> view?.post { fill() }; true }
        }
        preferenceScreen.addPreference(monthOnly)
        list = category("Hidden photos")
    }

    override fun refresh() = fill()

    private fun fill() {
        if (!isAdded) return
        loading?.cancel()
        list.removeAll()
        val month = "%02d".format(Calendar.getInstance().get(Calendar.MONTH) + 1)
        val photos = app.library.hiddenPhotos()
            .filter { !monthOnly.isChecked || (it.taken.length >= 7 && it.taken.substring(5, 7) == month) }
        list.title = when {
            photos.isEmpty() && monthOnly.isChecked -> "No hidden photos taken in $monthName"
            photos.isEmpty() -> "No photos hidden on the frame"
            else -> "${count(photos.size)} hidden. Tap one to show it again"
        }
        val shown = photos.take(MAX_SHOWN)
        val items = shown.map { photo ->
            Preference(requireContext()).apply {
                isPersistent = false
                isIconSpaceReserved = true
                describe(this, photo)
                setOnPreferenceClickListener { askUnhide(photo); true }
                list.addPreference(this)
            }
        }
        if (photos.size > MAX_SHOWN) {
            list.addPreference(Preference(requireContext()).apply {
                isPersistent = false
                isSelectable = false
                isIconSpaceReserved = false
                title = "…and ${count(photos.size - MAX_SHOWN)} more"
            })
        }
        // Names, folders and pictures come from OneDrive, one photo at a time, top of the list first.
        val graph = app.graph
        val thumbs = File(requireContext().cacheDir, "hidden-thumbs").apply { mkdirs() }
        loading = lifecycleScope.launch {
            shown.forEachIndexed { i, photo ->
                val known = details[photo.id]?.takeIf { it.error == null }
                val (d, picture) = withContext(Dispatchers.IO) {
                    val d = known ?: lookUp(graph, photo.id)
                    d to if (d.name != null && d.error == null) thumbnail(graph, thumbs, photo.id) else null
                }
                details[photo.id] = d
                if (!isAdded) return@launch
                describe(items[i], photo)
                if (picture != null) items[i].icon = BitmapDrawable(resources, picture)
            }
        }
    }

    private fun describe(item: Preference, photo: Library.HiddenPhoto) {
        val d = details[photo.id]
        item.title = when {
            d == null -> "Looking up…"
            d.error != null -> d.error
            d.name == null -> "No longer in OneDrive"
            else -> d.name
        }
        item.summary = buildString {
            append(takenLabel(photo.taken))
            append(if (photo.hiddenAt > 0) "\nHidden ${dateTime(photo.hiddenAt)}" else "\nHidden before times were recorded")
            if (!d?.folder.isNullOrEmpty()) append("\n").append(d!!.folder)
        }
    }

    private fun takenLabel(taken: String): String {
        val fmt = when {
            taken.length >= 10 -> "yyyy-MM-dd" to "d MMMM yyyy"
            taken.length >= 7 -> "yyyy-MM" to "MMMM yyyy"
            else -> return "Date taken not known"
        }
        return try {
            val d = SimpleDateFormat(fmt.first, Locale.UK).parse(taken.substring(0, if (taken.length >= 10) 10 else 7))
            "Taken " + SimpleDateFormat(fmt.second, Locale.UK).format(d!!)
        } catch (_: Exception) {
            "Date taken not known"
        }
    }

    private fun lookUp(graph: Graph, id: String): Details = try {
        val j = graph.getJson("$GRAPH/me/drive/items/${Uri.encode(id)}?\$select=name,parentReference")
        val path = j.optJSONObject("parentReference")?.optString("path").orEmpty()
        Details(j.optString("name").ifEmpty { null }, Uri.decode(path.substringAfter("root:", "")).trimStart('/'))
    } catch (e: HttpException) {
        if (e.code == 404) Details(null, "") else Details(null, "", "Couldn't look this up (error ${e.code})")
    } catch (e: Exception) {
        Details(null, "", "Couldn't look this up (no connection?)")
    }

    private fun thumbnail(graph: Graph, dir: File, id: String): android.graphics.Bitmap? {
        val f = File(dir, safeFileName(id) + ".jpg")
        return try {
            if (!f.exists() || f.length() == 0L) {
                // A temp file of its own, so two downloads of the same picture can't mix.
                val tmp = File.createTempFile(f.name, ".part", dir)
                try {
                    graph.download("$GRAPH/me/drive/items/${Uri.encode(id)}/thumbnails/0/small/content", tmp)
                    if (!tmp.renameTo(f)) tmp.delete()
                } finally {
                    if (tmp.exists()) tmp.delete()
                }
            }
            BitmapFactory.decodeFile(f.path).also { if (it == null) f.delete() } // fetched again next time
        } catch (_: Exception) {
            null
        }
    }

    private fun askUnhide(photo: Library.HiddenPhoto) {
        val name = details[photo.id]?.takeIf { it.error == null }?.name ?: "this photo"
        MaterialAlertDialogBuilder(requireContext())
            .setTitle("Show it again?")
            .setMessage("$name will be back in the slideshow.")
            .setPositiveButton("Show again") { _, _ ->
                app.library.unhide(photo.id)
                toast("$name will be shown again.")
                fill()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    companion object {
        private const val GRAPH = "https://graph.microsoft.com/v1.0"
        private const val MAX_SHOWN = 300
    }
}
