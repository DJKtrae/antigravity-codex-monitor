"""Resolve the physical working directory shared by a conversation's executors."""
from monitor_language import localize
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time

import routing


def workspace_path(value):
    # Codex can persist Win32 namespace paths. cmd.exe interprets even \\?\C:\ as UNC.
    path = os.fspath(value)
    if os.name == "nt":
        # A single folder can appear under either its DOS short or long name in history.
        if "~" in path and os.path.isabs(path):
            path = os.path.realpath(path)
        if path[:8].upper() == "\\\\?\\UNC\\":
            path = "\\\\" + path[8:]
        elif re.match(r"^\\\\\?\\[A-Za-z]:\\", path):
            path = path[4:]
    return Path(path)


def physical_path(value):
    return workspace_path(workspace_path(value).resolve())


def canonical_key(path):
    return os.path.normcase(str(physical_path(path)))


def paths_overlap(first, second):
    # Path compares complete components, including drive/UNC roots and Windows case.
    a, b = physical_path(first), physical_path(second)
    return a.is_relative_to(b) or b.is_relative_to(a)


def scratch_root():
    return physical_path(os.environ.get("ANTIGRAVITY_SCRATCH_DIR") or Path.home() / ".gemini/antigravity/scratch")


def scratch_session(path, root):
    if not path:
        return False
    path = workspace_path(path)
    if path == root:
        return True
    return ((path.parent in (root / "codex-tasks", root / "dsh-tasks") and path.name.startswith("task-"))
            or (path.parent == root / "conversations" and path.name.startswith("chat-")))


def load_codex_dispatches(path):
    try:
        from dispatch_log import read
        data = read(path)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict) and row.get("direction", "ag_to_codex") == "ag_to_codex"]


def legacy_codex_directory(session, *, include_missing=False):
    if session:
        states = routing.codex_home().glob("state_*.sqlite")
        for state in sorted(states, key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as db:
                    row = db.execute("SELECT cwd FROM threads WHERE id=?", (session,)).fetchone()
                if row and row[0] and (include_missing or workspace_path(row[0]).is_dir()):
                    return row[0]
            except sqlite3.Error:
                continue


def previous_directory(job, root, requested=None):
    resume = job["resume"]
    with routing.connection() as db:
        rows = db.execute("""SELECT id, executor, cwd, trace FROM jobs
                             WHERE conversation=? AND id!=? AND started IS NOT NULL
                             ORDER BY started DESC, rowid DESC""", (job["conversation"], job["id"])).fetchall() if db else []
    legacy = None
    native = legacy_codex_directory(resume, include_missing=True) if resume and job["executor"] == "codex" else None
    recorded = workspace_path(native).resolve() if native else None
    isolated = None
    aliases = set()
    for row in rows:
        trace = json.loads(row["trace"])
        path = trace.get("workdir")
        session = trace.get("session_id") or trace.get("resume_session_id")
        if row["executor"] == "codex" and (not path or resume):
            if legacy is None:
                legacy = {d.get("dispatch_id"): d for d in load_codex_dispatches(routing.database().with_name("codex-worker-dispatches.json"))}
            launch = legacy.get(row["id"], {})
            session = session or launch.get("session_id")
            if not path and (not resume or resume == session):
                path = native or legacy_codex_directory(session) or launch.get("target_root")
        if resume and (session != resume or row["executor"] != job["executor"]):
            continue
        if resume and row["cwd"]:
            aliases.add(workspace_path(row["cwd"]).resolve())
        if resume and trace.get("source_workdir"):
            aliases.add(workspace_path(trace["source_workdir"]).resolve())
        if resume and trace.get("parallel_source"):
            aliases.add(physical_path(trace["parallel_source"]))
        path = path or row["cwd"]
        if path:
            path = workspace_path(workspace_path(path).resolve())
            if resume:
                recorded = recorded or path
                if trace.get("workspace_kind") == "worktree":
                    isolated = isolated or path
                aliases.add(path)
            elif (trace.get("parallel_source") and "mode" in job.keys() and job["mode"] == "write"
                  and job["executor"] == "codex"):
                return physical_path(trace["parallel_source"])
            elif path.is_dir() and path != root:
                return path
    if resume and job["executor"] == "codex":
        # Pre-router dispatches can have a native thread and launcher record only.
        launches = (legacy.values() if legacy is not None else
                    load_codex_dispatches(routing.database().with_name("codex-worker-dispatches.json")))
        for launch in launches:
            if launch.get("session_id") == resume and launch.get("target_root"):
                original = workspace_path(launch["target_root"]).resolve()
                aliases.add(original)
                recorded = recorded or original
    recorded = isolated or recorded
    if recorded is not None:
        if not recorded.is_dir():
            raise ValueError(localize("续跑会话的工作目录已不存在：{0}", recorded))
        if requested and requested != recorded and requested not in aliases:
            raise ValueError(localize("所选项目与此续跑会话不符，请使用原项目或记录的目录：{0}", recorded))
    return recorded


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def checkout_path(root, conversation, repo):
    return root / "worktrees" / digest(conversation + "\0" + os.path.normcase(str(repo)))


def existing_speed_directory(conversation, project, pending=None):
    """Locate the next worker's existing directory without creating a checkout during polling."""
    root = scratch_root()
    scratch = root / "conversations" / ("chat-" + digest(conversation))
    project = project or scratch
    if pending:
        job = dict(id=pending["dispatch_id"], conversation=conversation, executor="codex",
                   resume=pending.get("resume", ""), cwd=pending.get("cwd") or "", mode=pending["mode"])
        with routing.connection() as db:
            busy = [row[0] for row in db.execute("""SELECT resource_path FROM resource_leases
                WHERE kind='workspace' AND (access_mode='exclusive' OR ?='write')""", (job["mode"],))] if db and db.execute("PRAGMA user_version").fetchone()[0] >= 7 else []
        # Another profile may hold the same physical workspace in the user-level
        # reservation database even though it is absent from this ledger.
        busy.extend(routing.shared_workspace_paths())
        plan = plan_working_directory(job, busy_worktrees=busy, parallel_write=True)
        return plan.directory if not plan.target or plan.directory.is_dir() else plan.repo / plan.relative
    if project == root:
        project = previous_directory({"id": "", "resume": "", "conversation": conversation, "executor": "codex"}, root) or scratch
    if project.is_relative_to(root / "worktrees") or scratch_session(project, root):
        return project
    for repo in (project, *project.parents):
        if (repo / ".git").exists():
            directory = checkout_path(root, conversation, repo) / project.relative_to(repo)
            return directory if directory.is_dir() else project
    return project


def require_plain_workspace(cwd):
    """A failed Git probe must not turn a repository write into an in-place write."""
    homes = {physical_path(Path.home())}
    # Tests and launchers may redirect Path.home(); the user profile still marks the
    # one folder that is allowed to carry an unrelated .git entry.
    for key in ("USERPROFILE", "HOME"):
        if value := os.environ.get(key):
            try:
                homes.add(physical_path(Path(value)))
            except OSError:
                continue
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        try:
            marker.lstat()
        except FileNotFoundError:
            if not ((directory / "HEAD").is_file() and (directory / "objects").is_dir()
                    and (directory / "refs").is_dir()):
                continue
        else:
            # Only the user's own home folder may carry an unrelated .git entry; a
            # repository marker anywhere else must still be verified by Git.
            if not marker.is_symlink() and not (marker / "HEAD").is_file():
                if not marker.is_file():
                    if physical_path(directory) in homes:
                        continue
                else:
                    with marker.open("rb") as stream:
                        if stream.read(8) != b"gitdir: ":
                            continue
        raise ValueError(localize("已停止写任务：检测到 Git 仓库 {0}，但 Git 未能确认工作树。请确认 Antigravity 的 PATH 中有 git 且能读取该仓库，然后重试原派单。", directory))
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        raise ValueError(localize("已停止写任务：Git 无法确认环境变量指定的工作树。请检查 Git 配置后重试原派单。"))


def git_root(cwd, *, writing=False):
    try:
        probe = git(cwd, "rev-parse", "--show-toplevel", check=False)
    except FileNotFoundError:
        pass
    else:
        if probe.returncode == 0 and probe.stdout.strip():
            return Path(os.fsdecode(probe.stdout.rstrip(b"\r\n"))).resolve()
    if writing:
        require_plain_workspace(cwd)
    return None


def git(repo, *args, check=True, input_data=None, env=None):
    # Detach stdin so MCP stdio servers on Windows never share their JSON-RPC pipe with git.
    io = {"input": input_data} if input_data is not None else {"stdin": subprocess.DEVNULL}
    result = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=env,
        **io,
    )
    if check and result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip() or localize("Git 退出码 {0}", result.returncode))
    return result


