"""Pinned HF files. Sizes in bytes, SHA-256 from Git LFS metadata."""

import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
WEIGHTS = json.loads((ROOT / "weights.json").read_bytes())
INT8 = "qwen3vl_32b_minimax_h3_int8_convrot.safetensors"
FP4 = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"
DISK_RESERVE = 4 << 30


@dataclass(frozen=True)
class Preset:
    vram_gb: int
    ram_gb: int
    recommended: str
    fps: int
    turbo_steps: int


CATALOG = {
    "wan22-14b-t2v": Preset(20, 24, "L4 / A100", 16, 4),
    "wan22-14b-i2v": Preset(20, 24, "L4 / A100", 16, 4),
    "wan22-5b-ti2v": Preset(14, 12, "L4 / A100", 24, 0),
    "minimax-h3-t2v": Preset(20, 48, "L4 high RAM / A100", 24, 8),
    "minimax-h3-i2v": Preset(20, 48, "L4 high RAM / A100", 24, 8),
}


def clip_for(capability, variant=None):
    choice = (variant or os.getenv("MINIMAX_CLIP_VARIANT") or "auto").lower()
    if choice not in ("auto", "int8", "nvfp4"):
        raise ValueError("MINIMAX_CLIP_VARIANT must be auto, int8 or nvfp4")
    return (
        FP4
        if choice == "nvfp4" or choice == "auto" and float(capability) >= 10
        else INT8
    )


def template(preset):
    if preset not in CATALOG:
        raise ValueError("Unknown preset")
    return json.loads((ROOT / "templates" / (preset + ".json")).read_bytes())


def files_for(preset, clip, turbo=True):
    if preset == "custom-comfyui":
        return []
    if clip not in (FP4, INT8):
        raise ValueError("Unknown H3 encoder")
    names = []
    for n in template(preset).values():
        if not turbo and n["class_type"] == "LoraLoaderModelOnly":
            continue
        for value in n["inputs"].values():
            if isinstance(value, str) and value.endswith(".safetensors"):
                name = clip if value == FP4 else value
                if name not in WEIGHTS:
                    raise ValueError("Missing LFS metadata: " + name)
                names.append(name)
    return list(dict.fromkeys(names))


def destination(root, name):
    return Path(root) / WEIGHTS[name]["path"].split("/")[-2] / name


def url(name):
    f = WEIGHTS[name]
    return f"https://huggingface.co/{f['repo']}/resolve/{f['revision']}/{f['path']}"


class Cancelled(Exception):
    pass


def check(cancel):
    if cancel.is_set():
        raise Cancelled()


def transfer(name, part, cancel):
    token = os.getenv("HF_TOKEN", "").strip()
    if token and (not token.isascii() or not token.isprintable() or " " in token):
        raise ValueError("Invalid HF_TOKEN format")
    auth = "Bearer " + token if token else ""
    if shutil.which("aria2c"):
        cmd = [
            "aria2c",
            "-x16",
            "-s16",
            "-c",
            "--file-allocation=none",
            "--auto-file-renaming=false",
            "--allow-overwrite=true",
            "--max-tries=4",
            "--retry-wait=4",
            "--timeout=45",
            "--console-log-level=warn",
            "--summary-interval=0",
            "--input-file=-",
            "-d",
            str(part.parent),
        ]
        # In input-file mode, out and header are per-URI options. Neither the
        # header nor the URL belongs on the process command line.
        entry = f"{url(name)}\n  out={part.name}\n"
        if auth:
            entry += f"  header=Authorization: {auth}\n"
        env = os.environ.copy()
        for key in (
            "HF_TOKEN",
            "WORKER_TOKEN",
            "WORKER_AUTH_TOKEN",
            "CLIENT_API_TOKEN",
        ):
            env.pop(key, None)
        with subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ) as proc:
            with proc.stdin:
                proc.stdin.write(entry.encode("utf-8"))
            while proc.poll() is None:
                if cancel.wait(0.5):
                    proc.terminate()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise Cancelled()
            if proc.returncode:
                raise OSError(f"aria2c exit {proc.returncode}: {name}")
        return
    offset = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    if auth:
        headers["Authorization"] = auth
    try:
        with requests.get(
            url(name), headers=headers, timeout=(10, 60), stream=True
        ) as resp:
            resp.raise_for_status()
            with part.open("ab" if resp.status_code == 206 else "wb") as out:
                for chunk in resp.iter_content(2 << 20):
                    check(cancel)
                    out.write(chunk)
    except requests.RequestException as exc:
        # Request exceptions may contain a signed redirect URL or header value.
        status = getattr(exc.response, "status_code", None)
        raise OSError(
            f"HF download failed ({status or type(exc).__name__}): {name}"
        ) from None


