"""Offline tests for the host-only wallet access updater."""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import update_wallet_access as w

A, B = ("0x" + digit * 40 for digit in "12")


def environments(addresses, granters=""):
    settings = {n: {w.LIST: addresses, w.BASE: A if n != w.LAUNCHER else "",
                    "X_CAPI_CONSENT_POLICY_EPOCH": "2"} for n in w.SERVICES}
    settings[w.GATE][w.GRANTERS] = granters
    return settings


class Policy(unittest.TestCase):
    def test_wallet_only(self):
        old = environments(A)
        new = environments(A + ", " + B)
        plan = w.compare(old, new, False)
        self.assertEqual((plan.old_wallets, plan.wallets), ({A}, {A, B}))
        self.assertEqual(plan.services, w.SERVICES)
        self.assertEqual(w.compare(old, deepcopy(old), False).services, ())
        self.assertEqual(w.compare(new, environments(B + "," + A), False).services, ())

    def test_granter_only_and_combined(self):
        old = environments(A)
        del old[w.GATE][w.GRANTERS]
        new = environments(A, B)
        access = w.compare(old, new, False)
        self.assertEqual(access.services, (w.GATE,))
        self.assertEqual((access.old_granters, access.granters), (set(), {B}))
        self.assertEqual(access.wallets, {A})
        both = w.compare(old, environments(A + "," + B, A), False)
        self.assertEqual(both.services, w.SERVICES)
        self.assertEqual(both.granters, {A})
        self.assertEqual(w.compare(old, environments(A, "   "), False).services, ())

    def test_granter_normalization_and_removal(self):
        old = environments(A, A + "," + B)
        reordered = environments(A, "  " + B.upper() + ", " + A + " ")
        self.assertEqual(w.compare(old, reordered, False).services, ())
        for new in (environments(A, B), environments(A), environments(A + "," + B)):
            with self.assertRaisesRegex(w.Refusal, "allow-removals"):
                w.compare(old, new, False)
            self.assertEqual(w.compare(old, new, True).services,
                             (w.GATE,) if new[w.GATE][w.LIST] == A else w.SERVICES)

    def test_refuse_invalid_granters(self):
        for raw in (B + ",", B + "," + B.upper(), "0x1", B + ",typo",
                    "0x" + "0" * 40, "0x6775657374" + "f" * 30):
            with self.subTest(raw=raw), self.assertRaises(w.Refusal):
                w.compare(environments(A), environments(A, raw), True)

    def test_granters_cannot_leak_to_other_services_or_be_inherited(self):
        for name in (w.LAUNCHER, w.WORKER):
            new = environments(A, B)
            new[name][w.GRANTERS] = B
            with self.assertRaises(w.Refusal):
                w.compare(environments(A), new, False)
        missing = environments(A)
        del missing[w.GATE][w.GRANTERS]
        with self.assertRaises(w.Refusal):
            w.compare(environments(A), missing, False, {w.GATE: {w.GRANTERS: B}})

    def test_explicit_removal(self):
        old, new = environments(A + "," + B), environments(B)
        with self.assertRaises(w.Refusal):
            w.compare(old, new, False)
        self.assertEqual(w.compare(old, new, True).wallets, {B})

    def test_refuse_invalid_or_empty(self):
        for raw in ("", A + ",", A + "," + A, "bad", "0x1", B + ",typo"):
            with self.subTest(raw=raw), self.assertRaises(w.Refusal):
                w.compare(environments(A), environments(raw), True)

    def test_drift(self):
        for name in w.SERVICES:
            for key in (w.BASE, "AXONOS_TEST_CREDIT_WALLETS", "X_CAPI_CONSENT_POLICY_EPOCH",
                        "AXGT_STORAGE_BILLING_FROM", w.LIST):
                changed = environments(A)
                changed[name][key] = B
                with self.subTest(name=name, key=key), self.assertRaises(w.Refusal):
                    w.compare(environments(A), changed, True)

    def test_removed_setting_and_image_defaults(self):
        old = environments(A)
        old[w.GATE]["IMAGE_DEFAULT"] = "original"
        with self.assertRaises(w.Refusal):
            w.compare(old, environments(A), False)
        w.compare(old, environments(A), False, {w.GATE: {"IMAGE_DEFAULT": "original"}})

    def test_pinned_plan_checks_unrelated_services(self):
        doc = {"networks": {"n": {"name": "control"}},
               "services": {n: {"networks": {"n": None}} for n in w.SERVICES}}
        doc["services"]["x-capi-privacy-init"] = {}
        actual = deepcopy(doc)
        actual["networks"]["existing_vault_front"] = {"external": True, "name": "vault"}
        actual["services"][w.GATE]["networks"]["existing_vault_front"] = {"gw_priority": -1}
        live = {}
        for name in w.SERVICES:
            nets = {"control": {}}
            if name == w.GATE:
                nets["vault"] = {}
            live[name] = {"Image": name, "Id": name, "NetworkSettings": {"Networks": nets}}
            actual["services"][name]["image"] = name
        actual["services"]["x-capi-privacy-init"]["image"] = w.WORKER
        op = MagicMock()
        op.compose_run.return_value = json.dumps(actual)
        self.assertTrue(w.render(op, doc, live))
        actual["services"][w.GATE]["image"] = "stale"
        op.compose_run.return_value = json.dumps(actual)
        with self.assertRaises(w.Refusal):
            w.render(op, doc, live)

    def test_relay_permissions_survive_copy_to_non_root_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "axonvault-gate"
            folder.mkdir()
            for name in w.FILES:
                (folder / name).write_text("fixture")
                (folder / name).chmod(0o444)
            folder.chmod(0o700)
            with self.assertRaises(w.Refusal):
                w.check_relay_files(Path(tmp))
            folder.chmod(0o755)
            self.assertEqual(w.check_relay_files(Path(tmp)), folder)
            (folder / w.FILES[0]).chmod(0o600)
            with self.assertRaises(w.Refusal):
                w.check_relay_files(Path(tmp))


