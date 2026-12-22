"""Browser regressions against a disposable Hub. Requires Playwright, Chrome, Bash, curl and jq."""

import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
VIDEO = b"\x00\x00\x00\x18ftypisom0000isommp42"


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


class StudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.binary = os.getenv("TEST_HUB_BINARY")
        if not cls.binary:
            cls.binary = cls.work / ("hub.exe" if os.name == "nt" else "hub")
            subprocess.run(
                ["go", "build", "-o", str(cls.binary), "./cmd/video-hub"],
                cwd=ROOT / "hub",
                check=True,
            )
        pw = cls.enterClassContext(sync_playwright())
        browser = pw.chromium.launch(
            executable_path=os.getenv("TEST_CHROME") or shutil.which("google-chrome")
        )
        cls.browser = browser
        cls.addClassCleanup(browser.close)

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=self.work))
        self.folder = Path(folder)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = "127.0.0.1:" + str(sock.getsockname()[1])
        self.url = "http://" + addr
        client, self.worker = secrets.token_hex(20), secrets.token_hex(20)
        self.env = dict(
            os.environ,
            LISTEN_ADDR=addr,
            DATA_DIR=folder,
            CLIENT_API_TOKEN=client,
            PUBLIC_BASE_URL=self.url,
            WORKER_AUTH_TOKEN=self.worker,
            NO_PROXY="127.0.0.1",
        )
        hub = subprocess.Popen([self.binary], env=self.env)
        self.addCleanup(stop, hub)
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(10000)
        for _ in range(100):
            try:
                if requests.get(self.url + "/healthz", timeout=1).ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(0.05)
        else:
            self.fail("Hub did not start")
        self.gets = []
        self.page.on(
            "request", lambda r: self.gets.append(r.url) if r.method == "GET" else None
        )
        self.page.goto(self.url)
        self.page.fill("#token", client)
        self.page.click("#sign button")
        self.page.wait_for_selector("#live.online")

    def test_idle_sse_and_state_change(self):
        p = self.page
        p.wait_for_timeout(1400)
        self.gets.clear()
        p.wait_for_timeout(15500)
        self.assertEqual(
            self.gets, [], "unchanged heartbeats must not reconnect or fetch the lists"
        )
        response = p.request.post(
            self.url + "/api/v1/jobs", data={"model": "wan22-5b-ti2v", "prompt": "lake"}
        )
        self.assertEqual(response.status, 201)
        p.wait_for_selector("article")
        self.assertEqual(len(self.gets), 3)
        self.assertEqual(
            {s.split("?")[0].split("/")[-1] for s in self.gets},
            {"jobs", "workers", "summary"},
        )

    def test_image_delete_resubmit_and_history(self):
        p = self.page
        p.on("dialog", lambda dialog: dialog.accept())
        p.select_option("#model", "wan22-14b-i2v")
        p.fill("#prompt", "quiet bay")
        p.set_input_files("#file", ROOT / "docs/studio.png")
        ids = []
        for _ in range(2):
            with p.expect_response(self.url + "/api/v1/uploads") as upload:
                p.click("#submit")
            self.assertEqual(upload.value.status, 201)
            p.wait_for_selector("article")
            saved = p.request.get(self.url + "/api/v1/jobs").json()["items"]
            self.assertEqual(len(saved), 1)
            ids.append(saved[0]["upload_id"])
            self.assertTrue(p.is_visible("#preview"))
            if len(ids) == 2:
                p.click("[data-op=reuse]")
                self.assertIn("服务器首帧", p.inner_text("#fileName"))
            p.click("[data-op=delete]")
            p.wait_for_selector("article", state="detached")
            removed = requests.get(
                self.url + "/worker/v1/uploads/" + ids[-1],
                headers={"Authorization": "Bearer " + self.worker},
                timeout=5,
            )
            self.assertEqual(removed.status_code, 404)
        self.assertNotEqual(ids[0], ids[1])
        p.click("#submit")
        p.wait_for_selector("#error:not(:empty)")
        self.assertIn("已失效", p.inner_text("#error"))
        p.set_input_files("#file", ROOT / "docs/studio.png")
        p.click("#submit")
        p.wait_for_selector("article")

    def worker_post(self, path, **body):
        r = requests.post(
            self.url + "/worker/v1/" + path,
            json=body,
            headers={"Authorization": "Bearer " + self.worker},
            timeout=5,
        )
        r.raise_for_status()
        return r.json() if r.status_code != 204 else None

    def test_copyable_scripts(self):
        self.page.click("#api")
        scripts = self.page.locator("#snippets pre").all_text_contents()
        self.assertEqual(len(scripts), 2)
        wid = self.worker_post(
            "register",
            account_label="acc1",
            gpu_name="L4",
            gpu_tier="l4",
            vram_gb=22,
            ram_gb=51,
            estimated_cu_per_hour=2.2,
        )["worker_id"]
        shutil.copyfile(ROOT / "docs/studio.png", self.folder / "frame.png")
        for cmd, script in zip(
            ([os.getenv("TEST_BASH", "bash"), "-c"], [sys.executable, "-c"]), scripts
        ):
            for frame in ("", "frame.png"):
                with self.subTest(runtime=cmd[0], image=bool(frame)):
                    self.worker_post("heartbeat", worker_id=wid)
                    proc = subprocess.Popen(
                        [*cmd, script],
                        cwd=self.folder,
                        env=dict(self.env, FRAME=frame),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        job = None
                        for _ in range(100):
                            if proc.poll() is not None:
                                break
                            job = self.worker_post("claim", worker_id=wid)
                            if job:
                                break
                            time.sleep(0.1)
                        if not job:
                            stop(proc)
                            self.fail(proc.communicate()[1].decode(errors="replace"))
                        self.assertEqual(
                            job["model"], "wan22-14b-i2v" if frame else "wan22-14b-t2v"
                        )
                        self.assertEqual(bool(job.get("upload_id")), bool(frame))
                        jid = job["job_id"]
                        r = requests.post(
                            self.url + "/worker/v1/jobs/" + jid + "/complete",
                            data=VIDEO,
                            timeout=5,
                            headers={
                                "Authorization": "Bearer " + self.worker,
                                "X-Worker-ID": wid,
                                "X-Lease-ID": job["lease_id"],
                            },
                        )
                        r.raise_for_status()
                        _, err = proc.communicate(timeout=18)
                        self.assertEqual(
                            proc.returncode, 0, err.decode(errors="replace")
                        )
                        self.assertEqual(
                            (self.folder / (jid + ".mp4")).read_bytes(), VIDEO
                        )
                    finally:
                        stop(proc)
                        proc.stdout.close()
                        proc.stderr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
