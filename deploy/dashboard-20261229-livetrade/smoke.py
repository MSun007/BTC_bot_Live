"""Build-time check: the patched image must serve the cockpit and the old page.

Uses a made-up snapshot. It needs no credentials and touches no real data.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

os.environ["DASHBOARD_SESSION_SECRET"] = "build-check-only"
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "/app")
import perp_dashboard_app as d  # noqa: E402

now = time.time()
stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
d.paper_snapshot = lambda: {"mode": "PAPER", "published_at": stamp, "pending_notifications": 0, "objects": {
    "paper_account.json": json.dumps({"started_at": stamp, "starting_equity": 10000, "fills": [], "funding_events": {},
                                      "signed": 0, "average": 0, "mark": 1, "gross": 0, "fees": 0, "funding": 0}),
    "coinbase_unified_heartbeat.json": json.dumps({"ts": stamp, "state": "RUNNING"}),
    "perp_engine_state.json": "{}", "strategy_config.json": "{}"}}
d.candles_df = lambda *args, **kwargs: None

client = d.app.test_client()
assert client.get("/api/cockpit").status_code == 401, "cockpit data must require login"
with client.session_transaction() as session:
    session["authenticated"] = True
home, classic, data = client.get("/"), client.get("/classic"), client.get("/api/cockpit")
assert home.status_code == 200 and b"Hold to close everything" in home.data, "cockpit page missing"
assert classic.status_code == 200 and b"emergencyFlatten" in classic.data and b"clEquity" in classic.data, "old page missing"
assert data.status_code == 200 and data.get_json()["account"]["equity"] == 10000, data.data
print("cockpit image check passed")
