"""Render an existing Tokyo SNI map with one new loopback target."""

import re
import sys
from pathlib import Path


def render(source):
    active = re.sub(r"(?m)#.*$", "", source)
    if not re.search(r"\bproxy_protocol\s+on\s*;", active):
        raise ValueError("expected stream proxy_protocol on")
    route = re.compile(r'(?m)^([ \t]*)"?video\.cplearn\.me"?\s+([^;\n]+);')
    existing = route.findall(active)
    if existing:
        if len(existing) != 1 or existing[0][1].strip() != "127.0.0.1:10450":
            raise ValueError("conflicting video.cplearn.me route")
        return source
    if re.search(r":10450\b", active):
        raise ValueError("10450 already in use")
    anchor = re.compile(r'(?m)^([ \t]*)"?ds\.cplearn\.me"?[ \t]+[^;\n]+;')
    matches = list(anchor.finditer(source))
    if len(matches) != 1:
        raise ValueError("expected one ds.cplearn.me map entry; inspect sni-mux.conf")
    pos = matches[0].start()
    return (
        source[:pos]
        + matches[0][1]
        + "video.cplearn.me 127.0.0.1:10450;\n"
        + source[pos:]
    )


if __name__ == "__main__":
    sys.stdout.write(render(Path(sys.argv[1]).read_text(encoding="utf-8")))
