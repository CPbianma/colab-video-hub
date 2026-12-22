"""Run via python -m worker.worker_agent or import main in a Colab cell."""

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .comfy_client import ComfyClient
from .models_catalog import CATALOG, Cancelled, ModelStore, check, clip_for
from .workflow_builder import build_workflow

COMFY = Path(os.getenv("COMFY_DIR", "/content/ComfyUI"))
RATES = {"t4": 1.8, "l4": 2.2, "a100": 7.5, "h100": 18.5, "other": 0}


def _redact(text):
    text = re.sub(r"https?://\S+", "[URL]", text, flags=re.IGNORECASE)
    for key in ("HF_TOKEN", "WORKER_TOKEN", "CLIENT_API_TOKEN", "WORKER_AUTH_TOKEN"):
        if token := os.getenv(key, "").strip():
            text = text.replace(token, "[REDACTED]")
    return text


def _log_tail():
    # Read a bounded suffix even if ComfyUI has been running for hours.
    try:
        with (COMFY.parent / "comfy.log").open("rb") as log:
            start = max(0, log.seek(0, os.SEEK_END) - (64 << 10))
            log.seek(start)
            data = log.read()
    except OSError:
        return "(comfy.log unavailable)"
    if start:
        # Avoid returning the suffix of a URL split by the read boundary.
        data = data.partition(b"\n")[2]
    lines = [
        line.strip()
        for line in data.decode("utf-8", "replace").splitlines()
        if line.strip()
    ]
    return _redact("\n".join(lines[-30:]))[-1500:] or "(no output in comfy.log)"


def _preload_progress(_, stage):
    print(f"[preload] {time.strftime('%H:%M:%S')} · {stage}", flush=True)


def hardware():
    line = subprocess.check_output(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total,compute_cap",
            "--format=csv,noheader,nounits",
        ],
        text=True,
    ).splitlines()[0]
    gpu, mem, cc = map(str.strip, line.split(","))
    tier = next(
        (k for k in RATES if re.search(r"\b" + k + r"\b", gpu.lower())), "other"
    )
    ram = (
        int(Path("/proc/meminfo").read_text().split("MemTotal:")[1].split()[0])
        / 1024**2
    )
    return dict(
        gpu_name=gpu,
        gpu_tier=tier,
        vram_gb=round(float(mem) / 1024, 2),
        ram_gb=round(ram, 2),
        estimated_cu_per_hour=float(os.getenv("CU_PER_HOUR", RATES[tier])),
    ), float(cc)


class Hub:
    def __init__(self, url, token):
        origin = urlsplit(url)
        if (
            not origin.hostname
            or origin.username
            or origin.query
            or origin.fragment
            or origin.path not in ("", "/")
            or (
                origin.scheme != "https"
                and not (
                    origin.scheme == "http"
                    and origin.hostname in ("127.0.0.1", "localhost")
                )
            )
        ):
            raise ValueError("HUB_URL must be an HTTPS origin")
        if not token:
            raise ValueError("missing WORKER_TOKEN")
        self.base = url.rstrip("/") + "/worker/v1/"
        self.headers = {"Authorization": "Bearer " + token}

    def request(self, method, path, **kw):
        headers = {**self.headers, **kw.pop("headers", {})}
        kw.setdefault("timeout", (5, 12))
        r = requests.request(
            method, self.base + path, headers=headers, allow_redirects=False, **kw
        )
        if 300 <= r.status_code < 400:
            raise ValueError("Unexpected Hub redirect")
        r.raise_for_status()
        return r

    def post(self, path, **data):
        r = self.request("POST", path, json=data)
        return None if r.status_code == 204 else r.json()

    def complete(self, job, path):
        headers = {
            "Content-Type": "video/mp4",
            "X-Worker-ID": job["worker_id"],
            "X-Lease-ID": job["lease_id"],
        }
        with open(path, "rb") as f:
            return self.request(
                "POST",
                f"jobs/{job['job_id']}/complete",
                headers=headers,
                data=f,
                timeout=(10, 600),
            ).json()


