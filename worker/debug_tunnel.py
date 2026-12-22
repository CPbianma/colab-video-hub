"""Optional Quick Tunnel with a loopback-only authenticated Caddy proxy."""

import re
import secrets
import subprocess
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path


def start():
    with ExitStack() as resources:
        root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        caddy = root / "caddy"
        cloud = root / "cloudflared"
        for path, url in [
            (caddy, "https://caddyserver.com/api/download?os=linux&arch=amd64"),
            (
                cloud,
                "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
            ),
        ]:
            subprocess.run(["curl", "-fsSL", url, "-o", str(path)], check=True)
            path.chmod(0o700)
        password = secrets.token_urlsafe(24)
        hashed = subprocess.check_output(
            [caddy, "hash-password"], input=password, text=True
        ).strip()
        conf = root / "Caddyfile"
        conf.write_text(
            """{
    admin off
}
http://:18188 {
    bind 127.0.0.1
    basic_auth {
        debug %s
    }
    reverse_proxy 127.0.0.1:8188 {
        header_up -Authorization
        header_up Host 127.0.0.1:8188
        header_up -Origin
    }
}
"""
            % hashed
        )
        proxy = subprocess.Popen([caddy, "run", "--config", conf], cwd=root)
        resources.callback(proxy.terminate)
        proc = subprocess.Popen(
            [cloud, "tunnel", "--protocol", "http2", "--url", "http://127.0.0.1:18188"],
            stderr=subprocess.PIPE,
            text=True,
        )
        resources.callback(proc.terminate)

        def display():
            for line in proc.stderr:
                m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if m and proxy.poll() is None:
                    print(
                        "ComfyUI debug ·", m.group(), "· debug /", password, flush=True
                    )

        threading.Thread(target=display, daemon=True).start()
        stack = resources.pop_all()
        expiry = threading.Timer(1800, stack.close)
        expiry.daemon = True
        expiry.start()
        return stack
