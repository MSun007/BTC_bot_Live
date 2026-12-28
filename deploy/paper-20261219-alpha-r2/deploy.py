"""Swap the paper engine to paper-20261219-alpha-r2, keeping the Dec 19 $10,000 account.

Run as root on larry-paper with the paper venv:
  sudo /opt/larry-paper/venv/bin/python deploy.py --package /tmp/paper-20261219-alpha-r2.tar.gz --sha256 <digest>

Code-only update: no account reset, no bucket archive. In order (a failure
before cutover changes nothing; a failure after cutover goes back to
paper-20261219-alpha on the same database):
 1. Verify the package digest, every manifest entry and the 156-test suite.
 2. Confirm the service runs paper-20261219-alpha on the Dec 19 database and
    its snapshot is healthy. Record the account (start time, fills, position).
 3. Stop the service and back up the database with the SQLite backup API.
 4. Install the release, add a systemd drop-in that points the service at it
    (same database), start, and wait for a healthy snapshot from the new
    release with the same account (same start time, no fills lost) and a
    valid market plan.
 5. Append the release to deployment_history.json so the dashboard marks it.
"""
import argparse, hashlib, json, re, shutil, sqlite3, subprocess, tarfile, tempfile, time, sys
from datetime import datetime, timezone
from pathlib import Path

from google.api_core.exceptions import GoogleAPIError, NotFound
from google.cloud import storage

