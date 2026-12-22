"""Only loopback ComfyUI. Websocket events are advisory, history is authoritative."""

import contextlib
import json
import time
import uuid
from pathlib import Path

import requests
import websocket

from .models_catalog import Cancelled, check

HTTP = "http://127.0.0.1:8188"
WS = "ws://127.0.0.1:8188/ws"
MAX_VIDEO = 500 << 20


class ExecutionError(RuntimeError):
    pass


def output_file(graph, history):
    outputs = history.get("outputs", {})
    ids = [k for k, n in graph.items() if n["class_type"] == "SaveVideo"]
    # Custom workflows can also use video combine nodes.
    for key in ids or list(outputs):
        for group in ("videos", "gifs", "images"):
            for file in outputs.get(key, {}).get(group, []):
                if (
                    isinstance(file, dict)
                    and file.get("filename", "").lower().endswith(".mp4")
                    and file.get("type", "output") == "output"
                ):
                    return {
                        "filename": file["filename"],
                        "type": "output",
                        "subfolder": file.get("subfolder", ""),
                    }
    raise ExecutionError("history contains no SaveVideo MP4")


class ComfyClient:
    def __init__(self):
        self.http = requests.Session()
        self.http.trust_env = False

    def request(self, method, path, **kw):
        kw.setdefault("timeout", (3, 20))
        resp = self.http.request(method, HTTP + path, allow_redirects=False, **kw)
        if 300 <= resp.status_code < 400:
            raise ExecutionError("Unexpected redirect from ComfyUI")
        if resp.status_code == 400:
            raise ValueError("ComfyUI validation: " + resp.text[:420])
        resp.raise_for_status()
        return resp

    def healthy(self, timeout=2):
        try:
            return self.request("GET", "/system_stats", timeout=timeout).ok
        except (requests.RequestException, RuntimeError, ValueError):
            return False

    def wait_ready(self, cancel, timeout=180, check_proc=None):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            check(cancel)
            if check_proc is not None:
                check_proc()
            # Keep the local HTTP probe and backoff shorter than a second so
            # a dead child doesn't spend the startup timeout polling its port.
            ready = self.healthy(timeout=0.35)
            if check_proc is not None:
                check_proc()
            if ready:
                return
            cancel.wait(min(0.25, max(0, until - time.monotonic())))
        check(cancel)
        if check_proc is not None:
            check_proc()
        raise TimeoutError("ComfyUI did not start; inspect /content/comfy.log")

    def upload(self, image, mime):
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime]
        filename = f"hub-{uuid.uuid4().hex}.{ext}"
        result = self.request(
            "POST", "/upload/image", files={"image": (filename, image, mime)}
        ).json()
        return result["name"]

    def interrupt(self, pid):
        with contextlib.suppress(requests.RequestException, ValueError, ExecutionError):
            self.request("POST", "/queue", json={"delete": [pid]}, timeout=3)
        with contextlib.suppress(requests.RequestException, ValueError, ExecutionError):
            self.request("POST", "/interrupt", json={"prompt_id": pid}, timeout=4)

    def execute(self, graph, progress, cancel, timeout=3600):
        client = uuid.uuid4().hex
        sock = None
        pid = None
        try:
            try:
                sock = websocket.create_connection(
                    WS + "?clientId=" + client,
                    timeout=4,
                    http_no_proxy=["127.0.0.1"],
                    enable_multithread=True,
                )
                sock.settimeout(1)
            except (OSError, websocket.WebSocketException):
                sock = None
            check(cancel)
            pid = self.request(
                "POST", "/prompt", json={"prompt": graph, "client_id": client}
            ).json()["prompt_id"]
            start = time.monotonic()
            poll_at = start + 2
            samplers = [
                k
                for k, n in graph.items()
                if n["class_type"]
                in ("KSampler", "KSamplerAdvanced", "SamplerCustomAdvanced")
            ]
            if len(samplers) == 2 and all(
                graph[k]["class_type"] == "KSamplerAdvanced" for k in samplers
            ):
                samplers.sort(
                    key=lambda k: graph[k]["inputs"].get("add_noise") != "enable"
                )
            node = None
            while time.monotonic() - start < timeout:
                check(cancel)
                msg = None
                if sock is not None:
                    try:
                        raw = sock.recv()
                        if isinstance(raw, str) and raw:
                            msg = json.loads(raw)
                        elif not raw:
                            sock.close()
                            sock = None
                    except websocket.WebSocketTimeoutException:
                        pass
                    except (OSError, websocket.WebSocketException):
                        sock.close()
                        sock = None
                else:
                    cancel.wait(0.7)
                if msg and msg.get("data", {}).get("prompt_id") == pid:
                    data = msg["data"]
                    event = msg["type"]
                    if event == "execution_error":
                        raise ExecutionError(
                            str(data.get("exception_message", "execution failed"))[:450]
                        )
                    if event == "execution_interrupted":
                        raise Cancelled()
                    if event == "executing":
                        node = (
                            str(data["node"]) if data.get("node") is not None else None
                        )
                        if node:
                            progress(
                                34,
                                "执行 · " + graph.get(node, {}).get("class_type", node),
                            )
                    if event == "progress":
                        step, total = data["value"], max(data["max"], 1)
                        current = str(data.get("node", node))
                        idx = samplers.index(current) if current in samplers else 0
                        pct = 35 + 54 * (idx + min(1, step / total)) / max(
                            1, len(samplers)
                        )
                        progress(pct, f"采样 {idx + 1} · {step}/{total}")
                    if (
                        event == "execution_success"
                        or event == "executing"
                        and not node
                    ):
                        poll_at = 0
                if time.monotonic() >= poll_at:
                    check(cancel)
                    history = (
                        self.request("GET", "/history/" + pid, timeout=8)
                        .json()
                        .get(pid)
                    )
                    if history:
                        if history.get("status", {}).get("status_str") == "error":
                            raise ExecutionError(
                                "ComfyUI execution failed; check local log"
                            )
                        return output_file(graph, history)
                    poll_at = time.monotonic() + 2
            raise TimeoutError("generation timed out")
        except BaseException:
            if pid:
                self.interrupt(pid)
            raise
        finally:
            if sock is not None:
                sock.close()

    def download(self, file, path, cancel):
        with (
            self.request(
                "GET", "/view", params=file, stream=True, timeout=(5, 60)
            ) as resp,
            Path(path).open("wb") as target,
        ):
            for chunk in resp.iter_content(1 << 20):
                check(cancel)
                if target.tell() + len(chunk) > MAX_VIDEO:
                    raise ValueError("MP4 exceeds 500 MiB")
                target.write(chunk)
            if target.tell() < 16:
                raise ValueError("Empty video")
