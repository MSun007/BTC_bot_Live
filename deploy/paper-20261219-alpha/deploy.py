"""Install paper-20261219-alpha on the paper VM and start a fresh $10,000 paper account.

Run as root on larry-paper with the paper venv:
  sudo /opt/larry-paper/venv/bin/python deploy.py --package /tmp/paper-20261219-alpha.tar.gz --sha256 <digest>

What it does, in order (any failure before cutover changes nothing; a failure
after cutover rolls back to the Nov 26 ladder release on the Sept. 26 account):
 1. Verify the package digest, every manifest entry and the 153-test suite.
 2. Confirm the service runs the ladder release, its snapshot is healthy, and
    the Sept. 26 account is flat (pass --allow-open to abandon an open paper
    position in the archived account).
 3. Stop the service and back up the Sept. 26 SQLite account with the backup API.
 4. Copy every live bucket object to archive/paper-10k-20260926-final/, then
    remove the live paper_snapshot.json (the runtime refuses a new account while
    one exists). The bucket, dashboard, monitor and scheduler wiring stay the same.
 5. Point a new systemd drop-in at the release and a new database, start, and
    wait for a healthy PAPER snapshot from the new release with a fresh $10,000
    account and no fills.
"""
import argparse, hashlib, json, re, shutil, sqlite3, subprocess, sys, tarfile, tempfile, time
from datetime import datetime, timezone
from pathlib import Path

from google.api_core.exceptions import GoogleAPIError, NotFound
from google.cloud import storage

RELEASES = Path("/opt/larry-paper/releases")
PRIOR = RELEASES / "paper-20261126-ladder"
TARGET = RELEASES / "paper-20261219-alpha"
DROPIN = Path("/etc/systemd/system/larry-paper.service.d/81-paper-20261219-alpha.conf")
OLD_DB = Path("/var/lib/larry-paper/paper-10k-20260926.sqlite3")
NEW_DB = Path("/var/lib/larry-paper/paper-10k-20261219.sqlite3")
BUCKET = "larry-paper-10k-20260926-btc-bot-v1-live"
ARCHIVE_PREFIX = "archive/paper-10k-20260926-final/"
EXPECTED_TESTS = 153
PYTHON = "/opt/larry-paper/venv/bin/python"


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def now():
    return datetime.now(timezone.utc)