class ModelStore:
    def __init__(self, root, clip):
        self.root = Path(root)
        self.clip = clip
        self.verified = set()

    def installed(self):
        return [
            key
            for key in CATALOG
            if all(
                (p := destination(self.root, n)).is_file()
                and p.stat().st_size == WEIGHTS[n]["size"]
                for n in files_for(key, self.clip)
            )
        ]

    def ensure(self, key, turbo, cancel, progress):
        # Colab is Linux. flock is released even when the runtime kills us.
        import fcntl

        names = files_for(key, self.clip, turbo)
        if not names:  # Custom graphs manage their own weights.
            return
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".hub.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.5)
                    check(cancel)
            check(cancel)
            self._make_room(names, cancel, progress)
            for i, name in enumerate(names):
                check(cancel)
                progress(3 + 25 * i / len(names), f"权重 {i + 1}/{len(names)} · {name}")
                self._ensure(name, cancel)

    def _make_room(self, names, cancel, progress):
        """Plan the whole task while holding .hub.lock, including resumable files."""
        protected = set()
        needed = DISK_RESERVE
        for name in names:
            dst = destination(self.root, name)
            part = dst.with_suffix(".part")
            protected.update(
                (dst, part, Path(str(part) + ".aria2"), Path(str(dst) + ".aria2"))
            )
            size = WEIGHTS[name]["size"]
            if dst.is_file() and dst.stat().st_size == size:
                continue
            partial = 0
            if part.is_file():
                stat = part.stat()
                partial = stat.st_size
                # Parallel range downloads can leave holes in a full-length file.
                if hasattr(stat, "st_blocks"):
                    partial = min(partial, stat.st_blocks * 512)
            needed += max(0, size - partial)

        free = shutil.disk_usage(self.root).free
        if free >= needed:
            return
        candidates = []
        for path in self.root.rglob("*"):
            if path in protected or path.is_symlink() or not path.is_file():
                continue
            if path.suffix not in (
                ".safetensors",
                ".part",
                ".aria2",
            ) and not path.suffix.startswith(".corrupt-"):
                continue
            if path.suffix == ".aria2" and path.with_suffix("").is_file():
                # Always remove a partial download and its resume map together.
                continue
            candidates.append((path.stat().st_mtime_ns, path))
        for _, path in sorted(candidates):
            check(cancel)
            try:
                path.unlink()
            except OSError:
                continue
            if path.suffix == ".safetensors":
                self._forget(path.name)
            if path.suffix in (".part", ".safetensors"):
                Path(str(path) + ".aria2").unlink(missing_ok=True)
            progress(2, f"清理本地模型缓存 · {path.name}")
            free = shutil.disk_usage(self.root).free
            if free >= needed:
                return
        raise OSError(
            f"Colab disk space too low: need {needed} bytes including 4 GiB reserve, have {free}"
        )

    def _forget(self, name):
        self.verified = {entry for entry in self.verified if entry[0] != name}

    def _mark_used(self, dst, size):
        # mtime is the persisted LRU key even on noatime mounts. Refresh the
        # verification entry together with it so cache hits need no rehash.
        os.utime(dst, None)
        self._forget(dst.name)
        self.verified.add((dst.name, dst.stat().st_mtime_ns, size))

    def _ensure(self, name, cancel):
        dst = destination(self.root, name)
        dst.parent.mkdir(exist_ok=True)
        part = dst.with_suffix(".part")
        control = Path(str(part) + ".aria2")
        meta = WEIGHTS[name]
        size = meta["size"]
        if (
            dst.exists()
            and (name, dst.stat().st_mtime_ns, size) in self.verified
            and dst.stat().st_size == size
        ):
            self._mark_used(dst, size)
            return
        if not dst.exists():
            partial = part.stat().st_size if part.exists() else 0
            if partial != size or control.exists():
                transfer(name, part, cancel)
        candidate = dst if dst.exists() else part
        digest = hashlib.sha256()
        with candidate.open("rb") as f:
            while chunk := f.read(8 << 20):
                check(cancel)
                digest.update(chunk)
        if candidate.stat().st_size != size or digest.hexdigest() != meta["sha256"]:
            if candidate == part:
                part.unlink(missing_ok=True)
                control.unlink(missing_ok=True)
            else:
                dst.rename(dst.with_suffix(".corrupt-" + str(time.time_ns())))
                self._forget(name)
            raise OSError("LFS size or SHA-256 mismatch: " + name)
        if candidate == part:
            os.replace(part, dst)
        self._mark_used(dst, size)