def git_bool(repo, key):
    result = git(repo, "config", "--bool", "--get", key, check=False)
    if result.returncode:
        return None
    value = result.stdout.strip().lower()
    return True if value == b"true" else (False if value == b"false" else None)


def git_path(repo, name):
    raw = git(repo, "rev-parse", "--git-path", name).stdout.rstrip(b"\r\n")
    path = Path(os.fsdecode(raw))
    return path if path.is_absolute() else repo / path


def sparse_checkout_patterns(repo):
    if git_bool(repo, "core.sparseCheckout") is not True:
        return None
    patterns = git_path(repo, "info/sparse-checkout")
    return patterns if patterns.is_file() else None


def inherit_sparse_checkout(source, dest, *, linked_worktree=False):
    """Copy active sparse-checkout rules and settings from source to dest."""
    patterns = sparse_checkout_patterns(source)
    if patterns is None:
        return False
    dest_patterns = git_path(dest, "info/sparse-checkout")
    dest_patterns.parent.mkdir(parents=True, exist_ok=True)
    if dest_patterns.resolve() != patterns.resolve():
        shutil.copy2(patterns, dest_patterns)
    settings = (
        ("core.sparseCheckout", True),
        ("core.sparseCheckoutCone", git_bool(source, "core.sparseCheckoutCone")),
        ("index.sparse", git_bool(source, "index.sparse")),
    )
    config_scope = "--local" if not linked_worktree else (
        "--worktree" if git_bool(source, "extensions.worktreeConfig") is True else None
    )
    if config_scope:
        for key, value in settings:
            if value is not None:
                git(dest, "config", config_scope, key, "true" if value else "false")
    return True


def _verify_included_ntfs_paths(repo):
    if os.name != "nt":
        return
    sparse_args = ["--sparse"] if git_bool(repo, "index.sparse") is True else []
    listing = git(repo, "--literal-pathspecs", "ls-files", *sparse_args, "-t", "--stage", "-z").stdout
    included = [line[2:] + b"\0" for line in listing.split(b"\0") if line.startswith(b"H ")]
    if not included:
        return
    with tempfile.TemporaryDirectory() as staging:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(staging) / "index")}
        result = git(repo, "-c", "core.protectNTFS=true", "update-index", "-z", "--index-info",
                     check=False, input_data=b"".join(included), env=env)
        if result.returncode:
            raise ValueError(result.stderr.decode("utf-8", "replace").strip() or localize("Git 退出码 {0}", result.returncode))
        recorded = git(repo, "ls-files", "--stage", "-z", env=env).stdout
        if sum(1 for item in recorded.split(b"\0") if item) != len(included):
            raise ValueError(result.stderr.decode("utf-8", "replace").strip() or localize("工作区包含无效路径"))