def account_summary(account):
    equity = (account["starting_equity"] + account["gross"] - account["fees"] + account["funding"]
              + account["signed"] * .01 * (account["mark"] - account["average"]))
    return dict(started_at=account["started_at"], starting_equity=account["starting_equity"],
                fills=len(account["fills"]), signed=account["signed"], gross=account["gross"],
                fees=account["fees"], funding=account["funding"], equity=equity)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True, type=Path)
    ap.add_argument("--sha256", required=True)
    ap.add_argument("--allow-open", action="store_true")
    args = ap.parse_args()

    # 1. Package, manifest and tests.
    assert hashlib.sha256(args.package.read_bytes()).hexdigest() == args.sha256, "package digest mismatch"
    assert not TARGET.exists() and not DROPIN.exists() and not NEW_DB.exists(), "target already present"
    stage = Path(tempfile.mkdtemp(prefix="larry-alpha-20261219-"))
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
    assert settings["plan_warning_exits"] is False and settings["risk_per_position_usd"] == 50.0
    config = json.loads((stage / "strategy_config.json").read_text())
    assert config["CONFIG_VERSION"] == "v49_alpha_20261219" and config["LEG_TSL_TRAIL_ATR"] == 8.0
    test = subprocess.run([PYTHON, "-B", "-m", "unittest", "discover"], cwd=stage,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (stage / "validation.log").write_text(test.stdout)
    print(test.stdout[-1200:], flush=True)
    test.check_returncode()
    assert re.search(rf"Ran {EXPECTED_TESTS} tests", test.stdout) and "\nOK\n" in test.stdout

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
    assert run("systemctl", "show", "larry-paper.service", "-p", "WorkingDirectory", "--value") == str(PRIOR)

    archive = OLD_DB.parent / "archives" / ("pre-alpha-reset-" + now().strftime("%Y%m%dT%H%M%SZ"))
    archive.mkdir(mode=0o700, parents=True)
    cutover = None
    archived_names = []
    try:
        # 3. Stop and back up the Sept. 26 account.
        run("systemctl", "stop", "larry-paper.service")
        with sqlite3.connect("file:" + str(OLD_DB) + "?mode=ro", uri=True) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            old_account = json.loads(db.execute("SELECT value FROM objects WHERE name='paper_account.json'").fetchone()[0])
            pending = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            with sqlite3.connect(archive / "paper.sqlite3") as backup:
                db.backup(backup)
                assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        previous_run = account_summary(old_account)
        print("Sept. 26 account at reset:", json.dumps(previous_run), flush=True)
        if old_account["signed"] and not args.allow_open:
            raise RuntimeError(f"Sept. 26 account holds {old_account['signed']} contracts; rerun when flat or pass --allow-open")
        if pending:
            print(f"warning: {pending} queued notifications stay in the archived account", flush=True)

        # 4. Archive bucket objects, then clear the live snapshot.
        for blob in bucket.list_blobs():
            if blob.name.startswith("archive/"):
                continue
            copy = bucket.copy_blob(blob, bucket, ARCHIVE_PREFIX + blob.name)
            assert copy.md5_hash == blob.md5_hash, blob.name
            archived_names.append(blob.name)
        assert "paper_snapshot.json" in archived_names
        bucket.blob("paper_snapshot.json").delete()

        # 5. Cut over to the new release and a new database.
        shutil.copytree(stage, TARGET)
        TARGET.chmod(0o755)
        for name, digest in manifest.items():
            assert hashlib.sha256((TARGET / name).read_bytes()).hexdigest() == digest, name
        DROPIN.write_text(f"[Service]\nWorkingDirectory={TARGET}\nEnvironment=PAPER_DB_PATH={NEW_DB}\n"
                          f"Environment=PAPER_PROFILE=10k\nExecStart=\nExecStart={PYTHON} {TARGET}/larry_perp_v1.py\n")
        run("systemctl", "daemon-reload")
        cutover = now()
        run("systemctl", "start", "larry-paper.service")
        deadline = time.monotonic() + 180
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
                    and plan.get("version") == settings["version"]
                    and datetime.fromisoformat(account["started_at"]) > cutover
                    and account["starting_equity"] == 10000 and account["fills"] == [] and account["signed"] == 0
                    and state.get("execution_mode") == "PAPER" and state.get("real_orders_enabled") is False):
                break
            time.sleep(5)
        else:
            raise RuntimeError("new release did not publish a healthy fresh-account snapshot")
        assert run("systemctl", "is-active", "larry-paper.service") == "active"
        record = dict(release=TARGET.name, previous_release=PRIOR.name, deployed_at=cutover.isoformat(),
                      verified_at=now().isoformat(), performance_reset=True, new_database=str(NEW_DB),
                      new_account_started_at=account["started_at"], starting_equity=10000,
                      previous_database=str(OLD_DB), previous_backup=str(archive / "paper.sqlite3"),
                      previous_run=previous_run, bucket_archive_prefix=ARCHIVE_PREFIX,
                      tests_passed=EXPECTED_TESTS, engine_sha256=manifest["larry_perp_v1.py"],
                      config_version=config["CONFIG_VERSION"], policy_parameters=settings, health=health)
        with sqlite3.connect(NEW_DB, timeout=30) as db:
            db.execute("INSERT INTO objects VALUES (?,?,1) ON CONFLICT(name) DO UPDATE SET value=excluded.value,generation=generation+1",
                       ("deployment_history.json", json.dumps([record])))
        (archive / "deployment.json").write_text(json.dumps(record, indent=2))
        print(json.dumps(record), flush=True)
    except BaseException:
        print("Rolling back to", PRIOR.name, flush=True)
        subprocess.run(["systemctl", "stop", "larry-paper.service"])
        DROPIN.unlink(missing_ok=True)
        if NEW_DB.exists():
            NEW_DB.rename(NEW_DB.with_name(NEW_DB.name + ".failed-" + now().strftime("%Y%m%dT%H%M%SZ")))
        if "paper_snapshot.json" in archived_names:
            bucket.copy_blob(bucket.blob(ARCHIVE_PREFIX + "paper_snapshot.json"), bucket, "paper_snapshot.json")
        subprocess.run(["systemctl", "daemon-reload"])
        subprocess.run(["systemctl", "start", "larry-paper.service"])
        raise


if __name__ == "__main__":
    main()
