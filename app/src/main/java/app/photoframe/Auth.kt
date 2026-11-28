package app.photoframe

import org.json.JSONObject

class NotSignedInException : Exception("Not signed in to OneDrive")

/**
 * Microsoft sign-in using the "device code" flow: the tablet shows a short code,
 * and you approve it on your phone at microsoft.com/link. No password is typed on the frame.
 */
class Auth(private val prefs: Prefs) {

    data class DeviceCode(
        val deviceCode: String,
        val userCode: String,
        val verificationUri: String,
        val intervalSec: Int,
        val expiresAt: Long,
    )

    enum class Poll { PENDING, SLOW_DOWN, DONE }

    val isSignedIn: Boolean get() = !prefs.refreshToken.isNullOrEmpty()

    fun startDeviceCode(): DeviceCode {
        val j = Http.postForm(
            "$BASE/devicecode",
            mapOf("client_id" to prefs.clientId, "scope" to SCOPE),
        )
        return DeviceCode(
            deviceCode = j.getString("device_code"),
            userCode = j.getString("user_code"),
            verificationUri = j.optString("verification_uri", "https://microsoft.com/link"),
            intervalSec = j.optInt("interval", 5),
            expiresAt = System.currentTimeMillis() + j.optInt("expires_in", 900) * 1000L,
        )
    }

    fun poll(dc: DeviceCode): Poll {
        return try {
            val j = Http.postForm(
                "$BASE/token",
                mapOf(
                    "grant_type" to "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id" to prefs.clientId,
                    "device_code" to dc.deviceCode,
                ),
            )
            store(j)
            Poll.DONE
        } catch (e: HttpException) {
            when (errorCode(e)) {
                "authorization_pending" -> Poll.PENDING
                "slow_down" -> Poll.SLOW_DOWN
                else -> throw e
            }
        }
    }

    /** A valid access token, refreshing it when it is close to expiry. */
    @Synchronized
    fun accessToken(forceRefresh: Boolean = false): String {
        val refresh = prefs.refreshToken
        if (refresh.isNullOrEmpty()) throw NotSignedInException()
        val current = prefs.accessToken
        if (!forceRefresh && current != null &&
            prefs.accessExpiry > System.currentTimeMillis() + 120_000
        ) {
            return current
        }
        try {
            val j = Http.postForm(
                "$BASE/token",
                mapOf(
                    "grant_type" to "refresh_token",
                    "client_id" to prefs.clientId,
                    "refresh_token" to refresh,
                    "scope" to SCOPE,
                ),
            )
            store(j)
            return j.getString("access_token")
        } catch (e: HttpException) {
            if (errorCode(e) == "invalid_grant") {
                signOut()
                throw NotSignedInException()
            }
            throw e
        }
    }

    fun signOut() {
        prefs.accessToken = null
        prefs.refreshToken = null
        prefs.accessExpiry = 0L
    }

    private fun store(j: JSONObject) {
        prefs.accessToken = j.getString("access_token")
        prefs.accessExpiry = System.currentTimeMillis() + j.optLong("expires_in", 3600L) * 1000L
        val newRefresh = j.optString("refresh_token")
        if (newRefresh.isNotEmpty()) prefs.refreshToken = newRefresh
    }

    private fun errorCode(e: HttpException): String =
        try { JSONObject(e.body).optString("error") } catch (_: Exception) { "" }

    companion object {
        private const val BASE = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
        private const val SCOPE = "Files.Read offline_access"
    }
}
