"""Apply a wallet-only edit to an existing verified-wallet deployment."""
import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import deploy_production as deploy
from deploy_production import checks, require, Refusal

GATE, WORKER, LAUNCHER = "axonos", "x-capi-worker", "axonos-launcher"
SERVICES = (WORKER, LAUNCHER, GATE)
LIST = "AXONOS_WHITELISTED_WALLETS"
BASE = "X_CAPI_TEST_WALLET_BASELINE"
FILES = ("ca.pem", "proxy-ip")
LOCK = 0x41584750  # session_manager._ALLOCATION_ADVISORY_LOCK_KEY
IDLE = ("SELECT NOT EXISTS (SELECT 1 FROM axgt_sessions "
        "WHERE status IS DISTINCT FROM 'ended' OR allocation_status='allocating')")
DB = ("exec", "-i", "axonos_postgres", "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
      "-U", "axonos_gate", "-d", "axonos_gate")
XDB = ("exec", "-i", "axonos_x_capi_postgres", "psql", "-XqAtw", "-v",
       "ON_ERROR_STOP=1", "-U", "x_capi_bootstrap", "-d", "axonos_x_capi")


def wallets(env):
    require(not (env.get("AXONOS_TEST_CREDIT_WALLETS") or "").strip(),
            "The primary test wallet list overrides the whitelist")
    raw = (env.get(LIST) or "").strip()
    parts = [x.strip().lower() for x in raw.split(",")]
    require(len(raw) <= 4096 and len(parts) == len(set(parts))
            and all(re.fullmatch(r"0x[0-9a-f]{40}", w) for w in parts),
            "Expected a nonempty comma-separated whitelist of distinct wallet addresses")
    return set(parts)


def compare(current, proposed, allow_removals, defaults=None):
    old = wallets(current[GATE])
    new = wallets(proposed[GATE])
    for name in SERVICES:
        a, b = current[name], proposed[name]
        require(wallets(a) == old and wallets(b) == new, "Services disagree on wallet membership")
        expected = {**(defaults or {}).get(name, {}), **b}
        require(all((a.get(k) or "") == (expected.get(k) or "")
                    for k in a.keys() | expected.keys() if k != LIST),
                "Non-wallet configuration changed for " + name)
        if name != LAUNCHER:
            require(a.get(BASE) and a.get(BASE) == b.get(BASE), "Frozen X baseline missing or changed")
    require(not old - new or allow_removals, "Removal requires --allow-removals")
    return old, new


def release_dir(item):
    paths = item["Config"]["Labels"]["com.docker.compose.project.config_files"].split(",")
    files = [Path(p) for p in paths if Path(p).name == "operator-site.json"]
    require(len(files) == 1, "Running gate lacks a unique operator overlay")
    site = files[0].parent
    require(site.is_absolute() and site.resolve() == site and site.stat().st_uid == os.getuid()
            and not site.stat().st_mode & 0o077, "Expected a private operator release directory")
    for filename in ("after-site.json", "operator-site.json", "relay-site.json"):
        path = site / filename
        require(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o077, "Unsafe release overlay")
    require(str(site / "relay-site.json") in paths, "Missing Vault network overlay")
    return site


def verify_relay(job, site, ident):
    folder = site / "axonvault-gate"
    require(not folder.is_symlink() and {p.name for p in folder.iterdir()} == set(FILES),
            "Expected only public relay files")
    for name in FILES:
        path = folder / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o022, "Unsafe relay file")
        digest = job.docker("exec", ident, "sha256sum", "/run/axonvault-gate/" + name,
                            capture=True).split()[0]
        require(hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                "Vault public relay material differs from the running gate")
    job.docker("exec", ident, "/usr/bin/python3", "-ISB", "-c", """
import socket,ssl
ctx=ssl.create_default_context(cafile='/run/axonvault-gate/ca.pem')
ctx.minimum_version=ssl.TLSVersion.TLSv1_3
with socket.create_connection(('axonvault-pilot-edge-1',8443),timeout=5) as s:
    with ctx.wrap_socket(s,server_hostname='app.axonos.io'): pass
""", label="Verify internal Vault TLS")


def query(job, database, sql):
    return job.docker(*database, input_text="BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; "
                      + sql + "; COMMIT;", capture=True, label="Check deployment state")


@contextlib.contextmanager
def allocation_guard(job):
    with subprocess.Popen([*deploy.DOCKER, *DB], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=job.env, bufsize=0) as pg:
        def expect(sql):
            pg.stdin.write((sql + ";\n").encode())
            require(select.select([pg.stdout], [], [], 8)[0] and pg.stdout.readline().strip() == b"t",
                    "Cannot confirm exclusive idle allocation window")

        def check():
            expect("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                   f"AND pid=pg_backend_pid() AND objid={LOCK} AND granted)")
            expect(IDLE)
            job.active_sessions()

        try:
            expect("SET default_transaction_read_only=on; SET statement_timeout='5s'; "
                   f"SET idle_session_timeout='10min'; SELECT pg_try_advisory_lock({LOCK})")
            check()
            yield check
        finally:
            pg.stdin.close()


