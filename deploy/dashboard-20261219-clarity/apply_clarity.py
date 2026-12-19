"""Layer the performance panels onto an existing dashboard image.

The serving dashboard revision was built by layering patches on earlier images,
so its source is not identical to this repository. This adds the hook to the
image's own paper_dashboard.py instead of replacing that file.
"""
from pathlib import Path

path = Path("/app/paper_dashboard.py")
source = path.read_text()
hook = "\n    import dashboard_clarity\n    dashboard_clarity.install(d)\n"
if "dashboard_clarity.install(d)" not in source:
    anchor = 'd.app.add_url_rule("/api/paper-health", "paper_health", paper_health)\n'
    assert source.count(anchor) == 1, "paper_dashboard.py layout differs; review before layering"
    source = source.replace(anchor, anchor + hook)
    compile(source, str(path), "exec")
    path.write_text(source)
