"""FastDrop LAN Protocol v2: Multi-device, Pause/Resume, Accept/Decline, Clipboard Sync, QR & Streaming."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import random
import socket
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web

from .network import LocalInterface, get_local_interfaces, get_scan_targets

APP_TAG = "fastdrop"
PROTOCOL_VERSION = 2
DISCOVERY_UDP_PORT = 45890
SERVER_TCP_PORTS = [45891, 45892, 45893, 45894, 45895]
CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB


def hash_code(code: str) -> str:
    return hashlib.sha256(f"{APP_TAG}:{code.strip()}".encode("utf-8")).hexdigest()


def generate_pair_code() -> str:
    return f"{random.randint(100000, 999999)}"


def encode_filename_b64(name: str) -> str:
    return base64.b64encode(name.encode("utf-8")).decode("ascii")


def decode_filename_b64(b64: str) -> str:
    try:
        return base64.b64decode(b64.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return "file"


def sanitize_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    if not name or name in (".", ".."):
        name = f"file_{int(time.time())}"
    forbidden = '<>:"/\\|?*'
    cleaned = "".join("_" if (c in forbidden or ord(c) < 32) else c for c in name)
    return cleaned or f"file_{int(time.time())}"


def unique_dest_path(folder: Path, filename: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    safe = sanitize_filename(filename)
    candidate = folder / safe
    part = folder / f"{safe}.fdpart"
    if not candidate.exists() and not part.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt_name = f"{stem} ({counter}){suffix}"
        alt = folder / alt_name
        if not alt.exists() and not (folder / f"{alt_name}.fdpart").exists():
            return alt
        counter += 1


def build_qr_uri(code: str, ip: str, port: int) -> str:
    return f"fastdrop://pair?code={code}&ip={ip}&port={port}"


def parse_qr_uri(raw: str) -> Optional[Tuple[str, Optional[str], Optional[int]]]:
    txt = raw.strip()
    if txt.isdigit() and len(txt) >= 4:
        return txt, None, None
    if txt.startswith("fastdrop://"):
        parsed = urllib.parse.urlparse(txt)
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0].strip()
        ip = (qs.get("ip") or [None])[0]
        port_s = (qs.get("port") or [None])[0]
        port = int(port_s) if port_s and port_s.isdigit() else None
        if code:
            return code, ip, port
    return None


@dataclass
class DiscoveredPeer:
    ip: str
    port: int
    device_id: str
    name: str
    platform: str
    code_hash: str
    last_seen: float = field(default_factory=time.time)


@dataclass
class PeerSession:
    role: str  # "host" or "client"
    token: str
    peer_ip: str
    peer_port: int
    peer_name: str
    peer_platform: str
    peer_device_id: str


@dataclass
class TransferItem:
    file_id: str
    file_name: str
    file_size: int
    direction: str  # "send" | "receive"
    status: str  # "queued" | "waiting_accept" | "transferring" | "paused" | "done" | "cancelled" | "declined" | "error"
    transferred: int = 0
    speed_bps: float = 0.0
    local_path: str = ""
    error: str = ""
    session_seq: int = 0
    session_token: str = ""
    peer_name: str = ""


class _UdpDiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Callable[[bytes, tuple], None]):
        self._on_packet = on_packet

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        self._on_packet(data, addr)

    def error_received(self, exc: Exception) -> None:
        pass


class HamErsalEngine:
    """Async local LAN server, client, UDP discovery, multi-device, pause/resume & streaming engine."""

    def __init__(
        self,
        device_name: str,
        save_dir: Optional[Path] = None,
        on_event: Optional[Callable[[str, dict], None]] = None,
    ):
        self.device_id = uuid.uuid4().hex
        self.device_name = device_name
        self.platform = "windows"
        self.code = generate_pair_code()
        self.save_dir = save_dir or (Path.home() / "Downloads" / "FastDrop")
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.on_event = on_event or (lambda evt, data: None)

        self.require_approval: bool = True
        self.tcp_port: int = SERVER_TCP_PORTS[0]
        self.interfaces: List[LocalInterface] = []
        self.discovered_peers: Dict[str, DiscoveredPeer] = {}

        # Multi-device active sessions keyed by session token
        self.sessions: Dict[str, PeerSession] = {}
        self._host_ws: Dict[str, web.WebSocketResponse] = {}
        self._client_ws: Dict[str, aiohttp.ClientWebSocketResponse] = {}
        self._client_http: Dict[str, aiohttp.ClientSession] = {}

        # Transfers, offers, partials, pause/cancel/approval state
        self._outgoing_offers: Dict[str, Tuple[Path, str]] = {}  # file_id -> (path, token)
        self._send_sources: Dict[str, Tuple[Path, str]] = {}  # file_id -> (path, token)
        self._upload_partials: Dict[str, Tuple[Path, Path]] = {}  # file_id -> (part_path, final_dest)
        self._download_partials: Dict[str, Tuple[Path, Path]] = {}  # file_id -> (part_path, final_dest)

        self._send_queue: asyncio.Queue[Tuple[str, Path, str]] = asyncio.Queue()
        self._transfers: Dict[str, TransferItem] = {}
        self._cancelled_ids: set[str] = set()
        self._paused_ids: set[str] = set()
        self._active_tasks: Dict[str, asyncio.Task] = {}

        self._approval_waiters: Dict[str, asyncio.Event] = {}
        self._approval_results: Dict[str, bool] = {}
        self._pending_incoming_tokens: Dict[str, str] = {}  # file_id -> session_token

        self.session_seq: int = 0
        self._runner: Optional[web.AppRunner] = None
        self._udp_transport: Optional[asyncio.DatagramTransport] = None
        self._tasks: List[asyncio.Task] = []
        self._running = False

    @property
    def session(self) -> Optional[PeerSession]:
        """Backward-compatible helper returning first active session if any."""
        return next(iter(self.sessions.values()), None)

    def _emit(self, event_type: str, **payload) -> None:
        try:
            self.on_event(event_type, payload)
        except Exception:
            pass

    def regenerate_code(self) -> str:
        self.code = generate_pair_code()
        self._emit("code_changed", code=self.code)
        return self.code

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.interfaces = get_local_interfaces()

        app = web.Application(client_max_size=0)
        app.router.add_get("/api/ping", self._handle_ping)
        app.router.add_post("/api/pair", self._handle_pair)
        app.router.add_get("/api/ws", self._handle_ws)
        app.router.add_get("/api/upload-status/{file_id}", self._handle_upload_status)
        app.router.add_post("/api/upload", self._handle_upload)
        app.router.add_get("/api/download/{file_id}", self._handle_download)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()

        bound = False
        for port in SERVER_TCP_PORTS:
            try:
                site = web.TCPSite(self._runner, "0.0.0.0", port)
                await site.start()
                self.tcp_port = port
                bound = True
                break
            except OSError:
                continue
        if not bound:
            raise RuntimeError("هیچ پورت آزادی برای راه‌اندازی سرویس انتقال یافت نشد.")

        loop = asyncio.get_running_loop()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", DISCOVERY_UDP_PORT))
            self._udp_transport, _ = await loop.create_datagram_endpoint(
                lambda: _UdpDiscoveryProtocol(self._on_udp_packet),
                sock=sock,
            )
        except OSError:
            self._udp_transport = None

        self._tasks = [
            asyncio.create_task(self._network_monitor_loop()),
            asyncio.create_task(self._beacon_loop()),
            asyncio.create_task(self._send_worker_loop()),
            asyncio.create_task(self._send_worker_loop()),
        ]
        self._emit("network_updated", interfaces=self.interfaces, port=self.tcp_port)

    async def stop(self) -> None:
        self._running = False
        await self.disconnect(notify_peer=True)
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        if self._udp_transport:
            self._udp_transport.close()
            self._udp_transport = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    async def _network_monitor_loop(self) -> None:
        while self._running:
            loop = asyncio.get_running_loop()
            ifaces = await loop.run_in_executor(None, get_local_interfaces)
            self.interfaces = ifaces
            self._emit("network_updated", interfaces=ifaces, port=self.tcp_port)
            now = time.time()
            stale = [k for k, v in self.discovered_peers.items() if now - v.last_seen > 10.0]
            for k in stale:
                self.discovered_peers.pop(k, None)
            await asyncio.sleep(3.0)

    async def _beacon_loop(self) -> None:
        while self._running:
            payload = json.dumps(
                {
                    "app": APP_TAG,
                    "v": PROTOCOL_VERSION,
                    "deviceId": self.device_id,
                    "name": self.device_name,
                    "platform": self.platform,
                    "port": self.tcp_port,
                    "codeHash": hash_code(self.code),
                },
                ensure_ascii=False,
            ).encode("utf-8")

            targets = {"255.255.255.255"}
            for iface in self.interfaces:
                targets.add(iface.broadcast)

            for bcast in targets:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.settimeout(0.2)
                    sock.sendto(payload, (bcast, DISCOVERY_UDP_PORT))
                    sock.close()
                except OSError:
                    pass
            await asyncio.sleep(1.5)

    def _on_udp_packet(self, data: bytes, addr: tuple) -> None:
        try:
            obj = json.loads(data.decode("utf-8"))
        except Exception:
            return
        if obj.get("app") != APP_TAG or obj.get("deviceId") == self.device_id:
            return
        ip = addr[0]
        did = str(obj.get("deviceId", ""))
        if not did:
            return
        self.discovered_peers[did] = DiscoveredPeer(
            ip=ip,
            port=int(obj.get("port", SERVER_TCP_PORTS[0])),
            device_id=did,
            name=str(obj.get("name", "دستگاه ناشناس")),
            platform=str(obj.get("platform", "unknown")),
            code_hash=str(obj.get("codeHash", "")),
            last_seen=time.time(),
        )

    # ---------------- HTTP Server Handlers (Host Role) ----------------

    async def _handle_ping(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "app": APP_TAG,
                "v": PROTOCOL_VERSION,
                "deviceId": self.device_id,
                "name": self.device_name,
                "platform": self.platform,
                "port": self.tcp_port,
            }
        )

    async def _handle_pair(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "BAD_REQUEST"}, status=400)

        entered = str(body.get("code", "")).strip()
        if entered != self.code:
            return web.json_response({"ok": False, "error": "INVALID_CODE"}, status=403)

        peer_did = str(body.get("deviceId", uuid.uuid4().hex))
        # Replace stale session from same deviceId if reconnecting
        for old_tok, old_sess in list(self.sessions.items()):
            if old_sess.peer_device_id == peer_did:
                await self.disconnect(token=old_tok, notify_peer=False)

        if not self.sessions:
            self.session_seq += 1

        token = uuid.uuid4().hex
        peer_ip = request.remote or ""
        peer_name = str(body.get("name", "دستگاه مقابل"))
        peer_platform = str(body.get("platform", "unknown"))

        sess = PeerSession(
            role="host",
            token=token,
            peer_ip=peer_ip,
            peer_port=int(body.get("port", SERVER_TCP_PORTS[0])),
            peer_name=peer_name,
            peer_platform=peer_platform,
            peer_device_id=peer_did,
        )
        self.sessions[token] = sess
        self._emit("sessions_changed", sessions=list(self.sessions.values()))
        self._emit(
            "connected",
            token=token,
            peer_name=peer_name,
            peer_platform=peer_platform,
            peer_ip=peer_ip,
            role="host",
        )
        return web.json_response(
            {
                "ok": True,
                "sessionToken": token,
                "deviceId": self.device_id,
                "name": self.device_name,
                "platform": self.platform,
            }
        )

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "")
        sess = self.sessions.get(token)
        if not sess or sess.role != "host":
            return web.Response(status=401, text="Unauthorized")

        ws = web.WebSocketResponse(heartbeat=15.0)
        await ws.prepare(request)
        self._host_ws[token] = ws

        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._on_ws_message(token, msg.data)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    break
        finally:
            if self._host_ws.get(token) is ws:
                self._host_ws.pop(token, None)
                if token in self.sessions:
                    await self.disconnect(token=token, notify_peer=False)
        return ws

    async def _handle_upload_status(self, request: web.Request) -> web.Response:
        token = request.query.get("token", "") or request.headers.get("X-Session-Token", "")
        sess = self.sessions.get(token)
        if not sess or sess.role != "host":
            return web.json_response({"ok": False}, status=401)
        file_id = request.match_info.get("file_id", "")
        entry = self._upload_partials.get(file_id)
        offset = entry[0].stat().st_size if (entry and entry[0].exists()) else 0
        return web.json_response({"ok": True, "offset": offset})

    async def _handle_upload(self, request: web.Request) -> web.Response:
        token = request.headers.get("X-Session-Token", "")
        sess = self.sessions.get(token)
        if not sess or sess.role != "host":
            return web.json_response({"ok": False, "error": "UNAUTHORIZED"}, status=401)

        file_id = request.headers.get("X-File-Id") or uuid.uuid4().hex
        b64_name = request.headers.get("X-File-Name-B64", "")
        raw_name = decode_filename_b64(b64_name) if b64_name else request.headers.get("X-File-Name", "file")
        try:
            file_size = int(request.headers.get("X-File-Size", "0"))
        except ValueError:
            file_size = 0
        try:
            resume_offset = max(0, int(request.headers.get("X-Resume-Offset", "0")))
        except ValueError:
            resume_offset = 0

        self._paused_ids.discard(file_id)

        existing = self._upload_partials.get(file_id)
        if existing and resume_offset > 0 and existing[0].exists():
            part_path, dest = existing
            if part_path.stat().st_size > resume_offset:
                with open(part_path, "r+b") as tf:
                    tf.truncate(resume_offset)
            elif part_path.stat().st_size < resume_offset:
                resume_offset = part_path.stat().st_size
        else:
            dest = unique_dest_path(self.save_dir, raw_name)
            part_path = dest.with_name(f"{dest.name}.fdpart")
            resume_offset = 0
            self._upload_partials[file_id] = (part_path, dest)

        item = self._transfers.get(file_id) or TransferItem(
            file_id=file_id,
            file_name=dest.name,
            file_size=file_size,
            direction="receive",
            status="transferring",
            local_path=str(dest),
            session_seq=self.session_seq,
            session_token=token,
            peer_name=sess.peer_name,
        )
        item.status = "transferring"
        item.transferred = resume_offset
        self._transfers[file_id] = item
        self._emit("transfer_updated", item=item)

        t0 = time.monotonic()
        last_ui = t0
        received = resume_offset
        mode = "ab" if resume_offset > 0 else "wb"
        try:
            with open(part_path, mode, buffering=4 * 1024 * 1024) as f:
                while True:
                    if file_id in self._cancelled_ids:
                        raise asyncio.CancelledError("cancelled")
                    if file_id in self._paused_ids:
                        raise asyncio.CancelledError("paused")
                    chunk = await request.content.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    f.write(chunk)
                    received += len(chunk)
                    now = time.monotonic()
                    if now - last_ui >= 0.12:
                        elapsed = max(0.001, now - t0)
                        item.transferred = received
                        item.speed_bps = (received - resume_offset) / elapsed
                        self._emit("transfer_updated", item=item)
                        last_ui = now

            if file_id in self._cancelled_ids:
                raise asyncio.CancelledError("cancelled")
            if file_id in self._paused_ids:
                raise asyncio.CancelledError("paused")

            # Check if paused/truncated mid-stream by client abort
            if file_size > 0 and received < file_size:
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
                return web.json_response({"ok": False, "paused": True, "bytes": received}, status=499)

            if dest.exists():
                dest = unique_dest_path(self.save_dir, dest.name)
            part_path.replace(dest)
            self._upload_partials.pop(file_id, None)

            elapsed = max(0.001, time.monotonic() - t0)
            item.transferred = received
            if item.file_size <= 0:
                item.file_size = received
            item.speed_bps = max(0.0, (received - resume_offset) / elapsed)
            item.local_path = str(dest)
            item.status = "done"
            self._emit("transfer_updated", item=item)
            self._emit("file_received", item=item)
            return web.json_response({"ok": True, "savedName": dest.name, "bytes": received})
        except asyncio.CancelledError as ce:
            if file_id in self._paused_ids or str(ce) == "paused":
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
                return web.json_response({"ok": False, "paused": True}, status=499)
            item.status = "cancelled"
            item.error = "لغو شد"
            self._emit("transfer_updated", item=item)
            self._cleanup_partial(self._upload_partials.pop(file_id, None))
            return web.json_response({"ok": False, "error": "CANCELLED"}, status=499)
        except Exception as exc:
            if file_id in self._paused_ids:
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
                return web.json_response({"ok": False, "paused": True}, status=499)
            if file_size > 0 and received < file_size:
                # Keep partial for resume on network drop
                item.transferred = received
                item.status = "paused"
                item.error = "ارتباط قطع شد (قابل ادامه)"
                self._emit("transfer_updated", item=item)
                return web.json_response({"ok": False, "paused": True}, status=499)
            item.status = "error"
            item.error = str(exc)
            self._emit("transfer_updated", item=item)
            self._cleanup_partial(self._upload_partials.pop(file_id, None))
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "")
        sess = self.sessions.get(token)
        if not sess:
            return web.Response(status=401, text="Unauthorized")

        file_id = request.match_info.get("file_id", "")
        offer = self._outgoing_offers.get(file_id)
        if not offer or offer[1] != token or not offer[0].is_file():
            return web.Response(status=404, text="File not found")

        path = offer[0]
        total_size = path.stat().st_size

        # Parse Range: bytes=<offset>-
        offset = 0
        range_hdr = request.headers.get("Range", "")
        if range_hdr.startswith("bytes="):
            start_s = range_hdr[6:].split("-")[0].strip()
            if start_s.isdigit():
                offset = min(total_size, max(0, int(start_s)))

        remaining = total_size - offset
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(remaining),
            "Accept-Ranges": "bytes",
        }
        if offset > 0:
            headers["Content-Range"] = f"bytes {offset}-{max(offset, total_size - 1)}/{total_size}"
            resp = web.StreamResponse(status=206, headers=headers)
        else:
            resp = web.StreamResponse(status=200, headers=headers)
        await resp.prepare(request)

        item = self._transfers.get(file_id)
        if item:
            item.status = "transferring"
            item.transferred = offset
            self._emit("transfer_updated", item=item)

        t0 = time.monotonic()
        last_ui = t0
        sent = offset
        completed = False
        try:
            with open(path, "rb", buffering=4 * 1024 * 1024) as f:
                if offset > 0:
                    f.seek(offset)
                while True:
                    if file_id in self._cancelled_ids:
                        raise asyncio.CancelledError("cancelled")
                    if file_id in self._paused_ids:
                        raise asyncio.CancelledError("paused")
                    chunk = f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    await resp.write(chunk)
                    sent += len(chunk)
                    now = time.monotonic()
                    if item and (now - last_ui >= 0.12):
                        item.transferred = sent
                        item.speed_bps = (sent - offset) / max(0.001, now - t0)
                        self._emit("transfer_updated", item=item)
                        last_ui = now
            await resp.write_eof()
            completed = (sent >= total_size)
            if item and completed:
                item.transferred = sent
                item.speed_bps = (sent - offset) / max(0.001, time.monotonic() - t0)
                item.status = "done"
                self._emit("transfer_updated", item=item)
        except asyncio.CancelledError as ce:
            if item:
                if file_id in self._paused_ids or str(ce) == "paused":
                    item.status = "paused"
                    item.error = "متوقف شده"
                else:
                    item.status = "cancelled"
                    item.error = "لغو شد"
                self._emit("transfer_updated", item=item)
        except Exception as exc:
            if item:
                if file_id in self._paused_ids:
                    item.status = "paused"
                    item.error = "متوقف شده"
                elif file_id in self._cancelled_ids:
                    item.status = "cancelled"
                    item.error = "لغو شد"
                else:
                    item.status = "paused" if sent < total_size else "error"
                    item.error = str(exc)
                self._emit("transfer_updated", item=item)
        finally:
            if completed or file_id in self._cancelled_ids:
                self._outgoing_offers.pop(file_id, None)
        return resp

    @staticmethod
    def _cleanup_partial(entry: Optional[Tuple[Path, Path]]) -> None:
        if not entry:
            return
        try:
            if entry[0].exists():
                entry[0].unlink()
        except OSError:
            pass

    # ---------------- Client Pairing & Connection ----------------

    async def connect_with_qr_or_code(
        self, raw_input: str
    ) -> tuple[bool, str]:
        parsed = parse_qr_uri(raw_input)
        if not parsed:
            return False, "کد یا لینک QR معتبر نیست."
        code, ip, port = parsed
        return await self.connect_with_code(code, manual_ip=ip, manual_port=port)

    async def connect_with_code(
        self, code: str, manual_ip: Optional[str] = None, manual_port: Optional[int] = None
    ) -> tuple[bool, str]:
        clean_code = code.strip()
        if not clean_code or len(clean_code) < 4:
            return False, "لطفاً کد ۶ رقمی دستگاه مقابل را به درستی وارد کنید."

        if clean_code == self.code and not manual_ip:
            return False, "این کد متعلق به همین دستگاه است! کد دستگاه مقابل را وارد کنید."

        self.interfaces = get_local_interfaces()
        if not self.interfaces and not manual_ip:
            return False, "هیچ شبکه وای‌فای یا هات‌اسپاتی یافت نشد. لطفاً ابتدا به وای‌فای مشترک یا هات‌اسپات وصل شوید."

        target_hash = hash_code(clean_code)
        candidates: List[tuple[str, int]] = []

        if manual_ip:
            if manual_port:
                candidates.append((manual_ip.strip(), manual_port))
            for p in SERVER_TCP_PORTS[:3]:
                if (manual_ip.strip(), p) not in candidates:
                    candidates.append((manual_ip.strip(), p))
        else:
            for peer in list(self.discovered_peers.values()):
                if peer.code_hash == target_hash:
                    candidates.append((peer.ip, peer.port))
            for peer in list(self.discovered_peers.values()):
                pair = (peer.ip, peer.port)
                if pair not in candidates:
                    candidates.append(pair)

        timeout = aiohttp.ClientTimeout(total=2.0, connect=0.6)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            for ip, port in candidates:
                res = await self._try_pair_endpoint(http, ip, port, clean_code)
                if res[0] == "paired":
                    return True, res[1]

            if manual_ip and manual_port is None:
                return False, "دستگاه با این آدرس پیدا نشد یا کد اشتباه است."

            scan_ips = get_scan_targets(self.interfaces)
            if not scan_ips:
                return False, "دستگاهی در شبکه محلی پیدا نشد."

            sem = asyncio.Semaphore(80)
            found_hosts: List[tuple[str, int]] = []

            async def probe_ip(ip_addr: str) -> None:
                async with sem:
                    for p in SERVER_TCP_PORTS[:2]:
                        try:
                            async with http.get(
                                f"http://{ip_addr}:{p}/api/ping",
                                timeout=aiohttp.ClientTimeout(total=0.65, connect=0.45),
                            ) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    if data.get("app") == APP_TAG and data.get("deviceId") != self.device_id:
                                        found_hosts.append((ip_addr, p))
                                    return
                        except Exception:
                            pass

            await asyncio.gather(*(probe_ip(ip_addr) for ip_addr in scan_ips))

            if not found_hosts:
                return False, "هیچ دستگاهی با برنامه FastDrop روی این وای‌فای/هات‌اسپات پیدا نشد."

            wrong_code_seen = False
            for ip, port in found_hosts:
                res = await self._try_pair_endpoint(http, ip, port, clean_code)
                if res[0] == "paired":
                    return True, res[1]
                if res[0] == "wrong_code":
                    wrong_code_seen = True

            if wrong_code_seen:
                return False, "کد وارد شده با کد دستگاه مقابل مطابقت ندارد."
            return False, "امکان اتصال به دستگاه مقابل برقرار نشد."

    async def _try_pair_endpoint(
        self, http: aiohttp.ClientSession, ip: str, port: int, code: str
    ) -> tuple[str, str]:
        try:
            async with http.post(
                f"http://{ip}:{port}/api/pair",
                json={
                    "code": code,
                    "deviceId": self.device_id,
                    "name": self.device_name,
                    "platform": self.platform,
                    "port": self.tcp_port,
                },
                timeout=aiohttp.ClientTimeout(total=2.0, connect=0.8),
            ) as resp:
                if resp.status == 403:
                    return "wrong_code", "کد اشتباه است"
                if resp.status != 200:
                    return "error", f"HTTP {resp.status}"
                data = await resp.json()
                if not data.get("ok"):
                    return "wrong_code", "کد اشتباه است"

                peer_did = data.get("deviceId", "")
                for old_tok, old_sess in list(self.sessions.items()):
                    if old_sess.peer_device_id == peer_did:
                        await self.disconnect(token=old_tok, notify_peer=False)

                if not self.sessions:
                    self.session_seq += 1

                token = data["sessionToken"]
                peer_name = data.get("name", "دستگاه مقابل")
                peer_platform = data.get("platform", "unknown")

                sess = PeerSession(
                    role="client",
                    token=token,
                    peer_ip=ip,
                    peer_port=port,
                    peer_name=peer_name,
                    peer_platform=peer_platform,
                    peer_device_id=peer_did,
                )
                self.sessions[token] = sess
                asyncio.create_task(self._run_client_ws(ip, port, token))
                self._emit("sessions_changed", sessions=list(self.sessions.values()))
                self._emit(
                    "connected",
                    token=token,
                    peer_name=peer_name,
                    peer_platform=peer_platform,
                    peer_ip=ip,
                    role="client",
                )
                return "paired", f"متصل شد به {peer_name}"
        except Exception as exc:
            return "error", str(exc)

    async def _run_client_ws(self, ip: str, port: int, token: str) -> None:
        session = aiohttp.ClientSession()
        self._client_http[token] = session
        try:
            async with session.ws_connect(
                f"http://{ip}:{port}/api/ws?token={token}",
                heartbeat=15.0,
            ) as ws:
                self._client_ws[token] = ws
                await ws.send_json(
                    {
                        "type": "HELLO",
                        "name": self.device_name,
                        "platform": self.platform,
                        "deviceId": self.device_id,
                    }
                )
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._on_ws_message(token, msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
        except Exception:
            pass
        finally:
            self._client_ws.pop(token, None)
            await session.close()
            self._client_http.pop(token, None)
            if token in self.sessions:
                await self.disconnect(token=token, notify_peer=False)

    async def _send_ws(self, token: str, payload: dict) -> bool:
        sess = self.sessions.get(token)
        if not sess:
            return False
        ws = self._host_ws.get(token) if sess.role == "host" else self._client_ws.get(token)
        if ws is not None and not ws.closed:
            try:
                await ws.send_json(payload)
                return True
            except Exception:
                return False
        return False

    async def send_clipboard_text(self, text: str) -> int:
        sent = 0
        for token in list(self.sessions.keys()):
            if await self._send_ws(token, {"type": "CLIPBOARD_TEXT", "text": text}):
                sent += 1
        return sent

    async def respond_to_request(self, file_id: str, accept: bool) -> None:
        token = self._pending_incoming_tokens.pop(file_id, "")
        if not token:
            return
        mtype = "TRANSFER_ACCEPT" if accept else "TRANSFER_DECLINE"
        await self._send_ws(token, {"type": mtype, "fileId": file_id})
        if not accept:
            item = self._transfers.get(file_id)
            if item:
                item.status = "declined"
                item.error = "رد شد"
                self._emit("transfer_updated", item=item)

    async def _on_ws_message(self, token: str, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except Exception:
            return
        mtype = msg.get("type")
        sess = self.sessions.get(token)
        if not sess:
            return

        if mtype == "TRANSFER_REQUEST":
            fid = str(msg.get("fileId", ""))
            fname = str(msg.get("fileName", "file"))
            fsize = int(msg.get("fileSize", 0))
            if not self.require_approval:
                await self._send_ws(token, {"type": "TRANSFER_ACCEPT", "fileId": fid})
            else:
                self._pending_incoming_tokens[fid] = token
                self._emit(
                    "incoming_request",
                    file_id=fid,
                    token=token,
                    peer_name=sess.peer_name,
                    file_name=fname,
                    file_size=fsize,
                )
        elif mtype == "TRANSFER_ACCEPT":
            fid = str(msg.get("fileId", ""))
            self._approval_results[fid] = True
            ev = self._approval_waiters.get(fid)
            if ev:
                ev.set()
        elif mtype == "TRANSFER_DECLINE":
            fid = str(msg.get("fileId", ""))
            self._approval_results[fid] = False
            ev = self._approval_waiters.get(fid)
            if ev:
                ev.set()
        elif mtype == "FILE_OFFER" and sess.role == "client":
            fid = str(msg.get("fileId", uuid.uuid4().hex))
            fname = str(msg.get("fileName", "file"))
            fsize = int(msg.get("fileSize", 0))
            asyncio.create_task(self._client_pull_file(token, fid, fname, fsize))
        elif mtype == "FILE_PAUSE":
            fid = str(msg.get("fileId", ""))
            if fid:
                self._apply_local_pause(fid)
        elif mtype == "FILE_CANCEL":
            fid = str(msg.get("fileId", ""))
            if fid:
                self._apply_local_cancel(fid)
        elif mtype == "CLIPBOARD_TEXT":
            txt = str(msg.get("text", ""))
            if txt:
                self._emit("clipboard_received", peer_name=sess.peer_name, text=txt, token=token)
        elif mtype == "BYE":
            await self.disconnect(token=token, notify_peer=False)

    async def disconnect(self, token: Optional[str] = None, notify_peer: bool = True) -> None:
        tokens = [token] if token else list(self.sessions.keys())
        had_any = bool(self.sessions)
        for tok in tokens:
            sess = self.sessions.pop(tok, None)
            if not sess:
                continue
            if notify_peer:
                ws = self._host_ws.get(tok) if sess.role == "host" else self._client_ws.get(tok)
                if ws is not None and not ws.closed:
                    try:
                        await ws.send_json({"type": "BYE"})
                    except Exception:
                        pass
            hws = self._host_ws.pop(tok, None)
            if hws and not hws.closed:
                try:
                    await hws.close()
                except Exception:
                    pass
            cws = self._client_ws.pop(tok, None)
            if cws and not cws.closed:
                try:
                    await cws.close()
                except Exception:
                    pass
            # Clean up pending offers for this token
            for fid in [k for k, v in self._outgoing_offers.items() if v[1] == tok]:
                self._outgoing_offers.pop(fid, None)

        self._emit("sessions_changed", sessions=list(self.sessions.values()))
        if had_any and not self.sessions:
            self._emit("disconnected")

    # ---------------- Sending, Pausing, Resuming & Cancelling ----------------

    def enqueue_files(self, paths: List[str], target_tokens: Optional[List[str]] = None) -> List[TransferItem]:
        added: List[TransferItem] = []
        tokens = target_tokens or list(self.sessions.keys())
        if not tokens:
            return added

        for p_str in paths:
            p = Path(p_str)
            if not p.is_file():
                continue
            size = p.stat().st_size
            for tok in tokens:
                sess = self.sessions.get(tok)
                if not sess:
                    continue
                file_id = uuid.uuid4().hex
                item = TransferItem(
                    file_id=file_id,
                    file_name=p.name,
                    file_size=size,
                    direction="send",
                    status="queued",
                    local_path=str(p),
                    session_seq=self.session_seq,
                    session_token=tok,
                    peer_name=sess.peer_name,
                )
                self._transfers[file_id] = item
                self._send_sources[file_id] = (p, tok)
                self._emit("transfer_updated", item=item)
                self._send_queue.put_nowait((file_id, p, tok))
                added.append(item)
        return added

    def _apply_local_pause(self, file_id: str) -> None:
        self._paused_ids.add(file_id)
        task = self._active_tasks.pop(file_id, None)
        if task and not task.done():
            task.cancel()
        item = self._transfers.get(file_id)
        if item and item.status in ("queued", "waiting_accept", "transferring"):
            item.status = "paused"
            item.error = "متوقف شده"
            self._emit("transfer_updated", item=item)

    async def pause_transfer(self, file_id: str) -> None:
        item = self._transfers.get(file_id)
        self._apply_local_pause(file_id)
        if item and item.session_token:
            await self._send_ws(item.session_token, {"type": "FILE_PAUSE", "fileId": file_id})

    async def resume_transfer(self, file_id: str) -> None:
        item = self._transfers.get(file_id)
        if not item or item.status != "paused":
            return
        tok = item.session_token
        sess = self.sessions.get(tok)
        if not sess:
            return
        self._paused_ids.discard(file_id)
        self._cancelled_ids.discard(file_id)

        if item.direction == "send":
            src = self._send_sources.get(file_id)
            if not src or not src[0].is_file():
                return
            if sess.role == "host":
                # Re-offer with same file_id so client pulls Range from its partial offset
                item.status = "queued"
                self._emit("transfer_updated", item=item)
                self._outgoing_offers[file_id] = (src[0], tok)
                await self._send_ws(
                    tok,
                    {
                        "type": "FILE_OFFER",
                        "fileId": file_id,
                        "fileName": src[0].name,
                        "fileSize": src[0].stat().st_size,
                    },
                )
            else:
                item.status = "queued"
                self._emit("transfer_updated", item=item)
                self._send_queue.put_nowait((file_id, src[0], tok))
        elif item.direction == "receive" and sess.role == "client":
            asyncio.create_task(self._client_pull_file(tok, file_id, item.file_name, item.file_size))

    def _apply_local_cancel(self, file_id: str) -> None:
        self._cancelled_ids.add(file_id)
        self._paused_ids.discard(file_id)
        self._outgoing_offers.pop(file_id, None)
        ev = self._approval_waiters.pop(file_id, None)
        if ev:
            self._approval_results[file_id] = False
            ev.set()
        task = self._active_tasks.pop(file_id, None)
        if task and not task.done():
            task.cancel()
        self._cleanup_partial(self._upload_partials.pop(file_id, None))
        self._cleanup_partial(self._download_partials.pop(file_id, None))
        item = self._transfers.get(file_id)
        if item and item.status in ("queued", "waiting_accept", "transferring", "paused"):
            item.status = "cancelled"
            item.error = "لغو شد"
            self._emit("transfer_updated", item=item)

    async def cancel_transfer(self, file_id: str) -> None:
        item = self._transfers.get(file_id)
        tok = item.session_token if item else ""
        self._apply_local_cancel(file_id)
        if tok:
            await self._send_ws(tok, {"type": "FILE_CANCEL", "fileId": file_id})

    async def _wait_for_approval(self, token: str, file_id: str, path: Path) -> bool:
        item = self._transfers.get(file_id)
        # Skip approval dialog on resume if partial already started
        if item and item.transferred > 0:
            return True

        ev = asyncio.Event()
        self._approval_waiters[file_id] = ev
        if item:
            item.status = "waiting_accept"
            self._emit("transfer_updated", item=item)

        ok_ws = await self._send_ws(
            token,
            {
                "type": "TRANSFER_REQUEST",
                "fileId": file_id,
                "fileName": path.name,
                "fileSize": path.stat().st_size,
            },
        )
        if not ok_ws:
            self._approval_waiters.pop(file_id, None)
            return False

        try:
            await asyncio.wait_for(ev.wait(), timeout=300.0)
        except asyncio.TimeoutError:
            self._approval_waiters.pop(file_id, None)
            return False

        self._approval_waiters.pop(file_id, None)
        return bool(self._approval_results.pop(file_id, False))

    async def _send_worker_loop(self) -> None:
        while self._running:
            file_id, path, tok = await self._send_queue.get()
            try:
                if file_id in self._cancelled_ids or file_id in self._paused_ids:
                    continue
                sess = self.sessions.get(tok)
                if not sess:
                    item = self._transfers.get(file_id)
                    if item:
                        item.status = "error"
                        item.error = "اتصال برقرار نیست"
                        self._emit("transfer_updated", item=item)
                    continue

                # Ensure WS is ready briefly
                for _ in range(30):
                    ws = self._host_ws.get(tok) if sess.role == "host" else self._client_ws.get(tok)
                    if ws is not None and not ws.closed:
                        break
                    await asyncio.sleep(0.05)

                approved = await self._wait_for_approval(tok, file_id, path)
                if file_id in self._cancelled_ids or file_id in self._paused_ids:
                    continue
                if not approved:
                    item = self._transfers.get(file_id)
                    if item and item.status not in ("cancelled", "paused"):
                        item.status = "declined"
                        item.error = "توسط گیرنده رد شد"
                        self._emit("transfer_updated", item=item)
                    continue

                coro = (
                    self._client_push_file(tok, file_id, path)
                    if sess.role == "client"
                    else self._host_offer_file(tok, file_id, path)
                )
                t = asyncio.create_task(coro)
                self._active_tasks[file_id] = t
                await t
            except asyncio.CancelledError:
                item = self._transfers.get(file_id)
                if item and item.status not in ("done", "paused", "cancelled", "declined"):
                    item.status = "paused" if file_id in self._paused_ids else "cancelled"
                    item.error = "متوقف شده" if file_id in self._paused_ids else "لغو شد"
                    self._emit("transfer_updated", item=item)
            except Exception as exc:
                item = self._transfers.get(file_id)
                if item:
                    item.status = "error"
                    item.error = str(exc)
                    self._emit("transfer_updated", item=item)
            finally:
                self._active_tasks.pop(file_id, None)
                self._send_queue.task_done()

    async def _host_offer_file(self, token: str, file_id: str, path: Path) -> None:
        self._outgoing_offers[file_id] = (path, token)
        await self._send_ws(
            token,
            {
                "type": "FILE_OFFER",
                "fileId": file_id,
                "fileName": path.name,
                "fileSize": path.stat().st_size,
            },
        )
        for _ in range(36000):
            if file_id not in self._outgoing_offers or token not in self.sessions:
                break
            if file_id in self._paused_ids or file_id in self._cancelled_ids:
                break
            await asyncio.sleep(0.1)

    async def _client_push_file(self, token: str, file_id: str, path: Path) -> None:
        sess = self.sessions.get(token)
        if not sess:
            return
        item = self._transfers[file_id]
        size = path.stat().st_size
        item.status = "transferring"
        self._emit("transfer_updated", item=item)

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            # Query receiver's partial offset before pushing (resume-safe!)
            offset = 0
            try:
                async with http.get(
                    f"http://{sess.peer_ip}:{sess.peer_port}/api/upload-status/{file_id}?token={sess.token}"
                ) as sresp:
                    if sresp.status == 200:
                        sdata = await sresp.json()
                        offset = min(size, max(0, int(sdata.get("offset", 0))))
            except Exception:
                offset = 0

            item.transferred = offset
            t0 = time.monotonic()

            async def file_chunks():
                sent = offset
                last_ui = t0
                with open(path, "rb", buffering=4 * 1024 * 1024) as f:
                    if offset > 0:
                        f.seek(offset)
                    while True:
                        if file_id in self._cancelled_ids:
                            raise asyncio.CancelledError("cancelled")
                        if file_id in self._paused_ids:
                            raise asyncio.CancelledError("paused")
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        yield chunk
                        sent += len(chunk)
                        now = time.monotonic()
                        if now - last_ui >= 0.12:
                            item.transferred = sent
                            item.speed_bps = (sent - offset) / max(0.001, now - t0)
                            self._emit("transfer_updated", item=item)
                            last_ui = now

            remaining = size - offset
            headers = {
                "X-Session-Token": sess.token,
                "X-File-Id": file_id,
                "X-File-Name-B64": encode_filename_b64(path.name),
                "X-File-Size": str(size),
                "X-Resume-Offset": str(offset),
                "Content-Type": "application/octet-stream",
                "Content-Length": str(remaining),
            }
            async with http.post(
                f"http://{sess.peer_ip}:{sess.peer_port}/api/upload",
                data=file_chunks(),
                headers=headers,
            ) as resp:
                if resp.status == 200:
                    item.transferred = size
                    item.speed_bps = remaining / max(0.001, time.monotonic() - t0)
                    item.status = "done"
                    self._emit("transfer_updated", item=item)
                elif file_id in self._paused_ids:
                    item.status = "paused"
                    item.error = "متوقف شده"
                    self._emit("transfer_updated", item=item)
                elif file_id in self._cancelled_ids:
                    item.status = "cancelled"
                    item.error = "لغو شد"
                    self._emit("transfer_updated", item=item)
                else:
                    txt = await resp.text()
                    item.status = "error"
                    item.error = f"خطا: {resp.status} {txt}"
                    self._emit("transfer_updated", item=item)

    async def _client_pull_file(self, token: str, file_id: str, file_name: str, file_size: int) -> None:
        sess = self.sessions.get(token)
        if not sess:
            return
        self._paused_ids.discard(file_id)

        existing = self._download_partials.get(file_id)
        if existing and existing[0].exists():
            part_path, dest = existing
            offset = part_path.stat().st_size
        else:
            dest = unique_dest_path(self.save_dir, file_name)
            part_path = dest.with_name(f"{dest.name}.fdpart")
            offset = 0
            self._download_partials[file_id] = (part_path, dest)

        item = self._transfers.get(file_id) or TransferItem(
            file_id=file_id,
            file_name=dest.name,
            file_size=file_size,
            direction="receive",
            status="transferring",
            local_path=str(dest),
            session_seq=self.session_seq,
            session_token=token,
            peer_name=sess.peer_name,
        )
        item.status = "transferring"
        item.transferred = offset
        self._transfers[file_id] = item
        self._emit("transfer_updated", item=item)

        task = asyncio.current_task()
        if task:
            self._active_tasks[file_id] = task
        t0 = time.monotonic()
        last_ui = t0
        received = offset
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=120)
        try:
            headers = {"Range": f"bytes={offset}-"} if offset > 0 else {}
            async with aiohttp.ClientSession(timeout=timeout) as http:
                url = f"http://{sess.peer_ip}:{sess.peer_port}/api/download/{file_id}?token={sess.token}"
                async with http.get(url, headers=headers) as resp:
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"HTTP {resp.status}")
                    mode = "ab" if (offset > 0 and resp.status == 206) else "wb"
                    if mode == "wb":
                        received = 0
                        offset = 0
                    with open(part_path, mode, buffering=4 * 1024 * 1024) as f:
                        async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                            if file_id in self._cancelled_ids:
                                raise asyncio.CancelledError("cancelled")
                            if file_id in self._paused_ids:
                                raise asyncio.CancelledError("paused")
                            f.write(chunk)
                            received += len(chunk)
                            now = time.monotonic()
                            if now - last_ui >= 0.12:
                                item.transferred = received
                                item.speed_bps = (received - offset) / max(0.001, now - t0)
                                self._emit("transfer_updated", item=item)
                                last_ui = now

            if file_size > 0 and received < file_size:
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
                return

            if dest.exists():
                dest = unique_dest_path(self.save_dir, dest.name)
            part_path.replace(dest)
            self._download_partials.pop(file_id, None)

            item.transferred = received
            if item.file_size <= 0:
                item.file_size = received
            item.speed_bps = max(0.0, (received - offset) / max(0.001, time.monotonic() - t0))
            item.local_path = str(dest)
            item.status = "done"
            self._emit("transfer_updated", item=item)
            self._emit("file_received", item=item)
        except asyncio.CancelledError as ce:
            if file_id in self._paused_ids or str(ce) == "paused":
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
            else:
                item.status = "cancelled"
                item.error = "لغو شد"
                self._emit("transfer_updated", item=item)
                self._cleanup_partial(self._download_partials.pop(file_id, None))
        except Exception as exc:
            if file_id in self._paused_ids:
                item.transferred = received
                item.status = "paused"
                item.error = "متوقف شده"
                self._emit("transfer_updated", item=item)
            elif file_size > 0 and received < file_size:
                item.transferred = received
                item.status = "paused"
                item.error = "ارتباط قطع شد (قابل ادامه)"
                self._emit("transfer_updated", item=item)
            else:
                item.status = "error"
                item.error = str(exc)
                self._emit("transfer_updated", item=item)
                self._cleanup_partial(self._download_partials.pop(file_id, None))
        finally:
            self._active_tasks.pop(file_id, None)
