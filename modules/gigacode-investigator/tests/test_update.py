"""Exercise an installed package and slash command outside the source checkout."""

import argparse
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from test_acceptance import ROOT, call

sys.path.insert(0, str(ROOT))
import update


class Update(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.commands = self.home / ".gigacode/commands"
        self.command = self.commands / "investigate.md"
        self.bin = self.home / "old agent's bin" / "investigate"
        self.cases = self.home / "cases"
        self.env = dict(
            os.environ, HOME=str(self.home), PYTHON=sys.executable, INVESTIGATE_HOME=str(self.cases)
        )
        for key in ("GIGACODE_HOME", "QWEN_HOME", "INVESTIGATE_COMMANDS_DIR"):
            self.env.pop(key, None)
        self.invoke(
            "install.sh", "--bin-dir", str(self.bin.parent), "--commands-dir", str(self.commands)
        )
        # Simulate an old release with a different program and a different command.
        with zipfile.ZipFile(self.bin, "a") as z:
            z.writestr("investigator/old.py", "old = True")
        self.command.write_text(self.command.read_text() + "\nold instruction\n")
        self.before = self.files()

    def invoke(self, executable, *args, code=0):
        result = call([str(ROOT / executable), *args], env=self.env, cwd=self.home)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def files(self):
        return self.bin.read_bytes(), self.command.read_bytes()

    def test_upgrade_existing_command_and_program_preserves_profile(self):
        protected = [
            self.cases / "case1/experience.json",
            self.cases / "case1/state.sqlite",
            self.home / ".gigacode/settings.json",
            self.home / ".config/gigacode-investigator/config.json",
        ]
        for path in protected:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("keep")
        other = self.home / ".local/bin/investigate"
        other.parent.mkdir(parents=True)
        other.write_text("not ours")
        other.chmod(0o755)
        self.env["PATH"] = str(other.parent) + os.pathsep + self.env["PATH"]
        output = self.invoke("update.sh", "--check", code=1)
        self.assertIn(str(self.bin), output)
        self.assertEqual(self.files(), self.before)
        self.assertFalse(list(self.bin.parent.glob("investigate-backup-*")))
        output = self.invoke("update.sh")
        self.assertIn("Обновлено и проверено", output)
        self.assertIn("В PATH другая копия", output)
        self.assertNotIn("old instruction", self.command.read_text())
        self.assertEqual(update.linked_binary(self.command), self.bin)
        self.assertEqual(other.read_text(), "not ours")
        self.assertTrue(all(p.read_text() == "keep" for p in protected))
        self.invoke("update.sh", "--check")
        stamps = [p.stat().st_ino for p in (self.bin, self.command)]
        self.assertIn("Уже актуально", self.invoke("update.sh"))
        self.assertEqual(stamps, [p.stat().st_ino for p in (self.bin, self.command)])
        (backup,) = self.bin.parent.glob("investigate-backup-*")
        self.assertEqual(
            self.before,
            ((backup / "investigate").read_bytes(), (backup / "investigate.md").read_bytes()),
        )

    def test_smoke_runs_in_harness_after_upgrade(self):
        cli = self.home / "test-cli"
        shutil.copyfile(ROOT / "tests/scenario_cli.py", cli)
        cli.chmod(0o755)
        self.env.update(
            INVESTIGATE_CLI=str(cli), INVESTIGATE_CONFIG=str(self.home / "missing.json")
        )
        self.env.pop("INVESTIGATE_MCP_SETTINGS", None)
        output = self.invoke("update.sh", "--smoke")
        self.assertIn("Smoke: OK", output)
        self.assertIn(str(self.home), output)
        cli.unlink()
        self.assertIn("Обновление сохранено", self.invoke("update.sh", "--smoke", code=3))
        self.invoke("update.sh", "--check")

    def test_ambiguous_and_foreign_commands(self):
        other = self.home / ".qwen/commands/investigate.md"
        other.parent.mkdir(parents=True)
        other.write_text("custom command")
        self.assertIn("--commands-dir", self.invoke("update.sh", code=2))
        self.assertIn(
            "Чужая", self.invoke("update.sh", "--commands-dir", str(other.parent), code=2)
        )
        self.assertEqual(self.files(), self.before)
        self.invoke("update.sh", "--commands-dir", str(self.commands))
        self.assertEqual(other.read_text(), "custom command")

    def test_running_fact_check_blocks_binary_replacement(self):
        lock = self.cases / ".verifications/verify-f0ad1357fabc/coordinator.lock"
        lock.parent.mkdir(parents=True)
        with lock.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertIn("verify-f0ad1357fabc", self.invoke("update.sh", code=2))
            self.assertEqual(self.files(), self.before)

    def test_project_command_and_busy_case(self):
        folder = self.home / "harness"
        target = folder / ".gigacode/commands/investigate.md"
        target.parent.mkdir(parents=True)
        self.command.rename(target)
        lock = self.cases / "active/coordinator.lock"
        lock.parent.mkdir(parents=True)
        with lock.open("w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = call([str(ROOT / "update.sh")], env=self.env, cwd=folder)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Идёт расследование active", result.stderr)
            self.assertEqual((self.bin.read_bytes(), target.read_bytes()), self.before)
        result = call([str(ROOT / "update.sh")], env=self.env, cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("old instruction", target.read_text())

    def test_missing_command_requires_explicit_cli_only(self):
        self.command.unlink()
        self.assertIn("--cli-only", self.invoke("update.sh", code=2))
        self.assertEqual(self.bin.read_bytes(), self.before[0])
        self.invoke("update.sh", "--cli-only", "--bin-dir", str(self.bin.parent))
        self.assertFalse(self.command.exists())
        self.assertNotEqual(self.bin.read_bytes(), self.before[0])

    def test_unknown_program_is_untouched(self):
        self.bin.write_bytes(b"not an investigator")
        self.invoke("update.sh", code=2)
        self.assertEqual(self.bin.read_bytes(), b"not an investigator")
        self.assertEqual(self.command.read_bytes(), self.before[1])

    def test_failed_post_update_check_rolls_back_both_files(self):
        # Older installs only had /investigate. Rollback must remove newly added commands.
        for path in self.commands.glob("*.md"):
            if path != self.command:
                path.unlink()
        args = argparse.Namespace(
            commands_dir=self.commands, bin_dir=None, cli_only=False, check=False, smoke=False
        )
        with (
            patch.dict(os.environ, self.env),
            patch.object(update, "verify", side_effect=subprocess.CalledProcessError(1, "verify")),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                update.update(args)
        self.assertEqual(list(self.commands.glob("*.md")), [self.command])
        self.assertEqual(self.files(), self.before)