RELEASES = Path("/opt/larry-paper/releases")
PRIOR = RELEASES / "paper-20261219-alpha"
TARGET = RELEASES / "paper-20261219-alpha-r2"
DROPIN = Path("/etc/systemd/system/larry-paper.service.d/82-paper-20261219-alpha-r2.conf")
DB = Path("/var/lib/larry-paper/paper-10k-20261219.sqlite3")
BUCKET = "larry-paper-10k-20260926-btc-bot-v1-live"
EXPECTED_TESTS = 156
PYTHON = "/opt/larry-paper/venv/bin/python"


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def now():
    return datetime.now(timezone.utc)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True, type=Path)
    ap.add_argument("--sha256", required=True)
    args = ap.parse_args()

    # 1. Package, manifest and tests.
    assert hashlib.sha256(args.package.read_bytes()).hexdigest() == args.sha256, "package digest mismatch"
    assert not TARGET.exists() and not DROPIN.exists(), "target already present"
    stage = Path(tempfile.mkdtemp(prefix="larry-alpha-r2-"))
    with tarfile.open(args.package, "r:gz") as tar:
        for member in tar:
            path = Path(member.name)
            assert member.isfile() and path == Path(path.name), member.name
            with tar.extractfile(member) as stream:
                (stage / path.name).write_bytes(stream.read())
    manifest = json.loads((stage / "RELEASE_MANIFEST.json").read_text())
    assert set(manifest) == {p.name for p in stage.iterdir()} - {"RELEASE_MANIFEST.json"}
    for name, digest in manifest.items():
        assert hashlib.sha256((stage / name).read_bytes()).hexdigest() == digest, name
    settings = json.loads((stage / "market_plan_settings.json").read_text())
    assert settings["version"] == "symmetric_trend_plan_v2_alpha" and settings["breakout_hours"] == 72
    assert 'RELEASE="paper-20261219-alpha-r2"' in (stage / "paper_plan_runtime.py").read_text()
    assert "def fill_short_gaps" in (stage / "paper_market_plan.py").read_text()
    config = json.loads((stage / "strategy_config.json").read_text())
    assert config["CONFIG_VERSION"] == "v49_alpha_20261219"
    # Settings and config must match what is running: this release changes code only.
    for name in ("market_plan_settings.json", "strategy_config.json", "paper_settings.json", "larry_perp_v1.py"):
        assert (stage / name).read_bytes() == (PRIOR / name).read_bytes(), f"{name} differs from the running release"
    test = subprocess.run([PYTHON, "-B", "-m", "unittest", "discover"], cwd=stage,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (stage / "validation.log").write_text(test.stdout)
    print(test.stdout[-1200:], flush=True)
    test.check_returncode()
    assert re.search(rf"Ran {EXPECTED_TESTS} tests", test.stdout) and "\nOK\n" in test.stdout
    (stage / "validation.log").unlink()

    # 2. Current service, snapshot and account.
    sys.path.insert(0, str(stage))
    from paper_health import assess_snapshot
    bucket = storage.Client().bucket(BUCKET)

    def snapshot():
        payload = json.loads(bucket.blob("paper_snapshot.json").download_as_text(timeout=10, retry=None))
        return payload, json.loads(payload["objects"]["perp_engine_state.json"])

    payload, state = snapshot()
    assert assess_snapshot(payload)["healthy"], "current snapshot is not healthy"
    assert state["execution_mode"] == "PAPER" and state["real_orders_enabled"] is False
    assert state.get("paper_release") == PRIOR.name, state.get("paper_release")
    assert run("systemctl", "show", "larry-paper.service", "-p", "WorkingDirectory", "--value") == str(PRIOR)
    before = json.loads(payload["objects"]["paper_account.json"])
    print("Account before:", json.dumps(dict(started_at=before["started_at"], fills=len(before["fills"]),
                                             signed=before["signed"])), flush=True)

    backup_dir = DB.parent / "archives" / ("pre-alpha-r2-" + now().strftime("%Y%m%dT%H%M%SZ"))
    backup_dir.mkdir(mode=0o700, parents=True)
    try:
        # 3. Stop and back up the database.
        run("systemctl", "stop", "larry-paper.service")
        with sqlite3.connect("file:" + str(DB) + "?mode=ro", uri=True) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            stopped = json.loads(db.execute("SELECT value FROM objects WHERE name='paper_account.json'").fetchone()[0])
            history_row = db.execute("SELECT value FROM objects WHERE name='deployment_history.json'").fetchone()
            with sqlite3.connect(backup_dir / "paper.sqlite3") as backup:
                db.backup(backup)
                assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        # 4. Cut over to the new release on the same database.
        shutil.copytree(stage, TARGET)
        TARGET.chmod(0o755)
        for name, digest in manifest.items():
            assert hashlib.sha256((TARGET / name).read_bytes()).hexdigest() == digest, name
        DROPIN.write_text(f"[Service]\nWorkingDirectory={TARGET}\nEnvironment=PAPER_DB_PATH={DB}\n"
                          f"Environment=PAPER_PROFILE=10k\nExecStart=\nExecStart={PYTHON} {TARGET}/larry_perp_v1.py\n")
        run("systemctl", "daemon-reload")
        cutover = now()
        run("systemctl", "start", "larry-paper.service")
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                payload, state = snapshot()
            except (GoogleAPIError, NotFound, KeyError, ValueError):
                time.sleep(5)
                continue
            health = assess_snapshot(payload)
            account = json.loads(payload["objects"]["paper_account.json"])
            plan = state.get("market_plan") or {}
            if (health["healthy"] and state.get("paper_release") == TARGET.name
                    and datetime.fromisoformat(plan.get("generated_at", "1970-01-01T00:00:00+00:00")) > cutover
                    and plan.get("version") == settings["version"] and plan.get("valid") is True
                    and account["started_at"] == stopped["started_at"]
                    and len(account["fills"]) >= len(stopped["fills"])
                    and state.get("execution_mode") == "PAPER" and state.get("real_orders_enabled") is False):
                break
            time.sleep(5)
        else:
            raise RuntimeError("new release did not publish a healthy snapshot with a valid market plan on the same account")
        assert run("systemctl", "is-active", "larry-paper.service") == "active"

        # 5. Deployment history.
        record = dict(release=TARGET.name, previous_release=PRIOR.name, deployed_at=cutover.isoformat(),
                      verified_at=now().isoformat(), performance_reset=False, database=str(DB),
                      account_started_at=account["started_at"], fills_at_cutover=len(stopped["fills"]),
                      database_backup=str(backup_dir / "paper.sqlite3"), tests_passed=EXPECTED_TESTS,
                      engine_sha256=manifest["larry_perp_v1.py"], config_version=config["CONFIG_VERSION"],
                      note="Fill <=2h candle gaps (Friday perp maintenance hour)",
                      market_plan_valid=plan.get("valid"), health=health)
        history = json.loads(history_row[0]) if history_row else []
        with sqlite3.connect(DB, timeout=30) as db:
            db.execute("INSERT INTO objects VALUES (?,?,1) ON CONFLICT(name) DO UPDATE SET value=excluded.value,generation=generation+1",
                       ("deployment_history.json", json.dumps(history + [record])))
        (backup_dir / "deployment.json").write_text(json.dumps(record, indent=2))
        print(json.dumps(record), flush=True)
    except BaseException:
        print("Rolling back to", PRIOR.name, flush=True)
        subprocess.run(["systemctl", "stop", "larry-paper.service"])
        DROPIN.unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"])
        subprocess.run(["systemctl", "start", "larry-paper.service"])
        raise


if __name__ == "__main__":
    main()
