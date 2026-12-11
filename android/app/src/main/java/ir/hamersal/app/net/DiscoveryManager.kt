package ir.hamersal.app.net

import android.content.Context
import android.net.wifi.WifiManager
import ir.hamersal.app.model.DiscoveredPeer
import ir.hamersal.app.model.LocalIface
import ir.hamersal.app.model.ProtocolConstants
import kotlinx.coroutines.*
import org.json.JSONObject
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.util.concurrent.ConcurrentHashMap

class DiscoveryManager(
    private val context: Context,
    private val deviceId: String,
    private val deviceName: String,
    private val getCode: () -> String,
    private val getPort: () -> Int,
    private val getInterfaces: () -> List<LocalIface>
) {
    val peers = ConcurrentHashMap<String, DiscoveredPeer>()

    private var scope: CoroutineScope? = null
    private var recvSocket: DatagramSocket? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    fun start() {
        if (scope != null) return
        val s = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        scope = s

        try {
            val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            multicastLock = wm?.createMulticastLock("hamersal_discovery")?.apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (_: Exception) {
        }

        s.launch { listenLoop() }
        s.launch { broadcastLoop() }
    }

    fun stop() {
        scope?.cancel()
        scope = null
        try {
            recvSocket?.close()
        } catch (_: Exception) {
        }
        recvSocket = null
        try {
            if (multicastLock?.isHeld == true) multicastLock?.release()
        } catch (_: Exception) {
        }
        multicastLock = null
    }

    private suspend fun listenLoop() {
        try {
            val sock = DatagramSocket(null).apply {
                reuseAddress = true
                broadcast = true
                bind(InetSocketAddress(ProtocolConstants.DISCOVERY_UDP_PORT))
                soTimeout = 1500
            }
            recvSocket = sock
            val buf = ByteArray(4096)
            while (currentCoroutineContext().isActive) {
                try {
                    val pkt = DatagramPacket(buf, buf.size)
                    sock.receive(pkt)
                    val ip = pkt.address?.hostAddress ?: continue
                    val jsonStr = String(pkt.data, 0, pkt.length, Charsets.UTF_8)
                    val obj = JSONObject(jsonStr)
                    if (obj.optString("app") != ProtocolConstants.APP_TAG) continue
                    val did = obj.optString("deviceId", "")
                    if (did.isEmpty() || did == deviceId) continue
                    peers[did] = DiscoveredPeer(
                        ip = ip,
                        port = obj.optInt("port", ProtocolConstants.SERVER_TCP_PORTS.first()),
                        deviceId = did,
                        name = obj.optString("name", "دستگاه مقابل"),
                        platform = obj.optString("platform", "unknown"),
                        codeHash = obj.optString("codeHash", ""),
                        lastSeenMs = System.currentTimeMillis()
                    )
                } catch (_: Exception) {
                    // timeout or parse error
                }
            }
        } catch (_: Exception) {
        }
    }

    private suspend fun broadcastLoop() {
        while (currentCoroutineContext().isActive) {
            try {
                val payload = JSONObject().apply {
                    put("app", ProtocolConstants.APP_TAG)
                    put("v", ProtocolConstants.PROTOCOL_VERSION)
                    put("deviceId", deviceId)
                    put("name", deviceName)
                    put("platform", "android")
                    put("port", getPort())
                    put("codeHash", ProtocolConstants.hashCode(getCode()))
                }.toString().toByteArray(Charsets.UTF_8)

                val targets = LinkedHashSet<String>()
                targets.add("255.255.255.255")
                for (iface in getInterfaces()) {
                    targets.add(iface.broadcast)
                }

                DatagramSocket().use { sendSock ->
                    sendSock.broadcast = true
                    for (bcast in targets) {
                        try {
                            val addr = InetAddress.getByName(bcast)
                            sendSock.send(DatagramPacket(payload, payload.size, addr, ProtocolConstants.DISCOVERY_UDP_PORT))
                        } catch (_: Exception) {
                        }
                    }
                }

                val cutoff = System.currentTimeMillis() - 10_000L
                val iter = peers.entries.iterator()
                while (iter.hasNext()) {
                    if (iter.next().value.lastSeenMs < cutoff) iter.remove()
                }
            } catch (_: Exception) {
            }
            delay(1500L)
        }
    }
}
