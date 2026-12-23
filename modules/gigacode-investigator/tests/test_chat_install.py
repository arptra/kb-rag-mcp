"""Install chat hooks only in disposable projects and exercise upgrade rollback."""

import argparse
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chat_install
import install
import update

ROOT = Path(__file__).resolve().parents[1]
HOOKS = {
    "UserPromptSubmit": "gigacode-investigator-chat",
    "PreToolUse": "gigacode-investigator-chat-tools",
    "Stop": "gigacode-investigator-chat-stop",
}


class ProjectChat(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.project = self.root / "проект банка's apps"
        self.project.mkdir()
        self.home = self.root / "home"
        self.profile = self.home / ".gigacode/settings.json"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text('{"disableAllHooks":true,"note":"user profile"}')
        self.original = self.profile.read_bytes()
        self.binary = self.root / "test agent's bin" / "investigate"
        self.commands = self.project / ".gigacode/commands"
        self.path = self.commands.parent / "settings.json"
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GIGACODE_", "QWEN_", "INVESTIGATE_", "KB_GIGACODE_"))
        }
        self.env.update(
            HOME=str(self.home),
            PYTHON=sys.executable,
            INVESTIGATE_HOME=str(self.home / "cases"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.addCleanup(self.check_user_profile)

    def check_user_profile(self):
        self.assertEqual(self.profile.read_bytes(), self.original)

    def invoke(self, script, *args, code=0):
        proc = subprocess.run(
            [str(ROOT / script), "--bin-dir", str(self.binary.parent), *map(str, args)],
            cwd=self.project,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stdout + proc.stderr

    def write_settings(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False))

    def assert_hooks(self):
        groups = json.loads(self.path.read_text())["hooks"]
        for event, name in HOOKS.items():
            items = [g for g in groups[event] if any(h.get("name") == name for h in g["hooks"])]
            self.assertEqual(len(items), 1, event)
            self.assertEqual(set(items[0]), {"hooks"})
            self.assertEqual(len(items[0]["hooks"]), 1)
            item = items[0]["hooks"][0]
            self.assertEqual(item["type"], "command")
            self.assertEqual(item["timeout"], 15000)
            self.assertEqual(
                shlex.split(item["command"]),
                [str(self.binary), "chat-hook", "--project", str(self.project)],
            )
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_project_hooks_keep_other_hooks_and_mcp_and_are_idempotent(self):
        config = {
            "mcpServers": {"audit": {"command": "local", "env": {"AUTH": "PRIVATE"}}},
            "hooks": {
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "existing"}]}],
                "PreToolUse": [
                    {"matcher": "read_file", "hooks": [{"type": "command", "command": "old"}]}
                ],
                "Stop": [{"hooks": [{"type": "http", "url": "https://example.invalid"}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": "start"}]}],
            },
        }
        self.write_settings(config)
        self.env["INVESTIGATE_COMMANDS_DIR"] = str(self.home / "elsewhere")
        self.invoke("install.sh", "--chat-project", ".")
        self.assert_hooks()
        data = json.loads(self.path.read_text())
        self.assertEqual(data["mcpServers"], config["mcpServers"])
        for event, groups in config["hooks"].items():
            self.assertEqual(data["hooks"][event][0], groups[0])
        self.assertEqual(update.linked_binary(self.commands / "investigate.md"), self.binary)
        self.assertFalse((self.home / "elsewhere").exists())
        before = self.path.stat().st_ino
        self.invoke("install.sh", "--chat-project", self.project)
        self.invoke("update.sh", "--chat-project", self.project, "--check")
        self.assertEqual(self.path.stat().st_ino, before)
        self.assert_hooks()

    def test_update_can_connect_existing_cli_and_check_does_not_write(self):
        self.invoke("install.sh", "--cli-only")
        self.invoke("update.sh", "--chat-project", self.project, "--check", code=1)
        self.assertFalse(self.path.parent.exists())
        self.invoke("update.sh", "--chat-project", self.project)
        self.assert_hooks()
        self.assertTrue((self.commands / "investigate-update.md").exists())
        self.invoke("update.sh", "--chat-project", self.project, "--check")

    def test_installed_command_handles_only_the_selected_chat_session(self):
        self.invoke("install.sh", "--chat-project", ".")
        for event, groups in json.loads(self.path.read_text())["hooks"].items():
            command = groups[0]["hooks"][0]["command"]
            payload = {
                "session_id": "fixture",
                "cwd": str(self.project),
                "hook_event_name": event,
                "submitted_prompt": "Добрый день",
            }
            run = subprocess.run(
                ["/bin/sh", "-c", command],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                env=dict(self.env, PYTHONPROFILEIMPORTTIME="1"),
                cwd=self.project,
                timeout=15,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout), {})
            self.assertIn("investigator.chat", run.stderr)
            for module in ("investigator.engine", "investigator.cli", "investigator.solver"):
                self.assertNotIn(module, run.stderr)
        self.assertFalse((self.home / "cases").exists())

    def test_installed_slash_check_detects_legacy_prompt_hook_and_repairs_it_on_update(self):
        self.invoke("install.sh", "--chat-project", self.project)
        old = json.loads(self.path.read_text())
        old["hooks"].pop("PreToolUse")
        old["hooks"].pop("Stop")
        hook = old["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        hook["command"] = "/old/investigate chat-hook --project /old/project"
        hook["timeout"] = 20
        self.write_settings(old)
        proc = subprocess.run(
            [
                str(self.binary),
                "slash",
                "--source",
                str(ROOT),
                "--commands-dir",
                str(self.commands),
                "investigate-update",
                "--",
                "check",
            ],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Есть отличия", proc.stdout)
        self.assertEqual(json.loads(self.path.read_text()), old)
        self.invoke("update.sh", "--commands-dir", self.commands)
        self.assert_hooks()
        self.invoke("update.sh", "--commands-dir", self.commands, "--check")
        self.assertFalse(list(self.binary.parent.glob("investigate-backup-*/settings.json")))

    def test_explicit_commands_dir_and_disabled_project(self):
        custom = self.root / "commands"
        self.invoke("install.sh", "--chat-project", ".", "--commands-dir", custom)
        self.assert_hooks()
        self.assertTrue((custom / "investigate.md").exists())
        self.assertFalse(self.commands.exists())
        value = json.loads(self.path.read_text())
        value["disableAllHooks"] = True
        self.write_settings(value)
        data = self.path.read_bytes()
        self.invoke("update.sh", "--commands-dir", custom, "--check")
        self.invoke("update.sh", "--chat-project", self.project, "--commands-dir", custom, code=2)
        self.assertEqual(self.path.read_bytes(), data)

    def test_conflicts_and_invalid_json_fail_before_writing(self):
        self.path.parent.mkdir()
        for value in (
            "not json",
            '{"hooks":{},"hooks":{}}',
            '{"disableAllHooks":true}',
            '{"hooks":{"Stop":{}}}',
            '{"hooks":{"UserPromptSubmit":[{"hooks":[{"name":"gigacode-investigator-chat","type":"command","command":"foreign"}]}]}}',
        ):
            with self.subTest(value=value):
                self.path.write_text(value)
                self.invoke("install.sh", "--chat-project", ".", code=2)
                self.assertEqual(self.path.read_text(), value)
                self.assertFalse(self.commands.exists())
                self.assertFalse(self.binary.exists())

    def test_global_command_maintains_only_an_opted_in_project(self):
        commands = self.home / ".gigacode/commands"
        self.invoke("install.sh", "--chat-project", ".", "--commands-dir", commands)
        settings = json.loads(self.path.read_text())
        settings["hooks"].pop("PreToolUse")
        self.write_settings(settings)
        self.invoke("update.sh", "--commands-dir", commands, "--check", code=1)
        self.invoke("update.sh", "--commands-dir", commands)
        self.assert_hooks()
        self.path.unlink()
        self.invoke("update.sh", "--commands-dir", commands, "--check")
        self.assertFalse(self.path.exists())

    def test_individually_disabled_hook_is_not_enabled_on_upgrade(self):
        self.invoke("install.sh", "--chat-project", ".")
        settings = json.loads(self.path.read_text())
        settings["hooks"]["Stop"][0]["hooks"][0]["enabled"] = False
        self.write_settings(settings)
        self.invoke("update.sh", "--commands-dir", self.commands, "--check")
        self.invoke("update.sh", "--chat-project", ".", "--check", code=2)
        self.assertEqual(json.loads(self.path.read_text()), settings)

    def test_symlinks_expansion_and_user_profile_are_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.project, target_is_directory=True)
        for part in ("$HOME-test", "a;echo", "x`cmd`", "x\nname", "x{var}"):
            (self.root / part).mkdir()
        for target in (
            self.home,
            alias,
            self.root / "$HOME-test",
            self.root / "a;echo",
            self.root / "x`cmd`",
            self.root / "x\nname",
            self.root / "x{var}",
            self.root / "missing",
        ):
            with self.subTest(target=target):
                self.invoke("install.sh", "--chat-project", target, code=2)
        self.invoke("install.sh", "--cli-only", "--chat-project", ".", code=2)
        self.invoke("update.sh", "--cli-only", "--chat-project", ".", code=2)
        self.path.parent.mkdir()
        self.path.symlink_to(self.profile)
        self.invoke("install.sh", "--chat-project", ".", code=2)
        self.path.unlink()
        self.commands.symlink_to(self.profile.parent, target_is_directory=True)
        self.invoke("install.sh", "--chat-project", ".", code=2)
        self.assertFalse(self.binary.exists())
        self.assertFalse((self.profile.parent / "investigate.md").exists())

    def test_failed_upgrade_restores_previous_commands_and_private_settings(self):
        self.invoke("install.sh", "--commands-dir", self.commands)
        self.path.write_text('{"mcpServers":{"audit":{"env":{"KEY":"PRIVATE"}}}}\n')
        self.path.chmod(0o640)
        command = self.commands / "investigate.md"
        command.write_text(command.read_text() + "\nold version")
        before = [p.read_bytes() for p in (self.binary, command, self.path)]
        args = argparse.Namespace(
            commands_dir=None,
            bin_dir=self.binary.parent,
            cli_only=False,
            chat_project=self.project,
            check=False,
            smoke=False,
        )

        def fail(*_):
            self.assert_hooks()
            raise ValueError("post-check failed")

        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(update, "verify", side_effect=fail),
        ):
            with self.assertRaisesRegex(ValueError, "post-check"):
                update.update(args)
        self.assertEqual(before, [p.read_bytes() for p in (self.binary, command, self.path)])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertFalse(list(self.binary.parent.glob("investigate-backup-*/settings.json")))
        self.assertFalse(list(self.path.parent.glob(".hook-*")))

    def test_rollback_new_file_and_detect_concurrent_settings_change(self):
        args = argparse.Namespace(chat_project=self.project)
        backup = self.root / "backup"
        backup.mkdir()
        chat = chat_install.plan(args, self.binary, self.commands)
        with self.assertRaisesRegex(ValueError, "verify"):
            install.apply_files(
                {}, backup, verify=lambda: (_ for _ in ()).throw(ValueError("verify")), chat=chat
            )
        self.assertFalse(self.path.exists())
        self.write_settings({"changed": True})
        with self.assertRaisesRegex(ValueError, "изменились"):
            install.apply_files({}, backup, chat=chat)
        self.assertEqual(json.loads(self.path.read_text()), {"changed": True})