def populate_sparse_index(repo, revision, *, checkout=False):
    # Apply sparse exclusions before enforcing Windows NTFS path checks so excluded
    # paths marked SKIP_WORKTREE do not fail valid sparse checkouts (e.g. no-cone mode).
    ntfs_args = ("-c", "core.protectNTFS=false") if os.name == "nt" else ()
    git(repo, *ntfs_args, "read-tree", "-m", revision)
    git(repo, *ntfs_args, "sparse-checkout", "reapply")
    _verify_included_ntfs_paths(repo)
    if checkout:
        git(repo, "checkout-index", "-a")


def copy_project_files(repo, destination, scope, *, untracked_only=False):
    # Git supplies literal paths, including non-ASCII names. Never traverse a
    # linked directory or copy another repository's metadata.
    sparse_args = ["--sparse"] if not untracked_only and git_bool(repo, "index.sparse") is True else []
    entries = git(repo, "--literal-pathspecs", "ls-files", *sparse_args, "-z",
                  *([] if untracked_only else ["--cached"]), "--others",
                  "--exclude-standard", "--", scope).stdout
    for entry in set(entries.split(b"\0")) - {b""}:
        if entry.endswith(b"/"):
            continue
        relative = Path(entry.decode("utf-8", "surrogateescape"))
        source = repo / relative
        if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
            raise ValueError(localize("Git 返回了无效的项目路径：{0}", relative))
        if source.parent.resolve() != source.parent or not os.path.lexists(source):
            continue
        mode = source.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            continue
        dest = destination / relative.relative_to(scope)
        if dest.parent.resolve() != dest.parent or dest.is_symlink():
            raise ValueError(localize("工作副本中的路径已重定向：{0}", relative))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISLNK(mode):
            if os.path.isabs(os.readlink(source)):
                continue
            try:
                endpoint = source.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            copied_scope = repo / scope
            if endpoint.is_relative_to(copied_scope):
                within_scope = endpoint.relative_to(copied_scope)
                if ".git" not in (part.lower() for part in within_scope.parts):
                    # Rebase the validated endpoint into the new tree before publishing it.
                    dest.symlink_to(os.path.relpath(destination / within_scope, dest.parent),
                                    target_is_directory=endpoint.is_dir())
        else:
            shutil.copy2(source, dest)


def checkout_base(repo):
    # A worker can have committed its own changes since the checkout was created.
    history = git(repo, "reflog", "show", "--format=%H", "HEAD", check=False).stdout.splitlines()
    if history:
        return history[-1].decode("ascii")
    head = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).stdout.strip()
    return head.decode("ascii")


def _parse_module_records(repo, records, *, from_tree, prefix=b""):
    entries, sparse_trees = {}, []
    for record in records.split(b"\0"):
        if not record:
            continue
        if not (record.startswith(b"160000 ") or record.endswith(b"\t.gitmodules")
                or (not from_tree and record.startswith(b"040000 "))):
            continue
        header, path = record.split(b"\t", 1)
        mode, second, third = header.split()
        if not from_tree and mode == b"040000":
            sparse_trees.append((prefix + path, second))
            continue
        if mode != b"160000" and (prefix or path != b".gitmodules"):
            continue
        if not from_tree and third != b"0":
            raise ValueError(localize("请先解决子模块的合并冲突：{0}", repo / os.fsdecode(path)))
        oid = third if from_tree else second
        entries[os.fsdecode(prefix + path)] = (mode + b" " + oid).decode("ascii")
    return entries, sparse_trees


def module_entries(repo, revision=None):
    """Read only gitlinks and their manifest, from an index or its original commit."""
    if revision == "":
        return {}
    sparse_args = ["--sparse"] if revision is None and git_bool(repo, "index.sparse") is True else []
    listing = (git(repo, "ls-tree", "-r", "-z", revision) if revision is not None
               else git(repo, "ls-files", *sparse_args, "--stage", "-z"))
    entries, sparse_trees = _parse_module_records(repo, listing.stdout, from_tree=revision is not None)
    for prefix, tree_oid in sparse_trees:
        subtree = git(repo, "ls-tree", "-r", "-z", tree_oid.decode("ascii"))
        nested, _ = _parse_module_records(repo, subtree.stdout, from_tree=True, prefix=prefix)
        entries.update(nested)
    return entries


def module_manifest(repo):
    path = repo / ".gitmodules"
    if path.is_symlink():
        raise ValueError(localize("子模块清单不是普通文件：{0}", path))
    if not path.exists():
        return None
    return git(repo, "hash-object", "--", ".gitmodules").stdout.decode("ascii").strip()


