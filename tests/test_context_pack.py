"""Context pack: a cheap repository map for a fresh dispatch prompt."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
import context_pack


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True)


class ContextPackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def repo(self):
        path = self.root / "demo"
        path.mkdir()
        (path / "app.py").write_text("SECRET-CONTENT = 1\n", encoding="utf-8")
        (path / "readme.md").write_text("# demo\n", encoding="utf-8")
        git(path, "init", "-q")
        git(path, "checkout", "-q", "-b", "feature")
        git(path, "add", ".")
        git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
        return path

    def test_git_repo_pack_has_metadata_but_no_file_contents(self):
        path = self.repo()
        pack = context_pack.build(path)
        self.assertTrue(pack.startswith(context_pack.HEADER))
        self.assertIn("仓库：demo", pack)
        self.assertIn("分支：feature", pack)
        self.assertIn("最近提交：", pack)
        self.assertIn("受版本控制文件：2 个", pack)
        self.assertIn(".py×1", pack)
        self.assertIn("未提交改动：0 个文件", pack)
        self.assertNotIn("SECRET-CONTENT", pack)
        (path / "app.py").write_text("changed\n", encoding="utf-8")
        self.assertIn("未提交改动：1 个文件（如 app.py）", context_pack.build(path))

    def test_non_git_directory_lists_top_level_entries(self):
        path = self.root / "plain"
        path.mkdir()
        (path / "notes.txt").write_text("x", encoding="utf-8")
        (path / "src").mkdir()
        pack = context_pack.build(path)
        self.assertIn("非 Git 仓库", pack)
        self.assertIn("notes.txt", pack)
        self.assertIn("src/", pack)

    def test_pack_respects_the_character_limit(self):
        path = self.repo()
        pack = context_pack.build(path, max_chars=200)
        self.assertLessEqual(len(pack), 200)
        self.assertTrue(pack.startswith(context_pack.HEADER))

    def test_fresh_prompts_get_the_pack_and_continuations_do_not(self):
        path = self.repo()
        prompt, size = context_pack.prompt_with_pack("implement X", path)
        self.assertGreater(size, 0)
        self.assertTrue(prompt.startswith(context_pack.HEADER))
        self.assertIn("implement X", prompt)
        for flags in ({"resume": True}, {"continuation": True}):
            prompt, size = context_pack.prompt_with_pack("implement X", path, **flags)
            self.assertEqual((prompt, size), ("implement X", 0))

    def test_the_pack_can_be_disabled(self):
        path = self.repo()
        with patch.dict(os.environ, ANTIGRAVITY_MONITOR_CONTEXT_PACK="0"):
            prompt, size = context_pack.prompt_with_pack("implement X", path)
            self.assertFalse(context_pack.enabled())
        self.assertEqual((prompt, size), ("implement X", 0))

    def test_missing_or_invalid_directory_is_silent(self):
        self.assertEqual(context_pack.build(self.root / "missing"), "")
        self.assertEqual(context_pack.prompt_with_pack("p", self.root / "missing"), ("p", 0))


if __name__ == "__main__":
    unittest.main()