def backup(job, site):
    path = site / ("pre-wallet-" + job.run_id + ".dump")
    container = "axonos_x_capi_postgres"
    with path.open("xb") as output:
        subprocess.run([*deploy.DOCKER, "exec", container, "pg_dump", "-w", "-Fc",
                        "--lock-wait-timeout=2000", "-U", "x_capi_bootstrap", "-d", "axonos_x_capi"],
                       stdout=output, stderr=subprocess.DEVNULL, env=job.env, timeout=60, check=True)
        output.flush()
        os.fsync(output.fileno())
    with path.open("rb") as archive:
        subprocess.run([*deploy.DOCKER, "exec", "-i", container, "pg_restore",
                        "--exit-on-error", "--file=/dev/null"], stdin=archive, env=job.env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)


def check_policy(job, target, queued=True):
    from axonos_gate import x_capi
    settings = target["services"][GATE]["environment"]
    cfg = x_capi.load_config(settings)
    require(cfg.producer_ready and cfg.mode == "live" and cfg.wallet_exclusion_scope,
            "Verified-wallet measurement is required")
    row = query(job, XDB, "SELECT schema_version,max_policy_epoch,audience_scope,wallet_revision,"
                "cardinality(excluded_wallet_hashes) "
                "FROM x_capi_config_guard CROSS JOIN x_capi_schema_meta").split("|")
    require(len(row) == 5 and row[:3] == ["8", str(cfg.policy_epoch), cfg.audience_scope]
            and int(row[3]) > 0, "Active consent or database schema differs")
    if queued:
        require(query(job, XDB, "SELECT count(*) FROM x_capi_outbox WHERE status IN "
                      "('pending','retrying','leased','dry_run')") == "0",
                "Pending X conversions, retry after delivery")
    return int(row[4])


def identity(item):
    return item["Id"], item["Image"], set(item["NetworkSettings"]["Networks"])


def render(op, original, live):
    """The pinned plan may only add release image IDs and the existing Vault link."""
    doc = json.loads(op.compose_run("config", "--format", "json", capture=True))
    expected = copy.deepcopy(original)
    for name in SERVICES:
        expected["services"][name]["image"] = live[name]["Image"]
        nets = {doc["networks"][n]["name"] for n in doc["services"][name]["networks"]}
        require(nets == identity(live[name])[2], "Network drift for " + name)
    expected["services"]["x-capi-privacy-init"]["image"] = live[WORKER]["Image"]
    front = doc["networks"].pop("existing_vault_front")
    require(front.get("external") is True and front.get("name") in identity(live[GATE])[2],
            "Expected external Vault network")
    require(doc["services"][GATE]["networks"].pop("existing_vault_front") == {"gw_priority": -1},
            "Unexpected relay route priority")
    require(expected == doc, "Operator overlays differ from verified deployment")
    return hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).digest()


def controller():
    return deploy.Deployment(SimpleNamespace(check=True, with_capi_backend=False,
                                             preserve_session=[], health_timeout=120))


def pinned(site):
    op = controller()
    op.compose += ["-f", str(site / "operator-site.json"), "-f",
                   str(op.root / "docker-compose.x-capi-live.yml"), "-f", str(site / "relay-site.json")]
    return op


def protected(job):
    return set(query(job, DB, "SELECT lower(wallet_address) FROM axgt_storage_exemptions "
                     "WHERE exempt").splitlines())


def preflight(site, current, directory):
    # Recheck the actual running wallet set against the existing launcher before
    # evaluating the requested change. Only public addresses enter the temporary file.
    previous = Path(directory) / "installed.json"
    previous.write_text(json.dumps({"services": {
        name: {"environment": {LIST: current[name][LIST]}} for name in SERVICES}}))
    job = controller()
    job.compose += ["-f", str(site / "after-site.json"), "-f", str(previous)]
    job.preflight()
    require(job.mode == "live", "This command requires the live installation")
    return job


def stage(op, site, name, original, desired):
    require(identity(op.inspect_service(name)[0])[:2] == identity(original)[:2],
            "Service changed before update")
    op.compose_run("up", "--no-deps", "--no-start", "--no-build", "--pull", "never",
                   "--force-recreate", name, timeout=150, label="Stage " + name)
    item = op.inspect_service(name)[0]
    require(item["State"]["Status"] == "created" and item["Image"] == original["Image"],
            "Staged image differs for " + name)
    actual = checks.environment(item)
    require(all((actual.get(k) or "") == (v or "") for k, v in desired.items()),
            "Staged configuration differs for " + name)
    if name == GATE:
        op.docker("cp", str(site / "axonvault-gate"), item["Id"] + ":/run/", timeout=100,
                  label="Restore public Vault trust files")
    op.docker("start", item["Id"], timeout=120, label="Start " + name)
    op.wait(name, "healthy")
    started = op.require_healthy(name)[0]
    require(identity(started) == (item["Id"], *identity(original)[1:]), "Unexpected service or network")
    if name == GATE:
        verify_relay(op, site, started["Id"])