def prepare_submodules(repo, target, base, scope, covered, previous=None, *, migrate=False, module_clone=False,
                       newly_visible=()):
    # Git's registration is repository-wide, even when only a subdirectory is selected.
    desired = module_entries(repo)
    current = module_entries(target)
    original = previous["index"] if previous is not None else module_entries(target, base)
    before = (previous["manifest"] if previous is not None else
              (original[".gitmodules"].split()[1] if ".gitmodules" in original else None))
    manifest = module_manifest(repo)
    local = module_manifest(target)
    update_manifest = manifest != before and local != manifest
    if update_manifest and local != before:
        raise ValueError(localize("原项目与工作副本都修改了子模块清单，已保留工作副本：{0}", target / '.gitmodules'))

    removals, additions, new_links = [], [], set()
    for name in sorted(original.keys() | desired.keys()):
        old, new = original.get(name), desired.get(name)
        if new == old or new == current.get(name):
            continue
        if current.get(name) != old:
            raise ValueError(localize("原项目与工作副本都修改了子模块登记，已保留工作副本：{0}", target / name))
        path = os.fsencode(name)
        if old:
            removals.append(b"0 " + b"0" * len(old.split()[1]) + b"\t" + path + b"\0")
        if new:
            if new.startswith("160000 ") and name not in current:
                new_links.add(Path(name))
            if name == ".gitmodules":
                oid = new.split()[1]
                if git(target, "cat-file", "-e", oid, check=False).returncode:
                    blob = git(repo, "cat-file", "blob", oid).stdout
                    git(target, "hash-object", "-w", "--stdin", input_data=blob)
            additions.append(new.encode("ascii") + b"\t" + path + b"\0")
    if new_links:
        # update-index can replace a whole directory with one gitlink. Keep staged worker files.
        staged = git(target, "diff", "--cached", "--name-only", "--no-renames", "--diff-filter=ACMTU",
                     "-z", *([base] if base else []), "--").stdout
        for raw in staged.split(b"\0"):
            if raw:
                path = Path(os.fsdecode(raw))
                if path in new_links or any(parent in new_links for parent in path.parents):
                    raise ValueError(localize("子模块与工作副本里已暂存的文件冲突，已保留文件：{0}", target / path))
    # Only seed registrations we own. A module removed or staged differently by a worker stays that way.
    to_seed = {name: entry for name, entry in desired.items()
               if current.get(name) == entry or original.get(name) != entry}
    seed_submodules(repo, target, scope, covered, to_seed, migrate=migrate, newly_visible=newly_visible)
    if removals or additions:
        git(target, "update-index", "-z", "--index-info", input_data=b"".join(removals + additions))
    if update_manifest:
        dest = target / ".gitmodules"
        if manifest is None:
            dest.unlink(missing_ok=True)
        else:
            with tempfile.TemporaryDirectory(dir=target) as staging:
                staged = Path(staging) / "manifest"
                shutil.copy2(repo / ".gitmodules", staged)
                staged.replace(dest)
    # Nested copies have private Git configs. Without an active pathspec Git reports
    # their populated children as uninitialized. Never change the parent's shared config.
    if module_clone and (target / ".git").is_dir() and any(v.startswith("160000 ") for v in to_seed.values()):
        if git(target, "config", "--local", "--get-all", "submodule.active", check=False).returncode == 1:
            git(target, "config", "--local", "submodule.active", ".")
    return {"index": desired, "manifest": manifest}


def seed_submodules(repo, target, scope, covered, entries, *, migrate, newly_visible):
    for name, registration in entries.items():
        relative = Path(name)
        if not registration.startswith("160000 "):
            continue
        visited = relative not in newly_visible and any(relative.is_relative_to(old) for old in covered)
        if (visited and not migrate) or (not visited and not relative.is_relative_to(scope)):
            continue
        source = repo / relative
        dest = target / relative
        if (relative.is_absolute() or ".." in relative.parts or
                source.resolve() != source or dest.resolve() != dest):
            raise ValueError(localize("无效的子模块目录：{0}", relative))
        if visited and not ((dest / ".git").exists() and (source / ".git").exists()):
            continue  # Its content was seeded before the upgrade; retain later deletions.
        if not source.exists():  # A locally removed module has no working files to copy.
            continue
        if not (source / ".git").exists() or git_root(source) != source:
            raise ValueError(localize("子模块尚未就绪：{0}。请先在原项目初始化该子模块，再重试原派单。", source))
        if dest.is_dir() and any(dest.iterdir()):
            if git_root(dest) == dest:
                # Upgrade nested registrations in copies created by an older Monitor.
                prepare_submodules(source, dest, checkout_base(dest), Path("."),
                                   {Path(".")} if visited else set(), migrate=visited, module_clone=True)
                continue
            raise ValueError(localize("工作副本的子模块目录已有文件，已保留：{0}", dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".module-") as staging:
            clone = Path(staging) / "checkout"
            try:
                # Use only the local repository, with independent objects, index and working files.
                git(repo, "clone", "--local", "--no-hardlinks", "--dissociate", "--no-checkout", "--origin", "origin",
                    "--no-recurse-submodules", "--", source, clone)
                revision = git(source, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode("ascii").strip()
                git(clone, "update-ref", "--no-deref", "HEAD", revision)
                git(clone, "remote", "remove", "origin")
                if inherit_sparse_checkout(source, clone):
                    populate_sparse_index(clone, revision)
                else:
                    git(clone, "read-tree", revision)
                copy_project_files(source, clone, Path("."))
                prepare_submodules(source, clone, revision, Path("."), set(), module_clone=True)
                if dest.is_dir():
                    dest.rmdir()  # Git creates an empty placeholder for a gitlink.
                clone.rename(dest)
            except (ValueError, OSError) as exc:
                raise ValueError(localize("未能建立子模块的本地工作副本 {0}：{1}", source, exc)) from exc


def snapshot_patch(repo, revision, scope, *, cached=False):
    # git apply strips a single component. Never inherit a user's diff path prefixes or submodule display format.
    return git(repo, "--literal-pathspecs", "diff", *(["--cached"] if cached else []), "--no-color", "--unified=3",
               "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--ignore-submodules=dirty",
               "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", revision, "--", scope).stdout


def create_checkout(repo, target, scope=Path(".")):
    head = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    if head.returncode == 0:
        revision = head.stdout.decode("ascii").strip()
        # Apply the working-tree version (index + unstaged edits) to this exact revision.
        # Stage and publish under the checkout lock so a failed snapshot can be retried.
        sparse = sparse_checkout_patterns(repo) is not None
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".dispatch-") as staging:
            stage = Path(staging) / "checkout"
            git(repo, "worktree", "add", *(["--no-checkout"] if sparse else []), "--detach", stage, revision)
            try:
                if sparse:
                    inherit_sparse_checkout(repo, stage, linked_worktree=True)
                    populate_sparse_index(stage, revision, checkout=True)
                changes = snapshot_patch(repo, revision, scope)
                if changes:
                    applied = subprocess.run(["git", "-C", str(stage), "apply", "--whitespace=nowarn", "-"],
                                             input=changes, capture_output=True)
                    if applied.returncode:
                        raise ValueError(applied.stderr.decode("utf-8", "replace").strip())
                selected = stage / scope
                if selected.resolve() != selected:
                    raise ValueError(localize("无效的工作副本目录：{0}", scope))
                selected.mkdir(parents=True, exist_ok=True)
                copy_project_files(repo, selected, scope, untracked_only=True)
                git(repo, "worktree", "move", "--force", stage, target)
            finally:
                if stage.exists():
                    git(repo, "worktree", "remove", "--force", stage)
        return
    ref = git(repo, "symbolic-ref", "--quiet", "HEAD").stdout.decode("utf-8").strip()
    if git(repo, "show-ref", "--verify", "--quiet", ref, check=False).returncode != 1:
        raise ValueError(localize("Git HEAD 无法解析，请检查仓库引用。"))
    # Publish only a fully seeded tree. A failed copy leaves the real project,
    # its branch, its index and any previously used worktrees untouched.
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".dispatch-") as staging:
        stage = Path(staging) / "checkout"
        branch = "codex/dispatch-" + Path(staging).name.removeprefix(".dispatch-")
        git(repo, "worktree", "add", "--orphan", "-b", branch, stage)
        try:
            inherit_sparse_checkout(repo, stage, linked_worktree=True)
            copy_project_files(repo, stage, Path("."))
            git(repo, "worktree", "move", stage, target)
        finally:
            if stage.exists():
                git(repo, "worktree", "remove", "--force", stage)


