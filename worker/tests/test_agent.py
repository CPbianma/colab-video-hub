import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from worker import comfy_client, debug_tunnel, models_catalog, worker_agent
from worker.comfy_client import ComfyClient, ExecutionError, output_file
from worker.models_catalog import INT8, Cancelled, ModelStore
from worker.worker_agent import Agent, Hub

VIDEO = b"\x00\x00\x00\x18ftypisom0000isommp42"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(10)
JOB = dict(
    model="wan22-14b-i2v",
    worker_id="w",
    job_id="j",
    lease_id="l",
    prompt="scene",
    upload_id="u",
    turbo=True,
)


class MockEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", code=200):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        s = self.server
        s.paths.append(self.path)
        if self.path == "/system_stats":
            self.reply({})
        elif self.path == "/worker/v1/uploads/u":
            self.reply(PNG, "image/png")
        elif self.path == "/history/pid":
            self.reply(
                {
                    "pid": {
                        "outputs": {
                            "other": {"images": [{"filename": "wrong.mp4"}]},
                            s.save: {
                                "images": [
                                    {"filename": "right.mp4", "subfolder": "video"}
                                ]
                            },
                        }
                    }
                }
            )
        elif self.path.startswith("/view?") and "right.mp4" in self.path:
            self.reply(VIDEO, "video/mp4")
        else:
            self.send_error(404)

    def do_POST(self):
        s = self.server
        s.paths.append(self.path)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if (
            self.path.startswith("/worker/")
            and self.headers.get("Authorization") != "Bearer dummy"
        ):
            return self.send_error(401)
        if self.path == "/upload/image":
            s.image = raw
            self.reply({"name": "test.png"})
        elif self.path == "/prompt":
            s.graph = json.loads(raw)["prompt"]
            s.save = next(
                k for k, n in s.graph.items() if n["class_type"] == "SaveVideo"
            )
            self.reply({"prompt_id": "pid"})
        elif self.path.endswith("/complete"):
            s.result = (raw, self.headers["X-Worker-ID"], self.headers["X-Lease-ID"])
            self.reply({"ok": True})
        elif self.path.endswith("/register"):
            self.reply({"worker_id": "w"})
        elif self.path.endswith("/claim"):
            if s.claimed:
                self.reply(b"", code=204)
            else:
                s.claimed = True
                self.reply(JOB)
        elif self.path.endswith("/heartbeat"):
            self.reply({"ok": True, "cancel_job_ids": ["j"]})
        else:
            self.reply({"ok": True})


def event(kind, **fields):
    return json.dumps({"type": kind, "data": {"prompt_id": "pid", **fields}})


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        s = self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockEndpoint)
        s.paths = []
        s.claimed = False
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.url = "http://127.0.0.1:" + str(s.server_port)
        patcher = patch.object(comfy_client, "HTTP", self.url)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = ComfyClient()
        self.addCleanup(self.client.http.close)
        self.models = Mock(root=Path.cwd(), clip=INT8)
        self.models.installed.return_value = []
        self.agent = Agent(
            Hub(self.url, "dummy"),
            "acc1",
            {"gpu_name": "L4"},
            self.models,
            self.client,
            Mock(),
            1,
        )

    @patch("worker.comfy_client.websocket.create_connection")
    def test_pull_to_upload_and_idle(self, connect):
        connect.return_value.recv.side_effect = [
            event("executing", node="86"),
            event("progress", node="86", value=1, max=2),
            event("executing", node=None),
        ]
        self.assertTrue(self.agent.run())
        s = self.server
        self.assertEqual(s.result, (VIDEO, "w", "l"))
        self.assertIn(PNG, s.image)
        self.assertEqual(s.graph["97"]["inputs"]["image"], "test.png")
        self.assertIn("/worker/v1/jobs/j/progress", s.paths)
        self.assertEqual(s.paths[-1], "/worker/v1/deregister")
        self.assertNotIn("/worker/v1/jobs/j/fail", s.paths)
        self.assertTrue(connect.call_args.args[0].startswith("ws://127.0.0.1:8188/ws?"))

    @patch("worker.comfy_client.websocket.create_connection")
    def test_cancel_heartbeat_interrupt(self, connect):
        cancel = threading.Event()
        self.agent.current = (JOB, cancel)

        def receive():
            self.agent.heartbeat()
            return event("progress", value=1, max=4)

        connect.return_value.recv.side_effect = receive
        with self.assertRaises(Cancelled):
            self.client.execute({"5": {"class_type": "SaveVideo"}}, Mock(), cancel)
        self.assertIn("/interrupt", self.server.paths)
        self.assertIn("/queue", self.server.paths)

    @patch("worker.comfy_client.websocket.create_connection")
    def test_error(self, connect):
        connect.return_value.recv.side_effect = [
            event("execution_error", exception_message="OOM")
        ]
        with self.assertRaisesRegex(ExecutionError, "OOM"):
            self.client.execute(
                {"5": {"class_type": "SaveVideo"}}, Mock(), threading.Event()
            )

    def test_output_keys(self):
        for key in ["videos", "gifs", "images"]:
            self.assertEqual(
                output_file(
                    {"1": {"class_type": "SaveVideo"}},
                    {"outputs": {"1": {key: [{"filename": "v.mp4"}]}}},
                )["filename"],
                "v.mp4",
            )
        with self.assertRaises(ExecutionError):
            output_file(
                {"1": {"class_type": "SaveVideo"}},
                {"outputs": {"2": {"images": [{"filename": "wrong.mp4"}]}}},
            )


