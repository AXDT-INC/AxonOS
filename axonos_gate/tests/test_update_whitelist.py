"""Offline tests for the host-only wallet updater."""
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import update_whitelist as w

A, B = ("0x" + digit * 40 for digit in "12")


def environments(addresses):
    return {n: {w.LIST: addresses, w.BASE: A if n != w.LAUNCHER else "",
                "X_CAPI_CONSENT_POLICY_EPOCH": "2"} for n in w.SERVICES}


class Policy(unittest.TestCase):
    def test_wallet_only(self):
        old = environments(A)
        new = environments(A + ", " + B)
        self.assertEqual(w.compare(old, new, False), ({A}, {A, B}))
        self.assertEqual(w.compare(old, deepcopy(old), False), ({A}, {A}))
        self.assertEqual(w.compare(new, environments(B + "," + A), False), ({A, B}, {A, B}))

    def test_explicit_removal(self):
        old, new = environments(A + "," + B), environments(B)
        with self.assertRaises(w.Refusal):
            w.compare(old, new, False)
        self.assertEqual(w.compare(old, new, True), ({A, B}, {B}))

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


class Lifecycle(unittest.TestCase):
    def test_cutover_order_and_early_recovery(self):
        for fail in (False, True):
            job, op = MagicMock(), MagicMock()
            states = []
            live = {n: {"Id": n} for n in w.SERVICES}
            settings = environments(A + "," + B)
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
                    w.activate(job, op, Path("."), live, target, {A, B}, lambda: None)
            self.assertEqual(states, [] if fail else list(w.SERVICES))
            starts = [c.args[1] for c in job.docker.call_args_list if c.args[0] == "start"]
            self.assertEqual(starts, [w.WORKER, w.GATE] if fail else [])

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
