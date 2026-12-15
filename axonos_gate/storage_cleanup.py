"""Guarded deletion of a registered, loop-backed persistent home on Linux."""

from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess

if __package__:
    from .wallet_policy import storage_billing_exempt
else:
    from wallet_policy import storage_billing_exempt


# Same allocation lock as session_manager. Never wait behind a session launch.
_ALLOCATION_LOCK = 0x41584750
_LOOP_CLR_FD = 0x4C01  # linux/loop.h


class CleanupError(RuntimeError):
    """The home could not be safely retired."""


def _require(condition, message):
    if not condition:
        raise CleanupError(message)


def _run(*args):
    return subprocess.check_output(args, stderr=subprocess.PIPE, text=True, timeout=10).strip()


def _device(name, expected_created):
    volume, = json.loads(_run("docker", "volume", "inspect", name))
    options = volume.get("Options") or {}
    device = options.get("device", "")
    _require(volume["Name"] == name and volume["Driver"] == "local"
             and options == {"type": "ext4", "device": device}
             and re.fullmatch(r"/dev/loop[0-9]+", device),
             "unrecognized volume or backing device")
    created = datetime.fromisoformat(volume["CreatedAt"].replace("Z", "+00:00"))
    _require(created.tzinfo is not None and
             (expected_created is None or created.timestamp() == expected_created),
             "volume identity changed")
    _require(not _run("docker", "ps", "-aq", "--filter", "volume=" + name),
             "volume is referenced by a container")
    return device


def _loops(path):
    return _run("losetup", "--list", "--noheadings", "--output", "NAME",
                "--associated", str(path)).splitlines()


@contextmanager
def _exclusive_loop(device, path):
    # O_EXCL on a block device refuses mounted filesystems. Hold that exact
    # device open across Docker removal so a reused loop number cannot be cleared.
    fd = os.open(device, os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISBLK(info.st_mode) and os.major(info.st_rdev) == 7
                 and os.minor(info.st_rdev) == int(device.removeprefix("/dev/loop")), "wrong loop device")
        _require(_loops(path) == [device], "ambiguous or mismatched loop association")
        yield fd
    finally:
        os.close(fd)


def _check_file(directory, filename, original):
    current = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    _require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1
             and os.path.samestat(current, original), "backing image changed")


def _remove_image(name, capacity, expected_created, dry_run):
    root = Path(os.getenv("AXGT_PERSISTENT_STORAGE_DIR", "/var/lib/docker/axonos_storage").strip())
    _require(root.is_absolute() and root != Path("/") and root.resolve(strict=True) == root,
             "invalid storage directory")
    filename = name + ".ext4"
    path = root / filename
    device = _device(name, expected_created)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        image = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            original = os.fstat(image)
            _check_file(directory, filename, original)
            _require(original.st_size == capacity and os.pread(image, 2, 1080) == b"\x53\xef",
                     "capacity or ext4 signature mismatch")
            fcntl.flock(image, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with _exclusive_loop(device, path) as loop:
                _check_file(directory, filename, original)
                if dry_run:
                    return
                # Never force removal. Docker must still agree this is unused.
                _run("docker", "volume", "rm", name)
                try:
                    fcntl.ioctl(loop, _LOOP_CLR_FD)
                except OSError as exc:
                    raise CleanupError("volume removed but detach failed, inspect retained image") from exc
            # Linux may defer detach until the last user of the device exits.
            _require(not _loops(path), "detach pending, inspect retained image")
            _check_file(directory, filename, original)
            os.unlink(filename, dir_fd=directory)
        finally:
            os.close(image)
    finally:
        os.close(directory)


def prune_home(conn, wallet, prefix, limit, *, expected_created=None, dry_run=False):
    """Recheck eligibility under locks. Return False for ineligible wallets.

    The caller owns the connection. Commit the capacity deletion only when
    physical cleanup succeeds. Never infer ownership from a filename alone.
    """
    owner = wallet.lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", owner) or storage_billing_exempt(owner):
        return False
    _require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", prefix)
             and math.isfinite(limit) and limit < 0, "invalid storage policy")
    name = prefix + owner
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '2s'")
        cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (_ALLOCATION_LOCK,))
        if not cur.fetchone()[0]:
            return False
        cur.execute("SELECT pg_advisory_xact_lock_shared(hashtext('axgt_storage_exemptions'))")
        cur.execute(
            """SELECT d.remaining_minutes, e.exempt
                 FROM axgt_deposits d LEFT JOIN axgt_storage_exemptions e
                   ON e.wallet_address = lower(d.wallet_address)
                WHERE lower(d.wallet_address) = %s FOR UPDATE OF d""", (owner,))
        rows = cur.fetchall()
        if len(rows) != 1:
            return False
        balance, protected = rows[0]
        if protected or balance is None or not math.isfinite(balance) or balance >= limit:
            return False
        cur.execute("""SELECT 1 FROM axgt_sessions WHERE lower(wallet_address) = %s
                       AND status IS DISTINCT FROM 'ended' LIMIT 1""", (owner,))
        if cur.fetchone():
            return False
        cur.execute("""SELECT wallet_address, volume_name, provisioned_bytes
                         FROM axgt_storage_volumes
                        WHERE lower(wallet_address) = %s OR volume_name = %s FOR UPDATE""",
                    (owner, name))
        homes = cur.fetchall()
        if not homes:
            return False
        _require(len(homes) == 1 and homes[0][:2] == (owner, name),
                 "capacity record does not uniquely identify this home")
        if not dry_run:
            cur.execute("""DELETE FROM axgt_storage_volumes
                            WHERE wallet_address = %s AND volume_name = %s""", (owner, name))
            _require(cur.rowcount == 1, "capacity record changed")
        _remove_image(name, homes[0][2], expected_created, dry_run)
        return True