class Supervisor:
    def __init__(self, client, mem):
        self.client = client
        self.proc = None
        self.mem = mem
        self.lock = threading.Lock()
        self.generation = 0

    def maintain(self):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            if self.client.healthy():
                self.proc = None  # A separately managed server is already up.
                return
            env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in (
                    "WORKER_TOKEN",
                    "CLIENT_API_TOKEN",
                    "WORKER_AUTH_TOKEN",
                    "HF_TOKEN",
                )
            }
            cmd = [
                sys.executable,
                "main.py",
                "--listen",
                "127.0.0.1",
                "--port",
                "8188",
                "--preview-method",
                "none",
            ]
            if self.mem < 20:
                cmd.append("--lowvram")
            with (COMFY.parent / "comfy.log").open("ab") as log:
                self.proc = subprocess.Popen(
                    cmd,
                    cwd=COMFY,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            self.generation += 1

    def check_alive(self):
        proc = self.proc
        if proc is not None and (rc := proc.poll()) is not None:
            raise RuntimeError(f"ComfyUI exited early (code {rc}):\n{_log_tail()}")

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def release_gpu():
    try:
        from google.colab import runtime
    except ImportError:
        print("Outside Colab, worker stopped.")
        return
    runtime.unassign()


def cleanup(file, image):
    # Only remove worker-created files under the dedicated ComfyUI folders.
    if image and re.fullmatch(r"hub-[0-9a-f]{32}\.(png|jpg|webp)", image):
        (COMFY / "input" / image).unlink(missing_ok=True)
    if (
        file
        and file["subfolder"] == "video"
        and re.fullmatch(r"hub_[0-9]+_?\.mp4", file["filename"])
    ):
        (COMFY / "output" / "video" / file["filename"]).unlink(missing_ok=True)


class Agent:
    def __init__(self, hub, label, machine, models, comfy, supervisor, idle_timeout):
        if not label or idle_timeout < 0:
            raise ValueError("invalid label or idle timeout")
        self.hub, self.label, self.machine = hub, label, machine
        self.models, self.comfy, self.supervisor = models, comfy, supervisor
        self.timeout = idle_timeout
        self.active = ""
        self.worker_id = ""
        self.stop = threading.Event()
        self.current = None  # immutable tuple of job and its own cancel event
        self.idle_start = None

    def info(self):
        # The claim loop can reset this between heartbeat reads.
        idle_start = self.idle_start
        idle = 0 if idle_start is None else int(time.monotonic() - idle_start)
        return dict(
            self.machine,
            account_label=self.label,
            installed_models=self.models.installed(),
            disk_free_gb=round(shutil.disk_usage(self.models.root).free / 1024**3, 2),
            active_model=self.active,
            idle_seconds=idle,
            idle_timeout_sec=self.timeout,
        )

    def heartbeat(self):
        pair = self.current
        job = pair[0] if pair else {}
        reply = self.hub.post(
            "heartbeat",
            worker_id=self.worker_id,
            current_job_id=job.get("job_id", ""),
            lease_id=job.get("lease_id", ""),
            **self.info(),
        )
        if pair and job["job_id"] in reply["cancel_job_ids"]:
            pair[1].set()

    def monitor(self):
        last = time.monotonic()
        deadline = last + 10
        while not self.stop.wait(max(0, deadline - time.monotonic())):
            deadline = time.monotonic() + 10
            try:
                self.heartbeat()
                last = time.monotonic()
            except (OSError, requests.RequestException, ValueError, KeyError) as exc:
                print("Heartbeat:", type(exc).__name__, flush=True)
                if (
                    getattr(getattr(exc, "response", None), "status_code", 0)
                    in (401, 409)
                    or time.monotonic() - last > 45
                ):
                    self.stop.set()
                    pair = self.current
                    if pair:
                        pair[1].set()
                    return
            if self.stop.is_set():
                return
            try:
                old = self.supervisor.generation
                self.supervisor.maintain()
                if self.supervisor.generation != old:
                    self.active = ""
            except OSError as exc:
                print("Restart:", exc, flush=True)

    def run_job(self, job):
        cancel = threading.Event()
        self.current = (job, cancel)
        if self.stop.is_set():
            cancel.set()
        prefix = "jobs/" + job["job_id"] + "/"
        auth = dict(worker_id=self.worker_id, lease_id=job["lease_id"])
        last = 0
        image = file = None

        def progress(percent, stage):
            nonlocal last
            check(cancel)
            if time.monotonic() - last < 0.6 and percent < 90:
                return
            last = time.monotonic()
            try:
                self.hub.post(
                    prefix + "progress",
                    progress=round(percent, 2),
                    stage=stage[:120],
                    **auth,
                )
            except requests.HTTPError as exc:
                if exc.response.status_code == 409:
                    raise Cancelled() from exc
                raise
            except (requests.Timeout, requests.ConnectionError):
                pass

        try:
            key = job["model"]
            self.models.ensure(key, job["turbo"], cancel, progress)
            self.supervisor.maintain()
            self.comfy.wait_ready(cancel, check_proc=self.supervisor.check_alive)
            if job.get("upload_id"):
                progress(30, "传送首帧")
                with self.hub.request(
                    "GET", "uploads/" + job["upload_id"], timeout=(10, 60)
                ) as r:
                    image = self.comfy.upload(r.content, r.headers["Content-Type"])
            graph = build_workflow(job, image, self.models.clip)
            progress(32, "提交 ComfyUI")
            self.active = ""
            file = self.comfy.execute(graph, progress, cancel)
            self.active = key
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "result.mp4"
                progress(92, "读取 MP4")
                self.comfy.download(file, path, cancel)
                progress(97, "回传成片")
                self.hub.complete(job, path)
        except Exception as exc:  # noqa: BLE001 - isolate model/plugin errors per job
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            retryable = not isinstance(exc, (ValueError, Cancelled)) and status not in (
                400,
                401,
                403,
                413,
                415,
                507,
            )
            # Never forward a signed CDN URL or credentials in an exception.
            reason = _redact(f"{type(exc).__name__}: {exc}")
            if reason.startswith("RuntimeError: ComfyUI exited early"):
                print(reason, flush=True)
            # Keep the exception type and the last line of a traceback in the Hub.
            if len(reason) > 480:
                reason = reason[:80] + "\n…\n" + reason[-397:]
            try:
                self.hub.post(
                    prefix + "fail", error=reason, retryable=retryable, **auth
                )
            except requests.HTTPError as error:
                if error.response.status_code != 409:
                    raise
        finally:
            self.current = None
            with contextlib.suppress(OSError):
                cleanup(file, image)

    def run(self, preload=""):
        self.supervisor.maintain()
        self.comfy.wait_ready(self.stop, check_proc=self.supervisor.check_alive)
        self.worker_id = self.hub.post("register", **self.info())["worker_id"]
        print(f"{self.label} online · {self.machine['gpu_name']}", flush=True)
        monitor = threading.Thread(target=self.monitor, daemon=True)
        monitor.start()
        try:
            if preload:
                if preload not in CATALOG:
                    raise ValueError("Invalid PRELOAD_PRESET")
                self.models.ensure(preload, True, self.stop, _preload_progress)
                self.heartbeat()
                _preload_progress(28, f"{preload} 权重已就绪")
            while not self.stop.is_set():
                try:
                    job = self.hub.post("claim", worker_id=self.worker_id)
                except requests.HTTPError as exc:
                    if exc.response.status_code in (401, 409):
                        # The server may have retired this worker, or accepted
                        # a previous claim whose response was lost. Deregister
                        # before releasing so a stranded lease is retried.
                        print("Claim rejected. Stopping this runtime.", flush=True)
                        return True
                    if exc.response.status_code < 500:
                        raise
                    self.stop.wait(4)
                    continue
                except (requests.ConnectionError, requests.Timeout):
                    self.stop.wait(4)
                    continue
                if job:
                    self.idle_start = None
                    self.run_job(job)
                    continue
                if self.idle_start is None:
                    self.idle_start = time.monotonic()
                if self.timeout and time.monotonic() - self.idle_start >= self.timeout:
                    print("Idle timeout, returning GPU.", flush=True)
                    return True
                self.stop.wait(3)
            return True
        finally:
            self.stop.set()
            monitor.join(2)
            with contextlib.suppress(requests.RequestException, ValueError):
                self.hub.post("deregister", worker_id=self.worker_id)


def main(url=None, token=None, label=None):
    hub = Hub(url or os.environ["HUB_URL"], token or os.environ["WORKER_TOKEN"])
    machine, cc = hardware()
    models = ModelStore(COMFY / "models", clip_for(cc))
    models.root.mkdir(parents=True, exist_ok=True)
    comfy = ComfyClient()
    supervisor = Supervisor(comfy, machine["vram_gb"])
    agent = Agent(
        hub,
        label or os.environ["ACCOUNT_LABEL"],
        machine,
        models,
        comfy,
        supervisor,
        int(float(os.getenv("IDLE_TIMEOUT_MIN", "15")) * 60),
    )
    try:
        release = agent.run(os.getenv("PRELOAD_PRESET", ""))
    finally:
        supervisor.close()
    if release:
        release_gpu()


if __name__ == "__main__":
    main()
