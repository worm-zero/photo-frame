package app.photoframe

import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

class HttpException(val code: Int, val body: String, val retryAfterSec: Int?) :
    IOException("HTTP $code: ${body.take(300)}")

/** Minimal HTTP helpers on top of the built-in HttpURLConnection. */
object Http {
    private const val TIMEOUT_MS = 30_000

    fun open(url: String, bearer: String? = null): HttpURLConnection {
        val c = URL(url).openConnection() as HttpURLConnection
        c.connectTimeout = TIMEOUT_MS
        c.readTimeout = TIMEOUT_MS
        if (bearer != null) c.setRequestProperty("Authorization", "Bearer $bearer")
        return c
    }

    fun readBody(c: HttpURLConnection, code: Int): String {
        val stream = if (code in 200..299) c.inputStream else c.errorStream
        return stream?.bufferedReader()?.use { it.readText() } ?: ""
    }

    fun postForm(url: String, form: Map<String, String>): JSONObject {
        val c = open(url)
        try {
            c.requestMethod = "POST"
            c.doOutput = true
            c.setRequestProperty("Content-Type", "application/x-www-form-urlencoded")
            val body = form.entries.joinToString("&") {
                URLEncoder.encode(it.key, "UTF-8") + "=" + URLEncoder.encode(it.value, "UTF-8")
            }
            c.outputStream.use { it.write(body.toByteArray()) }
            val code = c.responseCode
            val text = readBody(c, code)
            if (code !in 200..299) {
                throw HttpException(code, text, c.getHeaderField("Retry-After")?.toIntOrNull())
            }
            return JSONObject(text)
        } finally {
            c.disconnect()
        }
    }

    /** Downloads a pre-authenticated URL (no sign-in header needed). */
    fun downloadTo(url: String, dest: File) {
        val c = open(url)
        try {
            val code = c.responseCode
            if (code !in 200..299) throw HttpException(code, readBody(c, code), null)
            c.inputStream.use { input -> dest.outputStream().use { input.copyTo(it) } }
        } finally {
            c.disconnect()
        }
    }
}
