"""Locate executor CLIs without changing PATH or running arbitrary PATH candidates."""
import configparser
from functools import lru_cache
import os
import re
import json
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import time
from threading import Lock
if __package__:
    from .monitor_language import active_language, localize, use_language
    from .codex_paths import codex_home
else:
    from monitor_language import active_language, localize, use_language
    from codex_paths import codex_home


@lru_cache(maxsize=384)
def _absolute_path(value):
    path = Path(value)
    return path if path.is_absolute() else None


def absolute(value):
    """Cache parsed names only. Re-evaluate variables and file existence on each lookup."""
    if not value:
        return None
    raw = str(value).strip().strip('"')
    if "$" in raw or "%" in raw:
        raw = os.path.expandvars(raw)
    if raw.startswith("~"):
        raw = os.path.expanduser(raw)
    return _absolute_path(raw)


def npm_prefix():
    for key in ("npm_config_prefix", "NPM_CONFIG_PREFIX"):
        prefix = absolute(os.environ.get(key))
        if prefix:
            return prefix
    config = absolute(os.environ.get("NPM_CONFIG_USERCONFIG") or os.environ.get("npm_config_userconfig")) or Path.home() / ".npmrc"
    try:
        with config.open(encoding="utf-8-sig", errors="replace") as stream:
            prefix = None
            for line in stream:
                key, sep, value = line.partition("=")
                if sep and key.strip().lower() == "prefix":
                    prefix = absolute(value.strip().strip("'\""))
            return prefix
    except OSError:
        return None


def _store_package_version(package):
    # Match the Desktop package family, excluding resource packs, frameworks
    # and packages from other publishers with the same display name.
    match = re.fullmatch(r"OpenAI\.Codex_([0-9]{1,5}(?:\.[0-9]{1,5}){3})_[a-z0-9]+__2p2nqsd0c76g0",
                         package, re.IGNORECASE)
    return tuple(map(int, match.group(1).split("."))) if match else ()


@lru_cache(maxsize=2)
def _windows_store_roots(refresh):
    import winreg

    relative = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    matches = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, relative, 0, winreg.KEY_READ) as parent:
            for index in range(winreg.QueryInfoKey(parent)[0]):
                try:
                    package = winreg.EnumKey(parent, index)
                    version = _store_package_version(package)
                    if not version:
                        continue
                    with winreg.OpenKey(parent, package, 0, winreg.KEY_READ) as entry:
                        root = absolute(winreg.QueryValueEx(entry, "PackageRootFolder")[0])
                        if root and root.name.casefold() == package.casefold():
                            matches.append((version, root))
                except OSError:
                    continue
    except OSError:
        return ()
    matches.sort(key=lambda item: item[0], reverse=True)
    return tuple(root for _, root in matches)