def activate(job, op, site, live, target, new, verify):
    with allocation_guard(job) as idle:
        job.recheck()
        verify()
        idle()
        limits = target["services"][LAUNCHER]["environment"]
        threshold = float(limits["AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES"])
        require(math.isfinite(threshold) and threshold < 0, "Invalid storage threshold")
        at_risk = query(job, DB, "SELECT lower(d.wallet_address) FROM axgt_storage_volumes v "
                        "JOIN axgt_deposits d ON lower(d.wallet_address)=lower(v.wallet_address) "
                        f"WHERE d.remaining_minutes <= {threshold}").splitlines()
        require(set(at_risk) <= new, "Review homes at the deletion threshold before restarting maintenance")
        try:
            for name in (GATE, WORKER):
                job.docker("stop", "--time", "60", live[name]["Id"], timeout=85, label="Drain " + name)
            require(query(job, XDB, "SELECT lifecycle_state FROM x_capi_worker_state") == "clean",
                    "X worker did not drain cleanly")
            check_policy(job, target)
            backup(job, site)
            verify()
            idle()
        except BaseException:
            # Only the original containers are restorable before the policy write.
            for name in (WORKER, GATE):
                ident = live[name]["Id"]
                if job.docker("inspect", "--format", "{{.State.Status}}", ident, capture=True) == "exited":
                    job.docker("start", ident, timeout=100)
            raise
        print("Applying the new wallet revision. Preserve X history on any failure.", flush=True)
        for name in SERVICES:
            idle()
            verify()
            stage(op, site, name, live[name], target["services"][name]["environment"])
            if name == WORKER:
                checks.worker_check(op.require_healthy(WORKER), "live",
                                    deploy.checked_output(checks.configured_worker, target))
            if name == LAUNCHER:
                deadline = time.monotonic() + 90
                while protected(job) != new and time.monotonic() < deadline:
                    time.sleep(2)
                require(protected(job) == new, "Storage exemptions did not synchronize")
        check_policy(job, target, queued=False)
        for route in ("/.well-known/oauth-authorization-server", "/oauth/jwks", "/vnc.html",
                      "/privacy-preferences.html"):
            status = job.command(["curl", "--disable", "--noproxy", "*", "--silent", "--output",
                                  "/dev/null", "--write-out", "%{http_code}", "--max-time", "10",
                                  "https://app.axonos.io" + route], capture=True)
            require(status == "200", "Public postflight failed for " + route)


def execute(args):
    with deploy.deployment_lock(), tempfile.TemporaryDirectory(prefix="axonos-wallet-") as tmp:
        probe = controller()
        live = {name: probe.require_healthy(name)[0] for name in SERVICES}
        site = release_dir(live[GATE])
        current = {n: checks.environment(live[n]) for n in SERVICES}
        job = preflight(site, current, tmp)
        desired = controller()
        desired.mode = job.mode
        desired.compose += ["-f", str(site / "after-site.json"),
                            "-f", str(job.root / "docker-compose.x-capi-live.yml")]
        target, stamp = desired.load_config()
        op = pinned(site)
        plan = render(op, target, live)
        defaults = {}
        for name in SERVICES:
            values = job.docker("image", "inspect", live[name]["Image"], "--format",
                                "{{json .Config.Env}}", capture=True)
            defaults[name] = dict(entry.split("=", 1) for entry in json.loads(values) or [])
        old, new = compare(current, {n: target["services"][n]["environment"] for n in SERVICES},
                           args.allow_removals, defaults)
        require(protected(job) == old, "Storage exemptions differ from active wallets")
        require(query(job, DB, IDLE) == "t", "Sessions or allocations are open")
        verify_relay(job, site, live[GATE]["Id"])
        recorded = check_policy(job, target, queued=old != new)
        require(recorded + len(new - old) <= 4096, "Wallet history may exceed the worker limit")
        print(f"Wallet preflight passed. Current {len(old)}, proposed {len(new)}, "
              f"additions {len(new-old)}, removals {len(old-new)}.", flush=True)
        if old == new:
            print("Already current. No services changed.")
            return
        op.compose_run("--dry-run", "up", "--no-deps", "--no-start", "--force-recreate",
                       "--no-build", "--pull", "never", *SERVICES, label="Wallet Compose plan")
        if not args.apply:
            print("Check only. Use --apply during an idle maintenance window.")
            return

        def verify():
            doc, now = desired.load_config()
            require(now == stamp and render(op, doc, live) == plan, "Plan changed during deployment")

        activate(job, op, site, live, target, new, verify)
        review = controller()
        review.compose += ["-f", str(site / "after-site.json")]
        review.preflight()
        print("Verified the updated gate, X worker, launcher, storage exemptions and Vault relay.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Validate only (default)")
    mode.add_argument("--apply", action="store_true", help="Apply the verified list in an idle window")
    parser.add_argument("--allow-removals", action="store_true", help="Permit loss of storage exemptions")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        execute(args)
    except (Refusal, deploy.resources.Refusal) as exc:
        print("Wallet update stopped.", exc, file=sys.stderr)
        return 1
    except Exception as exc:
        # Never expose captured Compose documents or raw Docker errors.
        print("Wallet deployment stopped. Check service state.", type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
