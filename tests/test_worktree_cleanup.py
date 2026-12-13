"""Cleanup of per-conversation checkouts and interrupted staging directories."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
import conversation_delete as deletion
import dispatch_workspace as workspace
import routing


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True)


class WorktreeCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, ANTIGRAVITY_SCRATCH_DIR=str(self.root / "scratch"),
                         CODEX_HOME=str(self.root / "codex"), DSH_HOME=str(self.root / "dsh"),
                         GIT_CONFIG_COUNT="0")
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "source"
        self.repo.mkdir()
        (self.repo / "readme").write_text("base", encoding="utf-8")
        git(self.repo, "init", "-q")
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        self.worktrees = workspace.worktrees_root()
        self.worktrees.mkdir(parents=True, exist_ok=True)

    def checkout(self, name="checkout"):
        target = self.worktrees / name
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(target), "HEAD"],
                       capture_output=True, text=True, check=True)
        return target

    def age(self, path, seconds):
        stamp = 1_000_000 + seconds
        os.utime(path, (stamp, stamp))

    def test_clean_checkout_is_removed_and_a_dirty_one_is_kept(self):
        clean = self.checkout("clean")
        dirty = self.checkout("dirty")
        (dirty / "readme").write_text("worker edit", encoding="utf-8")
        self.assertTrue(workspace.remove_checkout(clean)["removed"])
        self.assertFalse(clean.exists())
        result = workspace.remove_checkout(dirty)
        self.assertEqual(result["reason"], "dirty")
        self.assertTrue(dirty.exists())

    def test_paths_outside_the_worktree_root_are_never_removed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x", encoding="utf-8")
        self.assertEqual(workspace.remove_checkout(outside)["reason"], "outside")
        self.assertTrue(outside.exists())
        nested = self.worktrees / "checkout" / "nested"
        nested.mkdir(parents=True)
        self.assertEqual(workspace.remove_checkout(nested)["reason"], "outside")

    def test_sweep_removes_old_clean_and_leftovers_but_keeps_dirty_young_and_busy(self):
        old = self.checkout("old")
        dirty = self.checkout("dirty")
        (dirty / "readme").write_text("edit", encoding="utf-8")
        young = self.checkout("young")
        busy = self.checkout("busy")
        leftover = self.worktrees / "tmpstale"
        leftover.mkdir()
        (leftover / "junk").write_text("x", encoding="utf-8")
        for path in (old, dirty, busy, leftover):
            self.age(path, 0)
        result = workspace.sweep_checkouts(ttl_days=1, in_use=[busy], leftover_hours=1)
        removed = {Path(item["path"]).name for item in result["removed"]}
        skipped = {Path(item["path"]).name: item["reason"] for item in result["skipped"]}
        self.assertEqual(removed, {"old", "tmpstale"})
        self.assertFalse(old.exists())
        self.assertFalse(leftover.exists())
        self.assertTrue(dirty.exists())
        self.assertTrue(young.exists())
        self.assertEqual(skipped.get("dirty"), "dirty")
        self.assertEqual(skipped.get("young"), "young")
        self.assertEqual(skipped.get("busy"), "in_use")

    def test_sweep_dry_run_changes_nothing(self):
        old = self.checkout("old")
        self.age(old, 0)
        result = workspace.sweep_checkouts(ttl_days=1, dry_run=True)
        self.assertTrue(old.exists())
        self.assertTrue(result["removed"])

    def test_plan_target_prefers_the_recorded_checkout_and_rejects_outsiders(self):
        target = self.checkout("recorded")
        self.assertEqual(workspace.plan_target({"workspace_plan": {"target": str(target)}}), target)
        self.assertEqual(workspace.plan_target({"workdir": str(target / "sub")}), target)
        self.assertIsNone(workspace.plan_target({"workdir": str(self.root / "elsewhere")}))
        self.assertIsNone(workspace.plan_target({}))

    def test_release_skips_a_conversation_that_still_has_tasks(self):
        target = self.checkout("chat-checkout")
        with routing.connection(True) as db:
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,created,updated,trace)
                          VALUES('one','chat','p','','read-only','low','','completed',1,1,?)""",
                       (json.dumps({"workspace_plan": {"target": str(target)}}),))
            db.execute("""INSERT INTO jobs(id,conversation,prompt,cwd,mode,effort,resume,status,created,updated,trace)
                          VALUES('two','chat','p','','read-only','low','','completed',1,1,'{}')""")
        self.assertEqual(deletion._release_workspaces({"chat": {target}}), [])
        self.assertTrue(target.exists())
        with routing.connection(True) as db:
            db.execute("DELETE FROM jobs WHERE id IN ('one','two')")
        results = deletion._release_workspaces({"chat": {target}})
        self.assertTrue(results and results[0]["removed"])
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
