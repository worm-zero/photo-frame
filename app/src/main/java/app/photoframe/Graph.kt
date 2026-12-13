package app.photoframe

import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection

/** Calls to Microsoft Graph (the OneDrive API), with retry on throttling and expired tokens. */
class Graph(private val auth: Auth) {

    /** A small text file's contents. Throws [HttpException] (e.g. 404) if it isn't there. */
    fun getText(url: String): String {
        val tmp = File.createTempFile("frame", ".txt") // Java needs a prefix of 3+ characters
        try {
            download(url, tmp)
            return tmp.readText()
        } finally {
            tmp.delete()
        }
    }

    fun getJson(url: String): JSONObject =
        JSONObject(request(url, followRedirects = true) { c, code -> Http.readBody(c, code) })

    /** Downloads a Graph `/content` URL. Graph usually answers with a redirect to the file itself. */
    fun download(url: String, dest: File) {
        request(url, followRedirects = false) { c, code ->
            if (code in 300..399) {
                val location = c.getHeaderField("Location")
                    ?: throw HttpException(code, "Redirect without a location", null)
                Http.downloadTo(location, dest)
            } else {
                c.inputStream.use { input -> dest.outputStream().use { input.copyTo(it) } }
            }
        }
    }

    private fun <T> request(
        url: String,
        followRedirects: Boolean,
        read: (HttpURLConnection, Int) -> T,
    ): T {
        var forceRefresh = false
        repeat(4) { attempt ->
            val c = Http.open(url, auth.accessToken(forceRefresh))
            forceRefresh = false
            c.instanceFollowRedirects = followRedirects
            try {
                val code = c.responseCode
                if (code in 200..399) return read(c, code)
                val body = Http.readBody(c, code)
                when (code) {
                    401 -> forceRefresh = true
                    429, 500, 502, 503, 504 -> {
                        val waitSec = (c.getHeaderField("Retry-After")?.toIntOrNull() ?: (5 * (attempt + 1)))
                            .coerceIn(1, 120)
                        Thread.sleep(waitSec * 1000L)
                    }
                    else -> throw HttpException(code, body, null)
                }
            } finally {
                c.disconnect()
            }
        }
        throw HttpException(0, "Gave up after several retries", null)
    }
}
