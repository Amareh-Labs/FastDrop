package ir.hamersal.app.model

import android.net.Uri
import android.util.Base64
import java.security.MessageDigest

object ProtocolConstants {
    const val APP_TAG = "fastdrop"
    const val PROTOCOL_VERSION = 2
    const val DISCOVERY_UDP_PORT = 45890
    val SERVER_TCP_PORTS = listOf(45891, 45892, 45893, 45894, 45895)
    const val CHUNK_SIZE = 2 * 1024 * 1024

    fun hashCode(code: String): String {
        val digest = MessageDigest.getInstance("SHA-256")
        val bytes = digest.digest("$APP_TAG:${code.trim()}".toByteArray(Charsets.UTF_8))
        return bytes.joinToString("") { "%02x".format(it) }
    }

    fun generatePairCode(): String {
        return (100000..999999).random().toString()
    }

    fun encodeFilenameB64(name: String): String {
        return Base64.encodeToString(name.toByteArray(Charsets.UTF_8), Base64.NO_WRAP)
    }

    fun decodeFilenameB64(b64: String): String {
        return try {
            String(Base64.decode(b64, Base64.DEFAULT), Charsets.UTF_8)
        } catch (_: Exception) {
            "file"
        }
    }

    fun sanitizeFilename(raw: String): String {
        val base = raw.replace('\\', '/').substringAfterLast('/').trim()
        if (base.isEmpty() || base == "." || base == "..") {
            return "file_${System.currentTimeMillis()}"
        }
        val forbidden = setOf('<', '>', ':', '"', '/', '\\', '|', '?', '*')
        val sb = StringBuilder(base.length)
        for (c in base) {
            if (c in forbidden || c.code < 32) sb.append('_') else sb.append(c)
        }
        return sb.toString().ifEmpty { "file_${System.currentTimeMillis()}" }
    }

    fun buildQrUri(code: String, ip: String, port: Int): String {
        return "fastdrop://pair?code=$code&ip=$ip&port=$port"
    }

    data class ParsedQr(val code: String, val ip: String?, val port: Int?)

    fun parseQrInput(raw: String): ParsedQr? {
        val txt = raw.trim()
        if (txt.all { it.isDigit() } && txt.length >= 4) {
            return ParsedQr(txt, null, null)
        }
        if (txt.startsWith("fastdrop://")) {
            val uri = Uri.parse(txt)
            val code = uri.getQueryParameter("code")?.trim().orEmpty()
            val ip = uri.getQueryParameter("ip")?.trim()?.ifEmpty { null }
            val port = uri.getQueryParameter("port")?.toIntOrNull()
            if (code.isNotEmpty()) return ParsedQr(code, ip, port)
        }
        return null
    }
}

data class LocalIface(
    val ip: String,
    val broadcast: String,
    val prefixLength: Int,
    val name: String,
    val isHotspot: Boolean
)

data class DiscoveredPeer(
    val ip: String,
    val port: Int,
    val deviceId: String,
    val name: String,
    val platform: String,
    val codeHash: String,
    val lastSeenMs: Long
)

data class PeerSession(
    val role: String, // "host" or "client"
    val token: String,
    val peerIp: String,
    val peerPort: Int,
    val peerName: String,
    val peerPlatform: String,
    val peerDeviceId: String
)

data class OutgoingFile(
    val fileId: String,
    val uri: Uri,
    val name: String,
    val size: Long,
    val sessionToken: String,
    val peerName: String
)

data class IncomingRequest(
    val fileId: String,
    val sessionToken: String,
    val peerName: String,
    val fileName: String,
    val fileSize: Long
)

data class HotspotInfo(
    val ssid: String,
    val password: String
) {
    fun wifiQrPayload(): String = "WIFI:T:WPA;S:$ssid;P:$password;;"
}

data class TransferItem(
    val fileId: String,
    val fileName: String,
    val fileSize: Long,
    val direction: String, // "send" or "receive"
    val status: String, // "queued" | "waiting_accept" | "transferring" | "paused" | "done" | "cancelled" | "declined" | "error"
    val transferred: Long = 0L,
    val speedBps: Double = 0.0,
    val savedUri: Uri? = null,
    val mimeType: String = "*/*",
    val error: String = "",
    val sessionSeq: Int = 0,
    val sessionToken: String = "",
    val peerName: String = ""
)
