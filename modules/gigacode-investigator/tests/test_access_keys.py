"""Private, explicitly authenticated SSH path references. No network or user key files."""

import asyncio
import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator import access, cli
from investigator.engine import Coordinator, KeyRequired
from investigator.store import Case

URL = "ssh://git@scm.example.invalid:7999/pay/a.git"


class AccessKeys(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "cases"
        self.key = self.root / "private key ' for pay"
        self.key.write_text("test-only-value")
        self.key.chmod(0o600)
        env = patch.dict(os.environ, HOME=str(self.root), INVESTIGATE_SSH_CACHE="1")
        env.start()
        self.addCleanup(env.stop)
        self.cfg = {
            "ssh_profile": "profile-A",
            "harness": str(self.root / "harness"),
            "sources": {"scm": {"kind": "git", "url": URL, "checks": {}}},
        }
        self.c = self.new_case("first", explicit=True)

    def new_case(self, name, explicit=False):
        case = Case(self.home / name, create=True)
        self.addCleanup(case.db.close)
        case.put("config", self.cfg)
        case.put("epoch", 1)
        if explicit:
            case.ssh_key = str(self.key)
        return case

    def remember(self):
        access.record_key(self.c, URL, self.c.ssh_key, True)
        return next((self.root / ".cases-ssh").glob("*.json"))

    def test_scoped_reuse_preserves_privacy(self):
        file = self.remember()
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(file.parent.stat().st_mode), 0o700)
        self.assertNotIn(self.key.read_text(), file.read_text())
        self.assertNotIn("scm.example.invalid", file.read_text())
        other = self.new_case("other")
        self.assertEqual(access.transport_key(other, URL.replace("a.git", "b.git")), str(self.key))
        self.assertIsNone(other.ssh_key)
        self.assertNotIn(str(self.key), " ".join(other.db.iterdump()))
        for url in (
            URL.replace("scm.", "other."),
            URL.replace("7999", "22"),
            URL.replace("git@", ""),
            "https://scm.example.invalid/pay/a.git",
        ):
            self.assertIsNone(access.transport_key(other, url))
        for change in ({"ssh_profile": "profile-B"}, {"harness": "/another"}, {"ssh_cache": False}):
            other.put("config", dict(self.cfg, **change))
            self.assertIsNone(access.transport_key(other, URL))

    def test_file_replaced_or_untrusted_cache(self):
        other = self.new_case("other")
        file = self.remember()
        file.chmod(0o644)
        self.assertIsNone(access.transport_key(other, URL))
        file.chmod(0o600)
        replacement = self.root / "other key"
        replacement.write_text("other")
        replacement.replace(self.key)
        self.assertIsNone(access.transport_key(other, URL))
        self.remember()
        self.key.unlink()
        self.assertIsNone(access.transport_key(other, URL))
        file.unlink()
        file.symlink_to(self.root / "missing")
        self.assertIsNone(access.transport_key(other, URL))

    def test_off_and_forget(self):
        other = self.new_case("other")
        with patch.dict(os.environ, INVESTIGATE_SSH_CACHE="0"):
            access.record_key(self.c, URL, self.c.ssh_key, True)
        self.assertIsNone(access.transport_key(other, URL))
        self.remember()
        with patch.dict(os.environ, INVESTIGATE_SSH_CACHE="0"):
            self.assertIsNone(access.transport_key(other, URL))
            self.assertEqual(access.transport_key(self.c, URL), str(self.key))
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with (
            patch.object(sys, "argv", ["investigate", "--home", str(self.home), "forget-ssh"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)
        self.assertIsNone(access.transport_key(other, URL))
        self.assertTrue(self.key.is_file())

    def test_failed_auth_does_not_save_or_evict_another_explicit_key(self):
        access.record_key(self.c, URL, self.c.ssh_key, False)
        other = self.new_case("other")
        self.assertIsNone(access.transport_key(other, URL))
        self.remember()
        rejected = str(self.root / "other key")
        other.ssh_key = rejected
        self.assertEqual(access.transport_key(other, URL), rejected)
        access.record_key(other, URL, rejected, False)
        other.ssh_key = None
        self.assertEqual(access.transport_key(other, URL), str(self.key))
        access.record_key(other, URL, str(self.key), False)
        self.assertIsNone(access.transport_key(other, URL))

    def test_doctor_remembers_only_after_ssh_success(self):
        other = self.new_case("other")
        with (
            patch.object(cli, "probe", return_value=(True, "ok")) as probe,
            patch.object(cli, "cli_info", return_value={"available": True}),
            patch.object(cli, "_solver_status"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            cli.doctor(self.cfg, False, self.c.ssh_key, self.home)
            self.assertEqual(access.transport_key(other, URL), str(self.key))
            probe.return_value = (False, "Permission denied (publickey)")
            cli.doctor(self.cfg, False, None, self.home)
            self.assertEqual(probe.call_args.args[0]["ssh_key"], str(self.key))
            self.assertIsNone(access.transport_key(other, URL))

    def test_checkout_reuses_then_forgets_rejected_key(self):
        def setup(case, error=""):
            co = Coordinator(case)
            co.catalog["scm"] = {}
            co.action = AsyncMock(
                return_value={
                    "code": int(bool(error)),
                    "version": "a" * 40,
                    "id": "E1",
                    "error": error,
                }
            )
            return co

        first = setup(self.c)
        asyncio.run(first.checkout("scm"))
        second = setup(self.new_case("next"))
        asyncio.run(second.checkout("scm"))
        self.assertEqual(second.action.call_args.kwargs["transport"]["ssh_key"], str(self.key))
        self.assertIsNone(second.c.ssh_key)
        outage = setup(self.new_case("outage"), "connection timed out")
        with self.assertRaises(ValueError):
            asyncio.run(outage.checkout("scm"))
        rejected = setup(self.new_case("revoked"), "Permission denied (publickey)")
        with self.assertRaises(KeyRequired):
            asyncio.run(rejected.checkout("scm"))
        rejected.action.assert_awaited_once()
        last = setup(self.new_case("after"))
        with self.assertRaises(KeyRequired):
            asyncio.run(last.checkout("scm"))
        last.action.assert_not_awaited()