def prior_scopes(target, conversation):
    # Older versions did not store coverage. Recover the directories already handed to workers.
    with routing.connection() as db:
        if db is None:
            return set()
        rows = db.execute("SELECT json_extract(trace,'$.workdir') FROM jobs WHERE conversation=?", (conversation,))
        paths = (workspace_path(row[0]) for row in rows if row[0])
        return {path.relative_to(target) for path in paths if path.is_relative_to(target)}


def expand_sparse_scope(repo, target, scope):
    """Widen an existing worktree without resetting its index or narrowing worker selections."""
    current = sparse_checkout_patterns(target)
    if not current:
        return set()
    source = sparse_checkout_patterns(repo)
    source_rules = source.read_bytes() if source else None
    if source_rules == current.read_bytes():
        return set()

    # Include local additions as well as tracked files. Keep collapsed, excluded
    # trees out of the path list, particularly on Windows with illegal names.
    listing = git(repo, "--literal-pathspecs", "ls-files", "--sparse", "-t", "-z", "--cached",
                  "--others", "--exclude-standard", "--", scope).stdout
    paths = {row[2:] for row in listing.split(b"\0") if row.startswith((b"H ", b"? "))}
    # Staged removals are no longer in ls-files. Materialize their base so
    # the subsequent source patch can apply the deletion normally.
    removed = git(repo, "--literal-pathspecs", "diff", "--cached", "--no-renames",
                  "--diff-filter=D", "--name-only", "-z", "--", scope).stdout
    paths.update(p for p in removed.split(b"\0") if p)
    if not paths:
        return set()
    prior = git(target, "sparse-checkout", "check-rules", "-z", check=False,
                input_data=b"\0".join(paths) + b"\0")
    if prior.returncode == 0:
        new = paths.difference(prior.stdout.split(b"\0"))
    elif prior.returncode == 129:
        # Older Git releases predate check-rules. Trust only explicit skip-worktree entries.
        index = git(target, "--literal-pathspecs", "ls-files", "-t", "-z", "--", scope).stdout
        new = paths.intersection(row[2:] for row in index.split(b"\0") if row.startswith(b"S "))
    else:
        raise ValueError(prior.stderr.decode("utf-8", "replace").strip())
    if not new:
        return set()

    cone = git_bool(target, "core.sparseCheckoutCone")
    if not source and scope == Path(".") and git_bool(target, "extensions.worktreeConfig"):
        # In cone mode adding "." only selects top-level files. Follow a
        # full source checkout only for root dispatches with private settings.
        git(target, "sparse-checkout", "disable")
    elif cone and (not source or git_bool(repo, "core.sparseCheckoutCone")):
        # Feed Git its own quoted directory list. 'add' respects previously
        # selected paths and the worker's staged, modified and deleted files.
        dirs = git(repo, "-c", "core.quotePath=false", "sparse-checkout", "list").stdout if source else b".\n"
        if scope != Path("."):
            # Leave unrelated newly included siblings for their own first dispatch.
            prefix = os.fsencode(scope.as_posix())
            selected = []
            for raw in dirs.splitlines():
                if raw.startswith(b'"') or raw == prefix or raw.startswith(prefix + b"/"):
                    selected.append(raw)
                elif raw == b"." or prefix.startswith(raw + b"/"):
                    selected.append(prefix)
            dirs = b"".join(d + b"\n" for d in selected)
        if not dirs:
            return set()
        git(target, "sparse-checkout", "add", "--stdin", input_data=dirs)
    else:
        # A non-cone pattern can also exclude paths. Add literal inclusions
        # only, so a change in the source cannot evict files from the worker.
        if any(b"\n" in path or b"\r" in path for path in new):
            raise ValueError(localize("工作区包含无效路径"))
        rules = b"".join(b"/" + re.sub(rb"([\\*?\[\] ])", rb"\\\1", path) + b"\n" for path in sorted(new))
        if not cone and source_rules:
            # Keep ordinary whole-directory inclusions usable for new worker files too.
            prefix = b"/" + os.fsencode(scope.as_posix()) + b"/"
            patterns = source_rules.splitlines()
            if prefix in patterns and not re.search(rb"[*?\\\[]", prefix) and not any(p.startswith(b"!") for p in patterns):
                rules = prefix + b"\n"
        if cone:
            git(target, "sparse-checkout", "set", "--no-cone", "--stdin",
                input_data=current.read_bytes() + b"\n" + rules)
        else:
            git(target, "sparse-checkout", "add", "--stdin", input_data=rules)
    return {Path(os.fsdecode(path)) for path in new}