class WeightTests(unittest.TestCase):
    def test_make_room_before_download_preserves_current_and_evicts_lru(self):
        # Windows lacks flock. Exercise the real file lock on Linux CI.
        lock = (
            patch.dict(sys.modules, {"fcntl": MagicMock()})
            if os.name == "nt"
            else nullcontext()
        )
        names = ["shared.safetensors", "next.safetensors", "last.safetensors"]
        weights = {
            name: {
                "size": 8,
                "path": "vae/" + name,
                "sha256": hashlib.sha256(b"12345678").hexdigest(),
            }
            for name in names
        }
        with (
            tempfile.TemporaryDirectory() as root,
            lock,
            patch.dict(models_catalog.WEIGHTS, weights),
            patch.object(models_catalog, "files_for", return_value=names),
            patch.object(models_catalog, "transfer") as fetch,
            patch.object(models_catalog.shutil, "disk_usage") as disk,
        ):
            cache = ModelStore(root, INT8)
            folder = Path(root) / "vae"
            folder.mkdir()

            def put(name, data, tick):
                p = folder / name
                p.write_bytes(data)
                os.utime(p, (tick, tick))
                return p

            shared = put(names[0], b"12345678", 1)
            resume = put("next.part", b"1234", 2)
            control = put("next.part.aria2", b"map", 2)
            old = put("old.safetensors", b"abcdef", 10)
            recent = put("recent.safetensors", b"uvwxyz", 20)
            unrelated = put("config.json", b"{}", 1)
            orphans = [
                put(k, b"xx", 3)
                for k in (
                    "broken.part",
                    "broken.part.aria2",
                    "lost.aria2",
                    "other.corrupt-123",
                )
            ]
            cache.verified = {
                (p.name, p.stat().st_mtime_ns, p.stat().st_size)
                for p in (old, recent, shared)
            }

            # 8 bytes of debris alone could fit either file but not both.
            # The task needs 12 bytes plus the reserve, preserving recent.
            def disk_state(_):
                freed = sum(2 for p in orphans if not p.exists()) + (
                    0 if old.exists() else 6
                )
                return Mock(free=(4 << 30) + freed)

            disk.side_effect = disk_state

            def download(name, part, cancel):
                self.assertFalse(old.exists())
                self.assertFalse(any(p.exists() for p in orphans))
                self.assertTrue(
                    shared.exists() and recent.exists() and unrelated.exists()
                )
                if name == names[1]:
                    self.assertEqual(resume.read_bytes(), b"1234")
                    self.assertEqual(control.read_bytes(), b"map")
                    control.unlink()
                part.write_bytes(b"12345678")

            fetch.side_effect = download
            cache.ensure("test", True, threading.Event(), Mock())
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                {entry[0] for entry in cache.verified}, set(names) | {recent.name}
            )
            self.assertGreater(shared.stat().st_mtime_ns, recent.stat().st_mtime_ns)
            self.assertTrue(
                all((folder / n).read_bytes() == b"12345678" for n in names)
            )

    def test_insufficient_space_and_cancellation(self):
        name = next(iter(models_catalog.WEIGHTS))
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(models_catalog.shutil, "disk_usage") as disk,
        ):
            cache = ModelStore(root, INT8)
            cancel = threading.Event()
            stale = Path(root) / "stale.safetensors"
            stale.write_bytes(b"x")
            disk.return_value.free = 0
            cancel.set()
            with self.assertRaises(Cancelled):
                cache._make_room([name], cancel, Mock())
            self.assertTrue(stale.exists())
            cancel.clear()
            with self.assertRaisesRegex(OSError, "4 GiB reserve"):
                cache._make_room([name], cancel, Mock())
            self.assertFalse(stale.exists())

    @patch.dict(os.environ, {"HF_TOKEN": "unit-test-secret"})
    def test_aria_token_only_in_stdin(self):
        name = next(iter(models_catalog.WEIGHTS))
        with (
            patch.object(models_catalog.shutil, "which", return_value="aria2c"),
            patch.object(models_catalog.subprocess, "Popen") as popen,
        ):
            process = popen.return_value.__enter__.return_value
            process.poll.return_value = 1
            process.returncode = 1
            with self.assertRaises(OSError) as error:
                models_catalog.transfer(name, Path("vae/test.part"), threading.Event())
            args = popen.call_args.args[0]
            self.assertIn("--input-file=-", args)
            self.assertNotIn("unit-test-secret", " ".join(args))
            self.assertNotIn("HF_TOKEN", popen.call_args.kwargs["env"])
            self.assertNotIn("unit-test-secret", str(error.exception))
            payload = process.stdin.write.call_args.args[0].decode()
            self.assertTrue(payload.startswith(models_catalog.url(name) + "\n"))
            self.assertIn("  out=test.part\n", payload)
            self.assertIn("  header=Authorization: Bearer unit-test-secret\n", payload)

    @patch.dict(os.environ, {"HF_TOKEN": "unit-test-secret"})
    def test_requests_token_range_and_error_redaction(self):
        name = next(iter(models_catalog.WEIGHTS))
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(models_catalog.shutil, "which", return_value=None),
            patch.object(models_catalog.requests, "get") as get,
        ):
            part = Path(root) / "file.part"
            part.write_bytes(b"a")
            resp = get.return_value.__enter__.return_value
            resp.status_code = 206
            resp.iter_content.return_value = [b"b"]
            models_catalog.transfer(name, part, threading.Event())
            self.assertEqual(
                get.call_args.kwargs["headers"],
                {"Range": "bytes=1-", "Authorization": "Bearer unit-test-secret"},
            )
            self.assertEqual(part.read_bytes(), b"ab")
            get.side_effect = models_catalog.requests.RequestException(
                "unit-test-secret"
            )
            with self.assertRaises(OSError) as error:
                models_catalog.transfer(name, part, threading.Event())
            self.assertNotIn("unit-test-secret", str(error.exception))
            del os.environ["HF_TOKEN"]
            with self.assertRaises(OSError):
                models_catalog.transfer(name, part, threading.Event())
            self.assertNotIn("Authorization", get.call_args.kwargs["headers"])

    def test_atomic_verified_download(self):
        key = "a.safetensors"
        meta = dict(
            path="vae/" + key, size=4, sha256=hashlib.sha256(b"good").hexdigest()
        )
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(models_catalog.WEIGHTS, {key: meta}),
            patch.object(models_catalog, "transfer") as fetch,
            patch.object(models_catalog.shutil, "disk_usage") as disk,
        ):
            disk.return_value.free = 4 << 30
            cache = ModelStore(root, INT8)
            dst = Path(root) / "vae" / key
            fetch.side_effect = lambda n, p, c: p.write_bytes(b"nope")
            with self.assertRaises(OSError):
                cache._ensure(key, threading.Event())
            self.assertFalse(dst.exists())
            fetch.side_effect = lambda n, p, c: p.write_bytes(b"good")
            cache._ensure(key, threading.Event())
            cache._ensure(key, threading.Event())
            self.assertEqual(dst.read_bytes(), b"good")
            self.assertEqual(fetch.call_count, 2)

    def test_guard_and_release(self):
        with self.assertRaises(ValueError):
            Hub("http://example.org", "dummy")
        colab = Mock()
        with patch.dict(sys.modules, {"google.colab": colab}):
            worker_agent.release_gpu()
        colab.runtime.unassign.assert_called_once_with()


