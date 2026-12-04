"""Writes the widget as files an app can ship with (``widget_ui.export_bundle``):

    python -m bridge.widget_export <empty folder>

See README.txt in the folder it writes for how an app uses them.
"""

from __future__ import annotations

import sys
from pathlib import Path

from bridge.widget import _HLS_FILE, _PAGE
from bridge.widget_ui import export_bundle


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    files = {"hls.js": _HLS_FILE.read_bytes(), "hls-LICENSE": (_HLS_FILE.parent / "hls-LICENSE").read_bytes()}
    for path in export_bundle(_PAGE, Path(argv[0]), name="Bluesky", files=files):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