class Lifecycle(unittest.TestCase):
    def test_check_reports_counts_and_only_plans_changed_services(self):
        old = environments(A)
        live = {name: {"Id": name, "Image": name,
                       "Config": {"Env": [k + "=" + v for k, v in env.items()]}}
                for name, env in old.items()}
        for new, services in ((old, ()), (environments(A, B), (w.GATE,)),
                              (environments(A + "," + B, B), w.SERVICES)):
            job, op = MagicMock(), MagicMock()
            job.require_healthy.side_effect = lambda name: [live[name]]
            job.docker.return_value = "[]"
            target = {"services": {name: {"environment": env} for name, env in new.items()}}
            job.load_config.return_value = (target, "stamp")
            log = StringIO()
            with patch.object(w.deploy, "deployment_lock", return_value=nullcontext()), \
                    patch.object(w, "controller", return_value=job), \
                    patch.object(w, "release_dir", return_value=Path(".")), \
                    patch.object(w, "preflight", return_value=job), \
                    patch.object(w, "pinned", return_value=op), patch.object(w, "render"), \
                    patch.object(w, "protected", return_value={A}), patch.object(w, "verify_relay"), \
                    patch.object(w, "query", return_value="t"), patch.object(w, "activate") as activate, \
                    patch.object(w, "check_policy", return_value=1) as policy, redirect_stdout(log):
                w.execute(SimpleNamespace(allow_removals=False, apply=False))
            activate.assert_not_called()
            policy.assert_called_once_with(job, target, queued=w.WORKER in services)
            if services:
                op.compose_run.assert_called_once()
                args = op.compose_run.call_args.args
                self.assertEqual(args[0], "--dry-run")
                self.assertIn("--no-deps", args)
                self.assertEqual(tuple(a for a in args if a in w.SERVICES), services)
            else:
                op.compose_run.assert_not_called()
            self.assertIn("GPU credit granters", log.getvalue())
            self.assertIn("Whitelist", log.getvalue())
            self.assertNotIn(A, log.getvalue())
            self.assertNotIn(B, log.getvalue())

    def test_cutover_order_and_early_recovery(self):
        for fail in (False, True):
            job, op = MagicMock(), MagicMock()
            states = []
            live = {n: {"Id": n} for n in w.SERVICES}
            settings = environments(A + "," + B, B)
            access = w.compare(environments(A), settings, False)
            settings[w.LAUNCHER]["AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES"] = "-1440"
            target = {"services": {n: {"environment": settings[n]} for n in w.SERVICES}}
            job.docker.return_value = "exited"
            job.command.return_value = "200"
            with patch.object(w, "allocation_guard", return_value=nullcontext(lambda: None)), \
                    patch.object(w, "query", side_effect=["", "clean"]), \
                    patch.object(w, "check_policy"), patch.object(w, "protected", return_value={A, B}), \
                    patch.object(w, "backup", side_effect=RuntimeError if fail else None), \
                    patch.object(w, "stage", side_effect=lambda op, site, n, *a: states.append(n)), \
                    patch.object(w.checks, "worker_check"), patch.object(w.deploy, "checked_output"):
                with self.assertRaises(RuntimeError) if fail else nullcontext():
                    w.activate(job, op, Path("."), live, target, access, lambda: None)
            self.assertEqual(states, [] if fail else list(w.SERVICES))
            starts = [c.args[1] for c in job.docker.call_args_list if c.args[0] == "start"]
            self.assertEqual(starts, [w.WORKER, w.GATE] if fail else [])

    def test_granter_only_stages_gate_without_worker_drain_or_launcher_restart(self):
        job, op, verify = MagicMock(), MagicMock(), MagicMock()
        job.command.return_value = "200"
        live = {n: {"Id": n, "Image": n, "NetworkSettings": {"Networks": {}}} for n in w.SERVICES}
        op.require_healthy.side_effect = lambda name: [live[name]]
        settings = environments(A, B)
        target = {"services": {n: {"environment": settings[n]} for n in w.SERVICES}}
        access = w.compare(environments(A), settings, False)
        with patch.object(w, "allocation_guard", return_value=nullcontext(lambda: None)), \
                patch.object(w, "query") as query, patch.object(w, "backup") as backup, \
                patch.object(w, "stage") as stage, patch.object(w, "check_policy") as policy:
            w.activate(job, op, Path("."), live, target, access, verify)
        job.recheck.assert_called_once()
        verify.assert_called()
        stage.assert_called_once_with(op, Path("."), w.GATE, live[w.GATE], settings[w.GATE])
        job.docker.assert_not_called()
        query.assert_not_called()
        backup.assert_not_called()
        policy.assert_called_once_with(job, target, queued=False)
        self.assertEqual({c.args[0] for c in op.require_healthy.call_args_list}, {w.LAUNCHER, w.WORKER})

    def test_omitted_granter_must_be_absent_before_gate_start(self):
        original = {"Id": "old", "Image": "gate", "NetworkSettings": {"Networks": {}}}
        created = dict(original, Id="new", State={"Status": "created"},
                       Config={"Env": [w.GRANTERS + "=" + B]})
        op = MagicMock()
        op.inspect_service.side_effect = [[original], [created]]
        with self.assertRaises(w.Refusal):
            w.stage(op, Path("."), w.GATE, original, {})
        op.docker.assert_not_called()

    def test_stage_restores_public_files_before_start(self):
        original = {"Id": "old", "Image": "gate", "NetworkSettings": {"Networks": {"vault": {}}}}
        created = dict(original, Id="new", State={"Status": "created"}, Config={"Env": []})
        op = MagicMock()
        op.inspect_service.side_effect = [[original], [created]]
        op.require_healthy.return_value = [created]
        with tempfile.TemporaryDirectory() as tmp, patch.object(w, "verify_relay"):
            w.stage(op, Path(tmp), w.GATE, original, {})
        self.assertEqual([call.args[0] for call in op.docker.call_args_list], ["cp", "start"])
        self.assertIn("--no-deps", op.compose_run.call_args.args)
        self.assertIn("--no-build", op.compose_run.call_args.args)


if __name__ == "__main__":
    unittest.main()