def extend_checkout(repo, target, scope, covered, base, newly_visible):
    # Build the newly selected scope off to the side. Git applies the combined tracked/untracked
    # delta in one operation, leaving the live checkout untouched if the patch does not apply.
    def names(tree, *args):
        result = git(tree, "--literal-pathspecs", *args, "--", scope).stdout
        return {Path(os.fsdecode(name)) for name in result.split(b"\0") if name}

    diff_names = ("--name-only", "--no-renames", "-z")
    dirty = names(target, "diff", *diff_names, base)
    dirty.update(names(target, "diff", "--cached", *diff_names, base))
    dirty.update(names(target, "ls-files", "--others", "--exclude-standard", "-z"))
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".seed-") as staging:
        snapshot = Path(staging) / "snapshot"
        create_checkout(repo, snapshot, scope)
        try:
            # create_checkout already filtered ignored files using the source project's rules.
            git(snapshot, "--literal-pathspecs", "add", "-f", "-A", "--", scope)
            candidates = names(snapshot, "diff", "--cached", *diff_names, base)
            keep = [p for p in candidates if p in dirty or (
                p not in newly_visible and any(p.is_relative_to(old) for old in covered))]
            if keep:
                # Reset protected paths only in the disposable index. NUL input handles arbitrary names.
                subprocess.run(["git", "-C", str(snapshot), "--literal-pathspecs", "restore", "--staged",
                                "--source", base, "--pathspec-from-file=-", "--pathspec-file-nul"],
                               input=b"".join(os.fsencode(p.as_posix()) + b"\0" for p in keep), check=True, capture_output=True)
            patch = snapshot_patch(snapshot, base, scope, cached=True)
            if patch:
                result = subprocess.run(["git", "-C", str(target), "apply", "--whitespace=nowarn", "-"],
                                        input=patch, capture_output=True)
                if result.returncode:
                    raise ValueError(result.stderr.decode("utf-8", "replace").strip())
        finally:
            git(repo, "worktree", "remove", "--force", snapshot)


@dataclass(frozen=True)
class WorkspacePlan:
    directory: Path
    repo: Path | None = None
    target: Path | None = None
    relative: Path | None = None
    managed: bool = False
    create: bool = False
    resume_source: Path | None = None
    parallel_source: Path | None = None
    plain_folder: bool = False

    @property
    def resource_path(self):
        # Even a scoped checkout can update the worktree's index and submodules.
        return self.target or self.repo or self.directory

    def record(self):
        return {key: str(value) if isinstance(value, Path) else value for key, value in vars(self).items()}

    @classmethod
    def from_record(cls, record):
        return cls(**{key: Path(value) if isinstance(value, str) else value for key, value in record.items()})


