"""Offline deployment checks. Never run the installer or contact the server."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path

from deploy.sni import render


class ReloadTests(unittest.TestCase):
    def probe(self, outcomes):
        bash = os.getenv("TEST_BASH", "bash")
        if os.name == "nt" and "TEST_BASH" not in os.environ:
            git = shutil.which("git")
            if not git or not (path := Path(git).parents[1] / "bin/bash.exe").is_file():
                self.skipTest("Set TEST_BASH to the Git Bash executable")
            bash = str(path)
        script = Path(__file__).resolve().parents[2] / "deploy/deploy-tokyo.sh"
        source = script.read_text(encoding="utf-8")
        start = source.index("wait_for_sni() {")
        # Isolate just the probe. Each fake sleep advances the next probe.
        probe = source[start : source.index("\n}", start) + 2]
        harness = r"""
set -Eeuo pipefail
domain=video.cplearn.me
round=0
sequence=$1
ss() {
    echo 'LISTEN 0 511 127.0.0.1:104500 0.0.0.0:*'
    if [[ ${sequence:round:1} != W ]]; then
        echo 'LISTEN 0 511 127.0.0.1:10450 0.0.0.0:*'
    fi
}
curl() {
    echo "curl $round" >&2
    if [[ ${sequence:round:1} != S ]]; then return 35; fi
    echo healthy
}
sleep() { [[ $1 == 1 ]]; round=$((round+1)); }
trap 'echo "rollback $round"; exit 77' ERR
"""
        command = harness + probe + '\nwait_for_sni\necho "ready $round"'
        return subprocess.run(
            [bash, "--noprofile", "--norc", "-c", command, "probe", outcomes],
            capture_output=True, text=True, timeout=10,
        )

    def test_delayed_listener_and_intermittent_tls_failure(self):
        result = self.probe("WFSFSS")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("curl 0", result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["healthy", "ready 5"])

    def test_tls_failure_rolls_back_only_after_last_attempt(self):
        result = self.probe("F" * 15)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertEqual(result.stderr.count("curl "), 15)
        self.assertEqual(result.stdout.splitlines(), ["rollback 14"])


class SniTests(unittest.TestCase):
    def test_map_preserved(self):
        source = """map $ssl_preread_server_name $target {
    default 127.0.0.1:10443;
    ds.cplearn.me existing_ds;
}
server {
    proxy_protocol on;
    proxy_pass $target;
}
"""
        result = render(source)
        self.assertEqual(result, render(result))
        line = "    video.cplearn.me 127.0.0.1:10450;\n"
        self.assertIn(line, result)
        self.assertEqual(result.replace(line, ""), source)

    def test_reject_ambiguous_or_unsafe_map(self):
        for source in (
            "ds.cplearn.me old;\n# proxy_protocol on;",
            "proxy_protocol on;\nunknown old;",
            "proxy_protocol on;\nds.cplearn.me old;\nother 127.0.0.1:10450;",
            "proxy_protocol on;\nvideo.cplearn.me 127.0.0.1:10443;",
        ):
            with self.assertRaises(ValueError):
                render(source)
