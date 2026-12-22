"""Test routing as a pure text transformation. Never calls nginx or systemctl."""

import unittest

from deploy.sni import render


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
