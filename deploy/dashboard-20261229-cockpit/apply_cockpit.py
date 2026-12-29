"""Hook the cockpit into an existing dashboard image.

The serving image was built in layers and is not identical to this repository,
so this edits the image's own paper_dashboard.py instead of replacing it.
"""
import sys
from pathlib import Path

SNAPSHOT = "    d.read_json = read_json\n"
CLARITY = "    dashboard_clarity.install(d)\n"


def apply(source: str) -> str:
    if "dashboard_cockpit.install(d)" in source:
        return source
    for anchor in (SNAPSHOT, CLARITY):
        assert source.count(anchor) == 1, "paper_dashboard.py layout differs; review before layering"
    source = source.replace(SNAPSHOT, "    d.paper_snapshot = snapshot\n" + SNAPSHOT)
    return source.replace(CLARITY, CLARITY + "\n    import dashboard_cockpit\n    dashboard_cockpit.install(d)\n")


if __name__ == "__main__":
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "/app/paper_dashboard.py")
    patched = apply(path.read_text())
    compile(patched, str(path), "exec")
    path.write_text(patched)
