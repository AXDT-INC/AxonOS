"""Test the irreversible path with private sparse files and disposable PostgreSQL."""
from contextlib import ExitStack
import os
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2

from axonos_gate import storage_cleanup as cleanup
from axonos_gate import session_launcher_service as service


OWNER = "0x" + "a" * 40
OTHER = "0x" + "b" * 40
PREFIX = "axgt-user-storage-"
NAME = PREFIX + OWNER
CAPACITY = 32 * 1024**2
CREATED = 1767225600
DEVICE = "/dev/loop77"


class BackingImageTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, AXGT_PERSISTENT_STORAGE_DIR=str(self.root)))
        self.image = self.root / (NAME + ".ext4")
        with self.image.open("wb") as image:
            image.truncate(CAPACITY)
        subprocess.run(["mkfs.ext4", "-q", "-F", str(self.image)], check=True)
        self.volume = dict(Name=NAME, Driver="local", CreatedAt="2026-01-01T00:00:00Z",
                           Options={"type": "ext4", "device": DEVICE})
        self.events = []
        self.loops = [DEVICE]
        self.in_use = False
        self.commands = stack.enter_context(patch.object(cleanup, "_run", side_effect=self.command))
        self.ioctl = stack.enter_context(patch.object(cleanup.fcntl, "ioctl", side_effect=self.detach))
        # Exercise the actual file operations. Only the block device is synthetic.
        real_open, real_fstat = os.open, os.fstat
        self.loop_fd = None

        def open_fd(path, flags, *args, **kwargs):
            if path == DEVICE:
                self.assertTrue(flags & os.O_EXCL)
                self.loop_fd = real_open("/dev/null", os.O_RDONLY)
                return self.loop_fd
            return real_open(path, flags, *args, **kwargs)

        def fstat(fd):
            if fd == self.loop_fd:
                return type("Loop", (), dict(st_mode=0o060000, st_rdev=os.makedev(7, 77)))
            return real_fstat(fd)

        stack.enter_context(patch.object(cleanup.os, "open", side_effect=open_fd))
        stack.enter_context(patch.object(cleanup.os, "fstat", side_effect=fstat))

    def command(self, *cmd):
        if cmd == ("docker", "volume", "inspect", NAME):
            return json.dumps([self.volume])
        if cmd == ("docker", "ps", "-aq", "--filter", "volume=" + NAME):
            return "busy" if self.in_use else ""
        if cmd == ("docker", "volume", "rm", NAME):
            self.events.append("remove")
            return NAME
        if cmd == ("losetup", "--list", "--noheadings", "--output", "NAME",
                   "--associated", str(self.image)):
            return "\n".join(self.loops)
        self.fail(cmd)

    def detach(self, fd, request):
        self.assertEqual((fd, request), (self.loop_fd, cleanup._LOOP_CLR_FD))
        self.assertTrue(self.image.is_file())
        self.events.append("detach")
        self.loops.clear()

    def remove(self, dry_run=False):
        cleanup._remove_image(NAME, CAPACITY, CREATED, dry_run)

    def test_dry_run_then_remove_only_matched_file(self):
        other = self.root / (PREFIX + OTHER + ".ext4")
        other.write_bytes(b"preserve")
        self.remove(dry_run=True)
        self.assertTrue(self.image.exists())
        self.assertFalse(self.events)
        self.remove()
        self.assertEqual(self.events, ["remove", "detach"])
        self.assertFalse(self.image.exists())
        self.assertEqual(other.read_bytes(), b"preserve")
        with self.assertRaises(FileNotFoundError):
            self.remove()

    def test_refuse_busy_mismatched_replaced_or_legacy_volume(self):
        for fields in [{"Driver": "remote"}, {"Name": NAME + "x"}, {"Options": None},
                       {"CreatedAt": "2026-01-02T00:00:00Z"},
                       {"Options": {"type": "ext4", "device": "/dev/loop77p1"}}]:
            with self.subTest(fields=fields), patch.dict(self.volume, fields):
                with self.assertRaises(cleanup.CleanupError):
                    self.remove()
        self.in_use = True
        with self.assertRaises(cleanup.CleanupError):
            self.remove()
        self.in_use = False
        for self.loops in [[], ["/dev/loop8"], [DEVICE, "/dev/loop5"]]:
            with self.assertRaises(cleanup.CleanupError):
                self.remove()
        self.assertFalse(self.events)
        self.assertTrue(self.image.exists())

    def test_hardlink_symlink_capacity_and_bad_magic_refused(self):
        link = self.root / "alias"
        os.link(self.image, link)
        with self.assertRaises(cleanup.CleanupError):
            self.remove()
        self.image.unlink()
        self.image.symlink_to(link)
        with self.assertRaises(OSError):
            self.remove()
        self.image.unlink()
        link.rename(self.image)
        with self.assertRaises(cleanup.CleanupError):
            cleanup._remove_image(NAME, CAPACITY // 2, CREATED, False)
        with self.image.open("r+b") as f:
            f.seek(1080)
            f.write(b"xx")
        with self.assertRaises(cleanup.CleanupError):
            self.remove()
        self.assertFalse(self.events)

    def test_docker_refusal_does_not_detach_or_unlink(self):
        def refuse(*cmd):
            if cmd[:3] == ("docker", "volume", "rm"):
                raise subprocess.CalledProcessError(1, cmd)
            return self.command(*cmd)
        self.commands.side_effect = refuse
        with self.assertRaises(subprocess.CalledProcessError):
            self.remove()
        self.ioctl.assert_not_called()
        self.assertTrue(self.image.exists())

    def test_failed_or_deferred_detach_retains_image(self):
        for failure in [OSError("busy"), None]:
            self.ioctl.side_effect = failure
            with self.assertRaises(cleanup.CleanupError):
                self.remove()
            self.assertTrue(self.image.exists())

    def test_never_unlink_replacement_after_detach(self):
        def replace(fd, request):
            self.detach(fd, request)
            self.image.rename(self.root / "old")
            self.image.write_bytes(b"replacement")
        self.ioctl.side_effect = replace
        with self.assertRaises(cleanup.CleanupError):
            self.remove()
        self.assertEqual(self.image.read_bytes(), b"replacement")


@unittest.skipUnless(os.getenv("AXONOS_TEST_DB_URL"), "requires disposable PostgreSQL")
class DebtGuardTests(unittest.TestCase):
    def setUp(self):
        dsn = os.environ["AXONOS_TEST_DB_URL"]
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        self.addCleanup(admin.close)
        schema = "cleanup_" + uuid4().hex
        self.cur = admin.cursor()
        self.cur.execute("CREATE SCHEMA " + schema)
        self.addCleanup(self.cur.execute, "DROP SCHEMA " + schema + " CASCADE")
        self.cur.execute("SET search_path TO " + schema)
        self.cur.execute("""
            CREATE TABLE axgt_deposits (wallet_address text PRIMARY KEY, remaining_minutes float8);
            CREATE TABLE axgt_sessions (wallet_address text, status text);
            CREATE TABLE axgt_storage_exemptions (wallet_address text PRIMARY KEY, exempt boolean);
            CREATE TABLE axgt_storage_volumes (wallet_address text PRIMARY KEY, volume_name text, provisioned_bytes bigint)
        """)
        self.cur.execute("INSERT INTO axgt_deposits VALUES (%s,-1500)", (OWNER,))
        self.cur.execute("INSERT INTO axgt_storage_volumes VALUES (%s,%s,%s)", (OWNER, NAME, CAPACITY))
        self.conn = psycopg2.connect(dsn, options="-c search_path=" + schema)
        self.addCleanup(self.conn.close)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        self.remove = stack.enter_context(patch.object(cleanup, "_remove_image"))

    def retire(self, dry_run=False):
        return cleanup.prune_home(self.conn, OWNER, PREFIX, -1440, dry_run=dry_run)

    def count(self):
        self.cur.execute("SELECT count(*) FROM axgt_storage_volumes")
        return self.cur.fetchone()[0]

    def test_explicit_enable_required_and_whitelist_rechecked(self):
        service._prune_volume(self.conn, OWNER, PREFIX, -1440, CREATED)
        self.assertEqual(self.count(), 1)
        os.environ["AXONOS_WHITELISTED_WALLETS"] = OWNER.upper()
        self.assertFalse(self.retire())
        os.environ.clear()
        self.cur.execute("INSERT INTO axgt_storage_exemptions VALUES (%s,true)", (OWNER,))
        self.assertFalse(self.retire())
        self.remove.assert_not_called()

    def test_topup_or_exact_boundary_cancels_prior_decision(self):
        for balance in [1, -1440, float("nan"), float("-inf")]:
            self.cur.execute("UPDATE axgt_deposits SET remaining_minutes=%s", (balance,))
            self.assertFalse(self.retire())
        self.remove.assert_not_called()

    def test_active_claim_or_nonended_session_blocks_removal(self):
        self.cur.execute("SELECT pg_advisory_lock(%s)", (cleanup._ALLOCATION_LOCK,))
        try:
            self.assertFalse(self.retire())
        finally:
            self.cur.execute("SELECT pg_advisory_unlock(%s)", (cleanup._ALLOCATION_LOCK,))
        self.cur.execute("INSERT INTO axgt_sessions VALUES (%s,'starting')", (OWNER.upper(),))
        self.assertFalse(self.retire())
        self.remove.assert_not_called()

    def test_ambiguous_owner_or_registry_and_bad_inputs_refused(self):
        self.cur.execute("INSERT INTO axgt_deposits VALUES (%s, -2000)", (OWNER.upper(),))
        self.assertFalse(self.retire())
        self.cur.execute("DELETE FROM axgt_deposits WHERE wallet_address=%s", (OWNER.upper(),))
        self.cur.execute("UPDATE axgt_storage_volumes SET wallet_address=%s", (OTHER,))
        with self.assertRaises(cleanup.CleanupError):
            self.retire()
        for prefix, limit in [("../", -1), (PREFIX, float("nan")), (PREFIX, 0)]:
            with self.assertRaises(cleanup.CleanupError):
                cleanup.prune_home(self.conn, OWNER, prefix, limit)
        self.assertFalse(cleanup.prune_home(self.conn, OWNER + "/", PREFIX, -1))
        self.remove.assert_not_called()

    def test_capacity_rollback_dry_run_and_idempotence(self):
        self.assertTrue(self.retire(True))
        self.remove.assert_called_once_with(NAME, CAPACITY, None, True)
        self.assertEqual(self.count(), 1)
        self.remove.side_effect = cleanup.CleanupError("busy")
        with self.assertRaises(cleanup.CleanupError):
            self.retire()
        self.assertEqual(self.count(), 1)
        self.remove.side_effect = None
        self.assertTrue(self.retire())
        self.assertEqual(self.count(), 0)
        self.assertFalse(self.retire())


if __name__ == "__main__":
    unittest.main()
