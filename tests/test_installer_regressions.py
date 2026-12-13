import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv

import install
from plugin import dsh_groups, updates


class InstallerRegressions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.target = self.base / "plugin"
        self.target.mkdir()
        self.manifest = self.target / "plugin.json"
        self.manifest.write_text(json.dumps({"name": install.PLUGIN_NAME, "version": "2.2.3"}))
        self.config = self.target / "mcp_config.json"
        self.history = self.base / "history"
        self.terminal_dsh = self.base / "terminal-dsh"
        env = patch.dict(os.environ, CODEX_HOME=str(self.history), DSH_HOME=str(self.terminal_dsh))
        env.start()
        self.addCleanup(env.stop)
        self.args = argparse.Namespace(target_dir=self.target, python=None, force=True, update_from=None)

    def test_upgrade_configures_only_monitor_sidecar_and_preserves_explicit_choices(self):
        target = self.base / "config/plugins" / install.PLUGIN_NAME
        target.mkdir(parents=True)
        host = target.parent.parent / "config.json"
        key = target.name + "/followup"
        previous = {"other": [1,2], "plugins": {"second": {"enabled": True}},
                    "sidecars": {"other-plugin/report": {"enabled": False}, key: {"projectId": "keep"}}}
        host.write_text(json.dumps(previous))
        with patch.object(install, "DEFAULT_TARGET", target):
            install.configure_followup_sidecar(target, "timer")
            self.assertEqual(json.loads(host.read_bytes()), previous)
            install.configure_followup_sidecar(target, "auto")
            previous["sidecars"][key]["enabled"] = True
            self.assertEqual(json.loads(host.read_bytes()), previous)
            previous["sidecars"][key]["enabled"] = False
            host.write_text(json.dumps(previous))
            install.configure_followup_sidecar(target, "auto")
            self.assertEqual(json.loads(host.read_bytes()), previous)

    def test_app_upgrade_keeps_monitor_name_and_explicit_timer(self):
        target = self.base / "config/plugins" / install.PLUGIN_NAME
        target.mkdir(parents=True)
        manifest = {"name": install.PLUGIN_NAME, "version": "2.4.6"}
        (target / "plugin.json").write_text(json.dumps(manifest))
        unrelated = {"command": "other", "disabled": True}
        original = {"args": ["${PLUGIN_ROOT}/server.py", "--enable-http"], "timeout": 82,
                    "env": {"ANTIGRAVITY_MONITOR_FOLLOWUP_MODE": "timer"}}
        config = target / "mcp_config.json"
        config.write_text(json.dumps({"mcpServers": {"monitor": original, "extra": unrelated}}))
        self.args.target_dir = target
        info = {"python": {"path": sys.executable}, "standalone_skill_conflict": False}
        before = updates.MonitorUpdates(target)
        with patch.object(install, "DEFAULT_TARGET", target), patch.object(install, "doctor", return_value=info):
            install.install(self.args)
            saved = json.loads(config.read_bytes())
            self.assertTrue(before.local_state()["reload_required"])
            name = install.monitor_connection(saved)
            self.assertEqual(name, "monitor")
            self.assertEqual(set(saved["mcpServers"]), {name, "extra"})
            self.assertEqual(saved["mcpServers"]["extra"], unrelated)
            entry = saved["mcpServers"][name]
            self.assertEqual(entry["env"], original["env"])
            self.assertEqual(entry["timeout"], 82)
            self.assertEqual(entry["args"], original["args"])
            self.assertFalse((target.parent.parent / "config.json").exists())
            preview = json.loads(config.read_bytes())
            preview_entry = preview["mcpServers"].pop(name)
            preview_entry["args"].append("--monitor-connection=v2_5_0")
            preview["mcpServers"]["v2_5_0"] = preview_entry
            config.write_text(json.dumps(preview))
            install.install(self.args)
            self.assertEqual(json.loads(config.read_bytes()), saved)

    def test_clean_and_legacy_skill_installs_use_identical_monitor_workflow(self):
        target = self.base / ".gemini/config/plugins" / install.PLUGIN_NAME
        self.args.target_dir = target
        self.args.followup_mode = "timer"
        legacy = self.base / ".gemini/config/skills/codex-worker/SKILL.md"
        current = target / "skills/monitor-dispatch/SKILL.md"
        alias = target / "skills/codex-worker/SKILL.md"
        with (patch.object(install, "DEFAULT_TARGET", target), patch.object(Path, "home", return_value=self.base),
              patch.object(install, "discover_python", return_value={"path": sys.executable}),
              patch.object(install, "executor_report", return_value={"codex": {"path": None}, "dsh": {"path": None}})):
            self.assertFalse(install.install(self.args)["standalone_skill_conflict"])
            workflow = current.read_bytes()
            rules = (target / "rules/AGENTS.md").read_bytes()
            self.assertIn(b"../monitor-dispatch/SKILL.md", alias.read_bytes())
            self.assertIn(b"monitor-dispatch", rules)
            for feature in ("antigravity-codex-monitor_monitor", "continue_monitor_dispatch", "event", "timer",
                            "low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
                self.assertIn(feature.encode(), workflow)
            legacy.parent.mkdir(parents=True)
            original = b"---\nname: codex-worker\n---\nOld personal rule. Use only low or medium."
            legacy.write_bytes(original)
            self.assertTrue(install.install(self.args)["standalone_skill_conflict"])
            self.assertFalse(alias.exists())
            self.assertNotIn("skills/codex-worker/SKILL.md", json.loads((target / install.PACKAGE_FILES).read_bytes()))
            self.assertEqual(current.read_bytes(), workflow)
            self.assertEqual((target / "rules/AGENTS.md").read_bytes(), rules)
            self.assertEqual(legacy.read_bytes(), original)

    def test_upgrade_preserves_nested_interpreter_and_rolls_back_on_failure(self):
        nested = self.target / ".venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=True, symlinks=os.name != "nt").create(nested)
        python = nested / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.config.write_text(json.dumps({"mcpServers": {"monitor": {"command": str(python)}}}))
        before = self.manifest.read_bytes()
        self.args.update_from = "2.2.3"
        info = {"python": {"path": str(python)}, "standalone_skill_conflict": False}
        with patch.object(install, "doctor", return_value=info):
            with patch.object(install, "verify", side_effect=RuntimeError("MCP verification failed")):
                with self.assertRaisesRegex(RuntimeError, "MCP verification failed"):
                    install.install(self.args)
            self.assertEqual(self.manifest.read_bytes(), before)
            self.assertTrue(python.is_file())
            self.assertFalse((self.target / "server.py").exists())
            self.args.update_from = None
            installed = install.install(self.args)
        self.assertEqual(installed["python"]["path"], str(python))
        prefix = subprocess.check_output([python, "-c", "import sys; print(sys.prefix)"], text=True).strip()
        self.assertEqual(Path(prefix).resolve(), nested)

    def test_registration_and_uninstall_use_configured_relative_dsh_home(self):
        configured_home = self.target / "user-data" / "dsh"
        profiles = []
        for home in (self.terminal_dsh, configured_home):
            patch_file = home / "profiles/desktop/cordis.patch.yml"
            patch_file.parent.mkdir(parents=True)
            patch_file.write_bytes(b"---\n[] # user's profile\n")
            profiles.append(patch_file)
        before = profiles[0].read_bytes()
        entry = {"env": {"DSH_HOME": "user-data/dsh"}}
        self.config.write_text(json.dumps({"mcpServers": {"monitor": entry}}))
        info = {"python": {"path": sys.executable}, "standalone_skill_conflict": False}
        with patch.object(install, "DEFAULT_TARGET", self.target), patch.object(install, "doctor", return_value=info):
            # Desktop workspace registration ships with the DSH plugin package.
            # The installer only removes its legacy managed section, so neither
            # profile's explicit content changes during install.
            self.assertFalse(install.install(self.args)["dsh_desktop_groups"])
            self.assertEqual(profiles[0].read_bytes(), before)
            self.assertEqual(profiles[1].read_bytes(), before)
            self.assertEqual(install.uninstall(self.args)["preserved_data"], [str(configured_home)])
        for profile in profiles:
            self.assertEqual(profile.read_bytes(), before)

    def test_running_jobs_block_uninstall_with_external_or_nested_history(self):
        for home in (self.history, self.target / "history"):
            with self.subTest(home=home):
                home.mkdir()
                entry = {"env": {"CODEX_HOME": str(home)}}
                self.config.write_text(json.dumps({"mcpServers": {"monitor": entry}}))
                with sqlite3.connect(home / "antigravity-monitor.sqlite") as db:
                    db.execute("CREATE TABLE jobs (updated INTEGER, trace TEXT, status TEXT)")
                    db.execute("INSERT INTO jobs VALUES (0, ?, 'running')", (json.dumps({"worker": os.getpid()}),))
                db.close()
                with self.assertRaises(updates.TasksRunning):
                    install.uninstall(self.args)
                self.assertTrue(self.manifest.is_file())

    def test_patch_lists_preserve_entries_comments_encoding_and_document_markers(self):
        overlay = self.terminal_dsh / "profiles/desktop/cordis.patch.yml"
        overlay.parent.mkdir(parents=True)
        for source in ("---\n[] # no overrides\n...\n", "--- [{id: first}, {id: other}] # keep\n",
                       "---\n&items [\n  {id: user}, # note\n]\n",
                       "# local\r\n---\r\n  - id: example\r\n... # end\r\n",
                       "---\n- value: |+\n    no final newline"):
            with self.subTest(source=source):
                overlay.write_bytes(source.encode("utf-8-sig"))
                dsh_groups.configure_desktop(self.target)
                installed = overlay.read_bytes()
                self.assertEqual(installed.count(b"workspaceModule"), 1)
                if "[" in source:
                    self.assertIn(b"[ # BEGIN antigravity-codex-monitor", installed)
                if "..." in source:
                    self.assertLess(installed.index(b"workspaceModule"), installed.index(b"..."))
                dsh_groups.configure_desktop(self.target)
                self.assertEqual(overlay.read_bytes(), installed)
                dsh_groups.configure_desktop(self.target, enable=False)
                self.assertEqual(overlay.read_bytes(), source.encode("utf-8-sig"))
        overlay.write_bytes(b"settings: {user: value}\n")
        with self.assertRaisesRegex(ValueError, "cordis.patch.yml"):
            dsh_groups.configure_desktop(self.target)
        self.assertEqual(overlay.read_bytes(), b"settings: {user: value}\n")
