"""Comprehensive end-to-end test for FastDrop LAN Protocol v2."""

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path

from core.protocol import HamErsalEngine, build_qr_uri


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


async def run_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        dir_a = tmp_path / "recv_a"
        dir_b = tmp_path / "recv_b"
        dir_c = tmp_path / "recv_c"
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        file1 = src_dir / "فایل تستی_گزارش.bin"
        file1.write_bytes(os.urandom(3 * 1024 * 1024 + 123))
        file2 = src_dir / "empty_zero.txt"
        file2.write_bytes(b"")
        file3 = src_dir / "عکس و سند.dat"
        file3.write_bytes(os.urandom(2500 * 1024 + 7))
        file4 = src_dir / "پخش_گروهی.bin"
        file4.write_bytes(os.urandom(1200 * 1024 + 55))
        file_decline = src_dir / "رد_شده.txt"
        file_decline.write_bytes(b"should not arrive")

        clip_received_a = []
        clip_received_b = []
        pending_reqs_a = []

        def on_a(evt, data):
            if evt == "clipboard_received":
                clip_received_a.append(data["text"])
            elif evt == "incoming_request":
                pending_reqs_a.append(data)

        def on_b(evt, data):
            if evt == "clipboard_received":
                clip_received_b.append(data["text"])

        eng_a = HamErsalEngine("Laptop-A", save_dir=dir_a, on_event=on_a)
        eng_b = HamErsalEngine("Phone-B", save_dir=dir_b, on_event=on_b)
        eng_c = HamErsalEngine("Phone-C", save_dir=dir_c)

        eng_a.require_approval = True
        eng_b.require_approval = False
        eng_c.require_approval = False

        await eng_a.start()
        await eng_b.start()
        await eng_c.start()
        try:
            # 1) Wrong code rejected
            ok_bad, _ = await eng_b.connect_with_code("000000", manual_ip="127.0.0.1", manual_port=eng_a.tcp_port)
            assert not ok_bad

            # 2) Pair B and C to Host A simultaneously (multi-device + QR URI!)
            qr_uri = build_qr_uri(eng_a.code, "127.0.0.1", eng_a.tcp_port)
            ok_b, msg_b = await eng_b.connect_with_qr_or_code(qr_uri)
            assert ok_b, f"QR pair B failed: {msg_b}"
            ok_c, msg_c = await eng_c.connect_with_code(eng_a.code, manual_ip="127.0.0.1", manual_port=eng_a.tcp_port)
            assert ok_c, f"Pair C failed: {msg_c}"
            await asyncio.sleep(0.3)
            assert len(eng_a.sessions) == 2, f"Expected 2 connected sessions on A, got {len(eng_a.sessions)}"

            # 3) Clipboard sync B -> A and A -> B
            await eng_b.send_clipboard_text("سلام FastDrop 123")
            await eng_a.send_clipboard_text("https://local.test/ok")
            await asyncio.sleep(0.2)
            assert "سلام FastDrop 123" in clip_received_a
            assert "https://local.test/ok" in clip_received_b

            # 4) Accept / Decline test (B sends file_decline + file1 to A; A declines first, accepts second)
            eng_b.enqueue_files([str(file_decline), str(file1)])
            for _ in range(50):
                if len(pending_reqs_a) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert len(pending_reqs_a) == 2, f"Expected 2 requests on A, got {len(pending_reqs_a)}"
            for req in pending_reqs_a:
                if req["file_name"] == file_decline.name:
                    await eng_a.respond_to_request(req["file_id"], False)
                else:
                    await eng_a.respond_to_request(req["file_id"], True)

            for _ in range(100):
                if (dir_a / file1.name).exists():
                    await asyncio.sleep(0.2)
                    break
                await asyncio.sleep(0.05)

            assert not (dir_a / file_decline.name).exists(), "Declined file should not exist!"
            assert (dir_a / file1.name).exists(), "Accepted file1 missing!"
            assert sha256_file(dir_a / file1.name) == sha256_file(file1)

            # 5) Multi-device broadcast from A -> B & C simultaneously
            eng_a.enqueue_files([str(file4)])
            for _ in range(100):
                if (dir_b / file4.name).exists() and (dir_c / file4.name).exists():
                    await asyncio.sleep(0.2)
                    break
                await asyncio.sleep(0.05)
            assert sha256_file(dir_b / file4.name) == sha256_file(file4), "Broadcast to B mismatch!"
            assert sha256_file(dir_c / file4.name) == sha256_file(file4), "Broadcast to C mismatch!"

            # 6) Pause & Resume test (Client B -> Host A with auto-accept)
            eng_a.require_approval = False
            big_resume = src_dir / "resume_test.bin"
            big_resume.write_bytes(os.urandom(10 * 1024 * 1024))
            items_r = eng_b.enqueue_files([str(big_resume)])
            fid_r = items_r[0].file_id
            await asyncio.sleep(0.05)
            await eng_b.pause_transfer(fid_r)
            await asyncio.sleep(0.2)
            assert eng_b._transfers[fid_r].status == "paused"
            await eng_b.resume_transfer(fid_r)
            for _ in range(120):
                if (dir_a / big_resume.name).exists():
                    await asyncio.sleep(0.2)
                    break
                await asyncio.sleep(0.05)
            assert (dir_a / big_resume.name).exists(), "Resumed file missing!"
            assert sha256_file(dir_a / big_resume.name) == sha256_file(big_resume), "Resumed SHA-256 mismatch!"

            # 7) Cancel queued/active transfer
            cancel_f = src_dir / "لغو_تست.bin"
            cancel_f.write_bytes(os.urandom(4 * 1024 * 1024))
            citems = eng_b.enqueue_files([str(cancel_f)])
            await eng_b.cancel_transfer(citems[0].file_id)
            await asyncio.sleep(0.2)
            assert eng_b._transfers[citems[0].file_id].status == "cancelled"
            assert not (dir_a / cancel_f.name).exists()

            # 8) Clean disconnect
            await eng_b.disconnect(notify_peer=True)
            await eng_c.disconnect(notify_peer=True)
            await asyncio.sleep(0.2)
            assert len(eng_a.sessions) == 0

            print("ALL PROTOCOL V2 TESTS PASSED!")
        finally:
            await eng_c.stop()
            await eng_b.stop()
            await eng_a.stop()


if __name__ == "__main__":
    asyncio.run(run_tests())