def plan_working_directory(job, resume_directory=None, *, busy_worktrees=(), parallel_write=False):
    root = scratch_root()
    conversation = job["conversation"]
    cwd = physical_path(job["cwd"]) if job["cwd"] else None
    native = None
    if "parent_dispatch_id" in job.keys() and job["parent_dispatch_id"]:
        # Parent continuations inherit the mode and the already selected physical workspace.
        # Running the checkout selector again could move DSH to a different native session.
        checkouts = root / "worktrees"
        if cwd != checkouts and cwd.is_relative_to(checkouts):
            resource = checkouts / cwd.relative_to(checkouts).parts[0]
        else:
            resource = git_root(cwd, writing=True) if job["mode"] == "write" else None
        return WorkspacePlan(cwd, repo=resource, resume_source=cwd,
                             plain_folder=job["mode"] == "write" and resource is None)
    if job["resume"]:
        cwd = resume_directory or previous_directory(job, root, cwd) or cwd
        if cwd is None:
            raise ValueError(localize("找不到续跑会话的工作目录，请传入该轮记录的 cwd"))
        cwd = native = physical_path(cwd)
    elif cwd is None or cwd == root:
        cwd = previous_directory(job, root)
        if cwd is None:
            cwd = physical_path(root / "conversations" / ("chat-" + digest(conversation)))
            plain = False
            if job["mode"] == "write":
                # A new conversation inherits the Git context of its closest existing directory.
                probe = next((path for path in (cwd, *cwd.parents) if path.is_dir()), cwd)
                plain = git_root(probe, writing=True) is None
            return WorkspacePlan(cwd, create=True, plain_folder=plain)
    reuse = scratch_session(cwd, root)
    writing = job["mode"] == "write"
    parent = root / "worktrees"
    if not writing and (reuse or (job["resume"] and not cwd.is_relative_to(parent))):
        return WorkspacePlan(cwd, resume_source=native)
    repo = git_root(cwd, writing=writing)
    if repo is None or reuse:
        return WorkspacePlan(cwd, resume_source=native, plain_folder=writing and repo is None)
    managed = repo.parent == parent
    if managed:
        # A resumed worker may point directly at a checkout created before submodules were seeded.
        for field in git(repo, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0"):
            if field.startswith(b"worktree "):
                source = workspace_path(os.fsdecode(field[9:])).resolve()
                if repo.name == digest(conversation + "\0" + os.path.normcase(str(source))) and source.is_dir():
                    cwd, repo = source / cwd.relative_to(repo), source
                    break
        else:
            return WorkspacePlan(cwd, repo=repo, resume_source=native)
    elif job["resume"] and not writing:
        return WorkspacePlan(cwd, resume_source=native)
    # A user may explicitly select a Codex Desktop worktree as their project. Only reuse a
    # legacy CLI checkout when the launch record shows that it was isolated from its target.
    if job["resume"] and job["executor"] == "codex" and repo.is_relative_to(routing.codex_home() / "worktrees"):
        launches = load_codex_dispatches(routing.database().with_name("codex-worker-dispatches.json"))
        if any(row.get("session_id") == job["resume"] and row.get("target_root")
               and not workspace_path(row["target_root"]).resolve().is_relative_to(repo) for row in launches):
            return WorkspacePlan(cwd, repo=repo, resume_source=native)
    target = checkout_path(root, conversation, repo)
    parallel_source = None
    if (parallel_write and writing and job["executor"] == "codex" and not job["resume"]
            and (not managed or not job["cwd"] or physical_path(job["cwd"]) == root)
            and any(paths_overlap(target, path) for path in busy_worktrees)):
        # Fresh concurrent workers snapshot the source project, never another worker's live edits.
        parallel_source = cwd
        target = target.with_name(digest(target.name + "\0" + job["id"]))
        managed = False
    if not writing and not managed and (not target.exists() or
            any(paths_overlap(target, path) for path in busy_worktrees)):
        return WorkspacePlan(cwd, resume_source=native)
    relative = cwd.relative_to(repo)
    directory = physical_path(target / relative)
    if physical_path(target) != target or not directory.is_relative_to(target):
        raise ValueError(localize("任务路径超出会话工作树：{0}", target / relative))
    return WorkspacePlan(directory, repo, target, relative, managed, resume_source=native,
                         parallel_source=parallel_source)


def working_directory(job, resume_directory=None, *, plan=None):
    plan = plan or plan_working_directory(job, resume_directory)
    if physical_path(plan.directory) != plan.directory:
        raise ValueError(localize("任务目录的物理路径已更改：{0}", plan.directory))
    if plan.plain_folder:
        require_plain_workspace(plan.directory)
    if plan.create:
        plan.directory.mkdir(parents=True, exist_ok=True)
    if plan.target is None:
        return plan.directory
    repo, target, relative = plan.repo, plan.target, plan.relative
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    # Serialize checkout creation across worker processes, without locking the dispatch database.
    with closing(sqlite3.connect(parent / "worktrees.sqlite", timeout=120)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        if physical_path(target) != target or physical_path(target / relative) != plan.directory:
            raise ValueError(localize("任务路径超出会话工作树：{0}", target / relative))
        lock.execute("CREATE TABLE IF NOT EXISTS coverage (target TEXT, scope TEXT, base TEXT, PRIMARY KEY(target,scope))")
        lock.execute("CREATE TABLE IF NOT EXISTS submodule_scopes (target TEXT, scope TEXT, PRIMARY KEY(target,scope))")
        lock.execute("CREATE TABLE IF NOT EXISTS submodule_layouts (target TEXT PRIMARY KEY, layout TEXT NOT NULL)")
        fresh = not target.exists()
        if fresh:
            create_checkout(repo, target, relative)
            lock.execute("DELETE FROM coverage WHERE target=?", (str(target),))
            lock.execute("DELETE FROM submodule_scopes WHERE target=?", (str(target),))
            lock.execute("DELETE FROM submodule_layouts WHERE target=?", (str(target),))
        elif git_root(target) != target or not (target / ".git").is_file():
            raise ValueError(localize("会话的 Git 工作树不可用：{0}", target))
        workdir = target / relative
        if physical_path(workdir) != plan.directory:
            raise ValueError(localize("任务路径超出会话工作树：{0}", relative))
        rows = lock.execute("SELECT scope,base FROM coverage WHERE target=?", (str(target),)).fetchall()
        covered = {Path(row[0]) for row in rows}
        if rows:
            base = rows[0][1]
        else:
            base = checkout_base(target)
            if not fresh:
                covered = prior_scopes(target, job["conversation"])
        if not base:
            covered.add(Path("."))  # An unborn checkout is seeded from the full working tree.
        newly_visible = set()
        if not fresh and not plan.managed and base:
            newly_visible = expand_sparse_scope(repo, target, relative)
            if newly_visible or not any(relative.is_relative_to(old) for old in covered):
                extend_checkout(repo, target, relative, covered, base, newly_visible)
        if not workdir.exists():
            workdir.parent.mkdir(parents=True, exist_ok=True)
            if relative in covered or (base and git(target, "--literal-pathspecs", "ls-tree", base, "--", relative).stdout):
                # The worker may have removed this directory. Restore only a usable cwd.
                workdir.mkdir()
            else:
                with tempfile.TemporaryDirectory(dir=workdir.parent) as staging:
                    seed = Path(staging) / "files"
                    seed.mkdir()
                    copy_project_files(repo, seed, relative)
                    seed.rename(workdir)
        covered.add(relative)
        lock.executemany("INSERT OR IGNORE INTO coverage VALUES (?,?,?)",
                         ((str(target), str(scope), base) for scope in covered))
        module_scopes = {Path(row[0]) for row in lock.execute(
            "SELECT scope FROM submodule_scopes WHERE target=?", (str(target),))}
        saved = lock.execute("SELECT layout FROM submodule_layouts WHERE target=?", (str(target),)).fetchone()
        if newly_visible or saved is None or not any(relative.is_relative_to(old) for old in module_scopes):
            try:
                layout = prepare_submodules(repo, target, base, relative, module_scopes,
                                            json.loads(saved[0]) if saved else None, migrate=saved is None,
                                            newly_visible=newly_visible)
            except (OSError, ValueError):
                # The parent snapshot is already published. Only retry the unfinished module copies.
                lock.commit()
                raise
            lock.execute("INSERT OR IGNORE INTO submodule_scopes VALUES (?,?)", (str(target), str(relative)))
            lock.execute("INSERT OR REPLACE INTO submodule_layouts VALUES (?,?)", (str(target), json.dumps(layout)))
        lock.commit()
    return workdir


def worktrees_root():
    return scratch_root() / "worktrees"


def plan_target(trace):
    """The managed checkout a task ran in, if its trace recorded one."""
    if not isinstance(trace, dict):
        return None
    record = trace.get("workspace_plan") or {}
    target = record.get("target") if isinstance(record, dict) else None
    if target:
        try:
            return physical_path(target)
        except OSError:
            return None
    workdir = trace.get("workdir")
    if not workdir:
        return None
    try:
        path = physical_path(workdir)
        root = physical_path(worktrees_root())
    except OSError:
        return None
    if path == root or not path.is_relative_to(root):
        return None
    return root / path.relative_to(root).parts[0]


def managed_checkout(target):
    """Return the direct child of worktrees/ for a target, else None."""
    try:
        path = physical_path(target)
        root = physical_path(worktrees_root())
    except OSError:
        return None
    if path.parent != root or not path.is_dir():
        return None
    return path


def checkout_repo(target):
    marker = target / ".git"
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    try:
        gitdir = (target / text[len("gitdir:"):].strip()).resolve()
    except OSError:
        return None
    # <repo>/.git/worktrees/<name>
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return gitdir.parent.parent.parent


def checkout_dirty(target):
    """True when the checkout has tracked or untracked changes we must keep."""
    try:
        result = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain", "--ignore-submodules=none"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode != 0 or bool(result.stdout.strip())


def remove_checkout(target, *, force=False):
    """Remove one managed checkout; uncommitted work is preserved unless forced."""
    path = managed_checkout(target)
    if path is None:
        return {"path": str(target), "removed": False, "reason": "outside"}
    repo = checkout_repo(path)
    if repo is None:
        return {"path": str(path), "removed": False, "reason": "not_worktree"}
    if not force and checkout_dirty(path):
        return {"path": str(path), "removed": False, "reason": "dirty"}
    try:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=180, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"path": str(path), "removed": False, "reason": "git_error", "detail": str(exc)[:300]}
    try:
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass
    return {"path": str(path), "removed": True, "repo": str(repo)}


def release_checkouts(targets):
    """Remove the checkouts recorded for a deleted conversation, best effort."""
    unique = {str(value): value for value in targets if value}
    results = []
    for target in (unique[key] for key in sorted(unique)):
        try:
            results.append(remove_checkout(target))
        except OSError as exc:
            results.append({"path": str(target), "removed": False, "reason": "error",
                            "detail": str(exc)[:300]})
    return results


def sweep_checkouts(*, ttl_days=None, in_use=(), dry_run=False, leftover_hours=24):
    """Remove stale managed checkouts and interrupted staging directories.

    ``in_use`` holds checkout paths referenced by running tasks. Dirty
    checkouts, young checkouts and anything outside ``worktrees/`` are kept.
    """
    try:
        ttl = int(ttl_days if ttl_days is not None
                  else os.environ.get("ANTIGRAVITY_MONITOR_WORKTREE_TTL_DAYS", "7"))
    except (TypeError, ValueError):
        ttl = 7
    ttl_seconds = max(0, ttl) * 86_400
    root = worktrees_root()
    summary = {"root": str(root), "removed": [], "skipped": [],
               "reclaimed_bytes": 0, "dry_run": bool(dry_run)}
    try:
        if not root.is_dir():
            return summary
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return summary
    busy = set()
    for value in in_use:
        try:
            busy.add(canonical_key(value))
        except OSError:
            continue
    now = time.time()
    repos = set()
    for entry in entries:
        try:
            if not entry.is_dir() or entry.is_symlink():
                continue
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if not (entry / ".git").is_file():
            # Interrupted staging (TemporaryDirectory) or a half-created checkout.
            if age < max(1, leftover_hours) * 3600:
                continue
            if dry_run:
                summary["removed"].append({"path": str(entry), "reason": "leftover", "dry_run": True})
                continue
            try:
                size = sum(item.stat().st_size for item in entry.rglob("*") if item.is_file())
                shutil.rmtree(entry)
            except OSError as exc:
                summary["skipped"].append({"path": str(entry), "reason": "error", "detail": str(exc)[:200]})
                continue
            summary["removed"].append({"path": str(entry), "reason": "leftover", "bytes": size})
            summary["reclaimed_bytes"] += size
            continue
        path = managed_checkout(entry)
        if path is None:
            continue
        repo = checkout_repo(path)
        if repo is not None:
            repos.add(repo)
        if canonical_key(path) in busy:
            summary["skipped"].append({"path": str(path), "reason": "in_use"})
            continue
        if age < ttl_seconds:
            summary["skipped"].append({"path": str(path), "reason": "young"})
            continue
        if checkout_dirty(path):
            summary["skipped"].append({"path": str(path), "reason": "dirty"})
            continue
        if dry_run:
            summary["removed"].append({"path": str(path), "dry_run": True})
            continue
        result = remove_checkout(path)
        (summary["removed"] if result.get("removed") else summary["skipped"]).append(result)
    for repo in repos:
        try:
            subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass
    return summary