class RuntimeTests(unittest.TestCase):
    @patch.dict(os.environ)
    @patch.object(Path, "read_text", return_value="MemTotal: 52428800 kB")
    @patch.object(worker_agent.subprocess, "check_output")
    def test_gpu_rates_and_override(self, smi, _):
        os.environ.pop("CU_PER_HOUR", None)
        for gpu, rate in [
            ("T4", 1.8),
            ("L4", 2.2),
            ("A100", 7.5),
            ("H100", 18.5),
            ("unknown", 0),
        ]:
            smi.return_value = f"NVIDIA {gpu}, 24576, 8.9\n"
            self.assertEqual(worker_agent.hardware()[0]["estimated_cu_per_hour"], rate)
        os.environ["CU_PER_HOUR"] = "9.9"
        self.assertEqual(worker_agent.hardware()[0]["estimated_cu_per_hour"], 9.9)

    def test_tunnel_http2(self):
        with (
            patch.object(
                debug_tunnel.subprocess,
                "run",
                side_effect=lambda args, **kw: Path(args[-1]).touch(),
            ),
            patch.object(debug_tunnel.subprocess, "check_output", return_value="hash"),
            patch.object(debug_tunnel.subprocess, "Popen") as run,
            patch.object(debug_tunnel.threading, "Thread"),
            patch.object(debug_tunnel.threading, "Timer"),
        ):
            with debug_tunnel.start():
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--protocol") + 1], "http2")
                self.assertIn("http://127.0.0.1:18188", args)