def windows_install_dirs(name):
    import winreg

    relative = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    products = {"DeepSeek Harness"} if name == "dsh" else {"Codex", "OpenAI Codex", "Codex CLI"}
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, relative, 0, winreg.KEY_READ | view) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        try:
                            with winreg.OpenKey(parent, winreg.EnumKey(parent, index)) as entry:
                                if winreg.QueryValueEx(entry, "DisplayName")[0] in products:
                                    root = absolute(winreg.QueryValueEx(entry, "InstallLocation")[0])
                                    if root:
                                        yield root
                        except OSError:
                            continue
            except OSError:
                continue
    if name == "codex":
        yield from _windows_store_roots(int(time.monotonic() // 10))


def windows_path_dirs(*, system_first=False, system_only=False):
    import winreg

    keys = ((winreg.HKEY_CURRENT_USER, "Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"))
    if system_only:
        keys = keys[1:]
    for hive, key in (reversed(keys) if system_first else keys):
        try:
            with winreg.OpenKey(hive, key) as entry:
                yield from winreg.QueryValueEx(entry, "Path")[0].split(";")
        except OSError:
            continue


def mac_app(bundle):
    script = ('ObjC.import("AppKit"); ObjC.unwrap($.NSWorkspace.sharedWorkspace'
              f'.URLForApplicationWithBundleIdentifier("{bundle}").path) || ""')
    try:
        result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, encoding="utf-8", timeout=2)
        if result.returncode == 0:
            return absolute(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def linux_app_dirs(name):
    ids = (("com.deepseek.dsh", "deepseek-harness", "DeepSeek Harness") if name == "dsh"
           else ("com.openai.codex", "codex", "Codex"))
    data_dirs = [os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share",
                 *os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share").split(":")]
    for data in data_dirs:
        base = absolute(data)
        if not base:
            continue
        for app_id in ids:
            config = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                config.read(base / "applications" / (app_id + ".desktop"), encoding="utf-8")
                parts = shlex.split(config.get("Desktop Entry", "Exec"))
                launcher = absolute(parts[0]) if parts else None
                if launcher:
                    yield launcher.parent
            except (OSError, UnicodeError, ValueError, configparser.Error):
                continue


@lru_cache(maxsize=6)
def registered_dirs(name, platform, refresh):
    # The visible panel polls frequently. Cache directory metadata, not file existence.
    if platform == "win32":
        dirs = list(windows_path_dirs())
        for root in windows_install_dirs(name):
            dirs.extend([root / "resources/runtime/cli/bin", root / "bin"] if name == "dsh" else
                        [root / "bin", root / "resources", root / "app/resources"])
    elif platform == "darwin":
        bundle_id = "com.deepseek.dsh" if name == "dsh" else "com.openai.codex"
        bundle_name = "DeepSeek Harness.app" if name == "dsh" else "Codex.app"
        relative = "Contents/Resources/runtime/cli/bin" if name == "dsh" else "Contents/Resources"
        dirs = [root / relative for root in (mac_app(bundle_id), Path.home() / "Applications" / bundle_name,
                                              Path("/Applications") / bundle_name) if root]
    else:
        dirs = []
        for root in linux_app_dirs(name):
            dirs.extend([root / "resources/runtime/cli/bin", root / "bin"] if name == "dsh" else
                        [root / "resources", root / "bin"])
    return dirs


def search_dirs(name, platform):
    windows = platform == "win32"
    yield from os.environ.get("PATH", os.defpath).split(os.pathsep)
    if name == "codex":
        yield os.environ.get("CODEX_INSTALL_DIR")
        current = codex_home() / "packages/standalone/current"
        yield current / "bin"
        yield current
    prefix = npm_prefix()
    if prefix:
        yield prefix if windows else prefix / "bin"
    yield os.environ.get("PNPM_HOME")
    yield Path.home() / ".local/bin"
    if windows:
        appdata = absolute(os.environ.get("APPDATA"))
        local = absolute(os.environ.get("LOCALAPPDATA"))
        if appdata:
            yield appdata / "npm"
        if local:
            yield local / "Programs" / ("DeepSeek Harness/resources/runtime/cli/bin" if name == "dsh" else "OpenAI/Codex/bin")
            yield local / "pnpm"
    else:
        yield os.environ.get("NVM_BIN")
        yield os.environ.get("XDG_BIN_HOME")
        yield Path.home() / ("Library/pnpm" if platform == "darwin" else ".local/share/pnpm")
        brew = absolute(os.environ.get("HOMEBREW_PREFIX"))
        if brew:
            yield brew / "bin"
        yield Path.home() / ".npm-global/bin"
        yield "/usr/local/bin"
        yield "/opt/homebrew/bin" if platform == "darwin" else "/home/linuxbrew/.linuxbrew/bin"
    yield from registered_dirs(name, platform, int(time.monotonic() // 10))


def _first_cli(name, folders, extensions):
    seen = set()
    for value in folders:
        folder = absolute(value)
        if not folder or folder in seen:
            continue
        seen.add(folder)
        base = os.path.join(str(folder), name)
        for extension in extensions:
            path = base + extension
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def terminal_codex(*, system_only=False):
    """Resolve the ordinary terminal command without Monitor overrides or discovery fallbacks."""
    folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
    if sys.platform != "win32":
        return _first_cli("codex", folders, ("",))
    # Desktop/MCP may prepend its own runtime or have inherited a stale PATH.
    # A new Windows login constructs PATH from machine entries followed by user entries.
    folders = (list(windows_path_dirs(system_only=True)) if system_only
               else list(windows_path_dirs(system_first=True)) or folders)
    extensions = tuple(ext for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";")
                       if ext in (".com", ".exe", ".bat", ".cmd"))
    return _first_cli("codex", folders, extensions)


def _installed_cli(name):
    if name == "agy":
        windows = sys.platform == "win32"
        extensions = (".exe",) if windows else ("",)
        override = os.environ.get("ANTIGRAVITY_MONITOR_AGY_PATH")
        if override:
            path = absolute(override)
            if path and (not windows or path.suffix.lower() in extensions) and path.is_file() and os.access(path, os.X_OK):
                return str(path)
            return None
        # Antigravity installs outside PATH; check PATH first, then its per-user bin.
        folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
        if windows:
            folders += list(windows_path_dirs())
        folders.append(Path.home() / ".gemini/bin")
        return _first_cli(name, folders, extensions)
    if name == "claude":
        override = os.environ.get("ANTIGRAVITY_MONITOR_CLAUDE_PATH")
        windows = sys.platform == "win32"
        if override:
            path = absolute(override)
            return str(path) if (path and (not windows or path.suffix.lower() == ".exe")
                                 and path.is_file() and os.access(path, os.X_OK)) else None
        folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
        folders += [Path.home() / ".local/bin"]
        if windows:
            folders += list(windows_path_dirs())
            if local := absolute(os.environ.get("LOCALAPPDATA")):
                folders.append(local / "Microsoft/WinGet/Links")
        return _first_cli(name, folders, (".exe",) if windows else ("",))
    if name not in ("codex", "dsh"):
        raise ValueError(f"Unknown executor: {name}")
    windows = sys.platform == "win32"
    extensions = (".exe", ".cmd", ".bat", ".com") if windows else ("",)
    override = os.environ.get(f"ANTIGRAVITY_MONITOR_{name.upper()}_PATH")
    if override:
        path = absolute(override)
        if path and (not windows or path.suffix.lower() in extensions) and path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    return _first_cli(name, search_dirs(name, sys.platform), extensions)


def _store_runtimes():
    # Only the registered Store package owns this path. A portable installation
    # can have an identical app/resources layout.
    return tuple(root / "app/resources/codex.exe" for root in _windows_store_roots(int(time.monotonic() // 10)))


def desktop_codex(path):
    """Recognize managed Desktop CLIs for both selection and standalone updates."""
    local = absolute(os.environ.get("LOCALAPPDATA"))
    if not path or sys.platform != "win32":
        return False
    binary = Path(path)
    if binary.name.lower() != "codex.exe":
        return False
    if binary.parent.name.lower() == "resources" and binary.parent.parent.name.lower() == "app":
        return binary in _store_runtimes() and binary.is_file()
    return bool(local and binary.parent.parent == local / "OpenAI/Codex/bin"
                and re.fullmatch(r"[0-9a-fA-F]{16}", binary.parent.name)
                and binary.with_name("codex-command-runner.exe").is_file() and binary.is_file())


@lru_cache(maxsize=4)
def _desktop_runtimes(root, refresh):
    """Only consider complete Windows Desktop bundles, not stale loose binaries."""
    candidates = []
    try:
        for folder in root.iterdir():
            if not re.fullmatch(r"[0-9a-fA-F]{16}", folder.name):
                continue
            try:
                cli = folder / "codex.exe"
                if (folder / "codex-command-runner.exe").is_file() and cli.is_file():
                    candidates.append((cli.stat().st_mtime_ns, cli))
            except OSError:
                continue  # Desktop can remove an old bundle while updating.
    except OSError:
        return ()
    # Bound cold probes even after many Desktop updates. Compare actual versions below.
    return tuple(cli for _, cli in sorted(candidates, reverse=True)[:2])


def codex_version(probe):
    match = re.fullmatch(r"(?:codex-cli )?(\d{1,6}\.\d{1,6}\.\d{1,6}(?:-[\w.-]+)?)", probe.get("version", ""))
    return match.group(1) if match else ""


def cached_version(name, path):
    # ready_executable has just probed this path. Do not start a second CLI or
    # read release metadata to display the installed version in a live panel.
    with _version_locks[name]:
        entry = _version_cache[name].get(path)
        return entry[2] if entry else None


def cached_codex_version(path):
    result = cached_version("codex", path)
    return codex_version(result) if result else ""


def _managed_version(path, *, timeout=2, info=None):
    # Only called for native executables in the managed install locations.
    result = _probe_path("codex", str(path), timeout=timeout, version_only=True, info=info)
    return codex_version(result) if result.get("available") else ""


def executable(name):
    path = _installed_cli(name)
    if name != "codex" or sys.platform != "win32" or os.environ.get("ANTIGRAVITY_MONITOR_CODEX_PATH"):
        return path
    local = absolute(os.environ.get("LOCALAPPDATA"))
    if not local:
        return path
    # Respect portable installations, npm shims and custom PATH entries. Desktop
    # and the standard standalone installer can ship different model catalogs.
    standalone = (local / "Programs/OpenAI/Codex/bin/codex.exe", codex_home() / "packages/standalone/current/bin/codex.exe")
    primary = Path(path) if path else None
    if primary and primary not in standalone and not desktop_codex(primary):
        return path
    store = _store_runtimes()
    desktop = _desktop_runtimes(local / "OpenAI/Codex/bin", int(time.monotonic() // 10))
    # The standard launcher and the current release can point to the same
    # executable. Probe a physical binary only once, even when it times out.
    seen = set()
    candidates = []
    for binary in dict.fromkeys((primary, *standalone, *store, *desktop)):
        if not binary:
            continue
        try:
            info = binary.stat()
        except OSError:
            continue
        key = (info.st_dev, info.st_ino) if info.st_ino else binary
        if key not in seen and os.access(binary, os.X_OK):
            seen.add(key)
            candidates.append((binary, info))
    if not candidates:
        return path
    if len(candidates) == 1 and candidates[0][0] == primary:
        return path
    # Leave time for model/list within its eight-second deadline. A failed,
    # malformed or prerelease primary must not hide another working stable CLI.
    version = ()
    best = fallback = None
    for candidate, info in candidates:
        timeout = min(3 if candidate == primary else 2, 6 / len(candidates))
        label = _managed_version(candidate, info=info, timeout=timeout)
        if not label:
            continue
        if "-" in label:
            fallback = fallback or str(candidate)
            continue
        other = tuple(map(int, label.split(".")))
        if other > version:
            best, version = str(candidate), other
    # A path can exist even when its --version probe failed. Preserve that
    # path for diagnostics only if no valid binary responded.
    return best or fallback or path


def npm_dsh_command(path, env):
    """Identify the generated npm DSH shim before bypassing the batch interpreter."""
    shim = Path(path)
    if sys.platform != "win32" or not shim.is_absolute() or shim.name.lower() not in ("dsh.cmd", "dsh.bat"):
        return None
    entry = shim.parent / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    if not entry.is_file():
        return None
    with shim.open("rb") as stream:
        body = stream.read(16385)
    if len(body) > 16384:
        return None
    # Match cmd-shim's own prologue and invocation, not arbitrary wrappers which
    # may set environment variables, select a profile or forward extra arguments.
    lines = [line.strip().lower().replace(b"/", b"\\") for line in body.splitlines() if line.strip()]
    if (lines[:3] != [b"@echo off", b"goto start", b":find_dp0"]
            or b'call :find_dp0' not in lines
            or any(line.startswith((b"set ", b"@set ")) and not line.startswith(
                (b"set dp0=", b'set "_prog=', b"set pathext=")) for line in lines)
            or not re.search(rb'&\s*"%_prog%"\s+"%dp0%\\node_modules\\@deepseek-ai\\dsh\\lib\\bin\.js"\s+%\*$', lines[-1])):
        return None
    # Windows which() can prefer the working directory and accepts .cmd/.bat.
    # A recognized npm shim must not fall back to that search via cmd.exe either.
    node = _first_cli("node", [shim.parent, *env.get("PATH", "").split(os.pathsep)], (".exe",))
    if not node:
        raise ValueError(localize("找不到与 npm DSH 配套的 node.exe，请检查 PATH"))
    return [node, str(entry)]


def codex_command(path, *, allow_custom=False):
    """Bypass npm's batch interpreter and its implicit current-directory Node lookup."""
    shim = Path(path)
    if sys.platform != "win32" or shim.suffix.lower() not in (".cmd", ".bat"):
        return [str(shim)]
    if not shim.is_absolute():
        raise ValueError(localize("Codex 启动程序须为绝对路径"))
    with shim.open("rb") as stream:
        source = stream.read(16385)
    body = source.lower().replace(b"/", b"\\")
    # Global npm prefixes keep node_modules beside the shim. Local npm .bin
    # shims point one level up to the package inside that same node_modules.
    local = shim.parent.name.lower() == ".bin" and shim.parent.parent.name.lower() == "node_modules"
    prefix = rb"\.\." if local else b"node_modules"
    entry_ref = rb"(?:%~dp0|%dp0%)\\?" + prefix + rb"\\@openai\\codex\\bin\\codex\.(?:js|exe)(?=[\s\x22]|$)"
    modules = shim.parent.parent if local else shim.parent / "node_modules"
    package = modules / "@openai/codex"
    if shim.stem.lower() != "codex" or len(body) > 16384 or not re.search(entry_ref, body):
        # pnpm global shims may point through a versioned global directory or its .pnpm tree.
        refs = re.findall(r'"([^"\r\n]*[\\/]@openai[\\/]codex[\\/]bin[\\/]codex\.(?:js|exe))"', os.fsdecode(source), re.I)
        entry = None
        for ref in refs:
            ref = re.sub(r"^%(?:~dp0|dp0%)[\\/]?", lambda _: str(shim.parent) + os.sep, ref, flags=re.I)
            candidate = Path(ref)
            if candidate.is_absolute() and candidate.is_file():
                entry = candidate
                break
        if entry is None:
            explicit = absolute(os.environ.get("ANTIGRAVITY_MONITOR_CODEX_PATH"))
            standalone = codex_home() / "packages/standalone/current"
            if allow_custom or (explicit and explicit == shim) or shim.parent in (standalone, standalone / "bin"):
                return [str(shim)]
            raise ValueError(localize("自定义批处理入口请通过 ANTIGRAVITY_MONITOR_CODEX_PATH 指定"))
        package = entry.parent.parent
        if entry.suffix.lower() == ".exe":
            return [str(entry)]
    for binary in (shim.with_suffix(".exe"), package / "bin/codex.exe"):
        if binary.is_file():
            return [str(binary)]
    machine = platform.machine().lower()
    arch = {"amd64": ("x64", "x86_64"), "x86_64": ("x64", "x86_64"),
            "arm64": ("arm64", "aarch64"), "aarch64": ("arm64", "aarch64")}.get(machine)
    if arch:
        variant = "codex-win32-" + arch[0]
        binary = Path("vendor") / (arch[1] + "-pc-windows-msvc") / "codex/codex.exe"
        for root in (package / "node_modules/@openai" / variant, package.parent / variant, package):
            if (root / binary).is_file():
                return [str(root / binary)]
    entry = package / "bin/codex.js"
    # npm either colocates Node with its shim or uses a separately installed runtime.
    # Never pass a bare program name or a relative PATH entry to CreateProcess.
    if entry.is_file():
        folders = [shim.parent]
        if nvm := absolute(os.environ.get("NVM_SYMLINK")):
            folders.append(nvm)
        for key in ("ProgramW6432", "ProgramFiles"):
            if folder := absolute(os.environ.get(key)):
                folders.append(folder / "nodejs")
        folders.extend(path for part in os.environ.get('PATH', '').split(os.pathsep) if (path := absolute(part)))
        for folder in folders:
            node = folder / "node.exe"
            if node.is_file():
                return [str(node), str(entry)]
    raise ValueError(localize("找不到与 npm Codex 配套的安全启动程序"))


_version_cache = {name: {} for name in ("codex", "dsh", "claude", "agy")}
_version_locks = {name: Lock() for name in _version_cache}


def _probe(name, path, *, timeout=8):
    try:
        command = [path]
        if name == "codex":
            command = codex_command(path)
        elif name == "dsh":
            command = npm_dsh_command(path, os.environ) or command
        result = subprocess.run([*command, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"available": False, "path": path, "reason": localize("版本检测失败（{0}）", type(exc).__name__)}
    output = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")
    version = next((line.strip()[:160] for line in output.splitlines() if re.search(r"\b\d+\.\d+(?:\.\d+)?\b", line)), "")
    if result.returncode or not version:
        return {"available": False, "path": path, "reason": localize("版本检测失败（退出码 {0}）", result.returncode)}
    return {"available": True, "path": path, "version": version}


def probe(name):
    return _probe_path(name, executable(name))


def _probe_path(name, path, *, timeout=8, version_only=False, info=None):
    try:
        if path:
            st = info if info is not None else os.stat(path)
            signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            with _version_locks[name]:
                cache = _version_cache[name]
                cached = cache.get(path)
                if cached and cached[0] == signature:
                    # Only the chosen CLI needs recurring health probes. A
                    # second unchanged Desktop bundle needs no periodic launch.
                    if cached[2]["available"] and (version_only or time.monotonic() < cached[1]):
                        return cached[2]
                    if time.monotonic() < cached[1] and cached[3] == active_language():
                        return cached[2]
                result = _probe(name, path, timeout=timeout)
                ttl = 60 if result["available"] else 3
                if len(cache) >= 8 and path not in cache:
                    cache.pop(next(iter(cache)))
                cache[path] = (signature, time.monotonic() + ttl, result, None if result["available"] else active_language())
                return result
    except OSError:
        pass
    return {"available": False, "path": path, "reason": localize("未找到 {0} 命令，请检查安装或自定义路径", name)}


def refresh():
    for name, lock in _version_locks.items():
        with lock:
            _version_cache[name].clear()
    _windows_store_roots.cache_clear()
    registered_dirs.cache_clear()
    _desktop_runtimes.cache_clear()


def ready_executable(name):
    result = probe(name)
    return result["path"] if result["available"] else None


if __name__ == "__main__":
    with use_language(os.environ.get("ANTIGRAVITY_MONITOR_PROBE_LANG") or active_language()):
        print(json.dumps({name: probe(name) for name in _version_cache}, ensure_ascii=True))
