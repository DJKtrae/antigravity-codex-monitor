"""Build, inspect and install the DeepSeek Harness bundle from the Monitor source."""

import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile


PLUGIN = Path(__file__).resolve().parent
ROOT = PLUGIN.parent
RELEASE_PYTHON = (3, 13)
IGNORED_MONITOR = ("__pycache__", "*.pyc", "mcp_config.json", "build-manifest.json")
REQUIRED_FILES = {
    "package.json", "index.js", "client.js", "cordis.patch.yml",
    "monitor/dashboard_server.py", "monitor/server.py", "monitor/requirements.txt",
    "monitor/ui/app.html", "monitor/scripts/dsh-workspaces.mjs",
    "monitor/skills/monitor-dispatch/SKILL.md", "monitor/dsh-headless.yml",
    "monitor/rules/dsh-delegation-rule.md",
}


def module_available(name):
    try:
        importlib.import_module(name)
    except ImportError:
        return False
    return True


def zstd_module(version_info):
    return "compression.zstd" if tuple(version_info) >= (3, 14) else "backports.zstd"


def preflight_release(version_info=None, available=None):
    """Fail before building when the documented release runtime is unavailable.

    The check is offline: dependencies must already be installed, matching the
    package's pinned requirements. Nothing here installs or downloads a model.
    """
    version = tuple(version_info or sys.version_info[:2])
    if version != RELEASE_PYTHON:
        raise SystemExit(
            "DSH packaging requires Python {0}.{1}; found {2}.{3}.".format(
                RELEASE_PYTHON[0], RELEASE_PYTHON[1], version[0], version[1]))
    available = available or module_available
    name = zstd_module(version)
    if not available(name):
        raise SystemExit(
            "{0} is required to build the release package; install requirements.txt first.".format(name))
    return version


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def core_build_id(hashes):
    payload = "".join("{0}\0{1}\n".format(name, digest) for name, digest in sorted(hashes.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def monitor_hashes(monitor):
    return {
        path.relative_to(monitor).as_posix(): sha256(path)
        for path in sorted(monitor.rglob("*")) if path.is_file()
    }


def stage_package(package):
    package = Path(package)
    package.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "index.js", "client.js", "cordis.patch.yml", "README.md"):
        shutil.copy2(PLUGIN / name, package / name)
    shutil.copy2(ROOT / "LICENSE", package / "LICENSE")
    monitor = package / "monitor"
    shutil.copytree(ROOT / "plugin", monitor, ignore=shutil.ignore_patterns(*IGNORED_MONITOR))
    shutil.copy2(ROOT / "requirements.txt", monitor / "requirements.txt")
    # The DSH-flavored always-on delegation rule ships with the package even
    # though it is authored under examples/ next to the Antigravity template.
    rules = monitor / "rules"
    rules.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "examples" / "dsh-delegation-rule.md", rules / "dsh-delegation-rule.md")
    for key_file in sorted(REQUIRED_FILES):
        if not (package / key_file).is_file():
            raise FileNotFoundError(package / key_file)
    version = json.loads((package / "package.json").read_text("utf-8"))["version"]
    hashes = monitor_hashes(monitor)
    manifest = {
        "version": version,
        "core_build_id": core_build_id(hashes),
        "sha256": hashes,
    }
    (monitor / "build-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _safe_relative(name):
    path = Path(name)
    return bool(path.parts) and not path.is_absolute() and path.parts[0] != ".." and ".." not in path.parts


def source_hashes(reference):
    """Hash the source runtime, ignoring the same files excluded while staging."""
    reference = Path(reference)
    if not reference.is_dir():
        return None
    result = {}
    for path in sorted(reference.rglob("*")):
        if not path.is_file() or path.suffix == ".pyc":
            continue
        if "__pycache__" in path.parts or path.name in IGNORED_MONITOR:
            continue
        result[path.relative_to(reference).as_posix()] = sha256(path)
    return result


def doctor_package(package, *, reference=None, version_info=None, available=None):
    """Inspect a staged or installed DSH package without modifying it.

    Returns a JSON-safe report. ``issues`` distinguishes a missing manifest,
    missing files, tampered files, a mismatched core build and source drift.
    """
    package = Path(package)
    version = tuple(version_info or sys.version_info[:2])
    issues = []

    def issue(code, detail):
        issues.append({"code": code, "detail": str(detail)})

    report = {
        "package": str(package),
        "ok": False,
        "version": None,
        "manifest_version": None,
        "core_build_id": None,
        "file_count": 0,
        "issues": issues,
        "python": {"version": "{0}.{1}".format(*version), "supported": version == RELEASE_PYTHON},
        "dependencies": {},
    }
    if not package.is_dir():
        issue("missing_package", package)
        return report

    available = available or module_available
    zstd = zstd_module(version)
    dependencies = {"mcp": available("mcp"), zstd: available(zstd)}
    report["dependencies"] = dependencies
    if not dependencies["mcp"]:
        issue("missing_dependency", "mcp")
    if not dependencies[zstd]:
        issue("missing_dependency", zstd)
    if version != RELEASE_PYTHON:
        issue("python_unsupported", "{0}.{1} != {2}.{3}".format(
            version[0], version[1], RELEASE_PYTHON[0], RELEASE_PYTHON[1]))

    try:
        meta = json.loads((package / "package.json").read_text("utf-8"))
        report["version"] = meta.get("version")
    except (OSError, ValueError) as error:
        issue("missing_package_json", error)

    missing = sorted(name for name in REQUIRED_FILES if not (package / name).is_file())
    if missing:
        issue("missing_files", ", ".join(missing))

    monitor = package / "monitor"
    manifest_path = monitor / "build-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text("utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be an object")
    except (OSError, ValueError) as error:
        issue("missing_manifest", error)
        manifest = None

    if manifest is not None:
        report["manifest_version"] = manifest.get("version")
        report["core_build_id"] = manifest.get("core_build_id")
        if manifest.get("version") != report["version"]:
            issue("version_mismatch", "{0} != {1}".format(manifest.get("version"), report["version"]))
        hashes = manifest.get("sha256")
        if not isinstance(hashes, dict) or not hashes:
            issue("invalid_manifest", "sha256")
        else:
            report["file_count"] = len(hashes)
            for name, expected in sorted(hashes.items()):
                if not _safe_relative(name):
                    issue("invalid_path", name)
                    continue
                path = monitor / name
                if not path.is_file():
                    issue("missing_file", name)
                elif sha256(path) != expected:
                    issue("tampered", name)
            if manifest.get("core_build_id") and manifest["core_build_id"] != core_build_id(hashes):
                issue("core_build_drift", "manifest core_build_id does not match its file hashes")

    if reference is not None and manifest is not None and isinstance(manifest.get("sha256"), dict):
        source = source_hashes(reference)
        if source is None:
            issue("missing_reference", reference)
        else:
            hashes = manifest["sha256"]
            changed = sorted(name for name, digest in source.items()
                             if name in hashes and hashes[name] != digest)
            added = sorted(name for name in source if name not in hashes)
            if changed:
                issue("runtime_drift", ", ".join(changed))
            if added:
                issue("source_added", ", ".join(added))
            report["drift"] = {"changed": changed, "added": added}

    report["ok"] = not issues
    return report


def format_report(report):
    lines = [
        "Package: {0}".format(report["package"]),
        "Status: {0}".format("ok" if report["ok"] else "failed"),
        "Version: {0}".format(report.get("version")),
        "Core build: {0}".format(report.get("core_build_id")),
        "Python: {0} (supported: {1})".format(
            report["python"]["version"], report["python"]["supported"]),
        "Dependencies: {0}".format(", ".join(
            "{0}={1}".format(name, "ok" if present else "missing")
            for name, present in report["dependencies"].items())),
    ]
    for item in report["issues"]:
        lines.append("- {0}: {1}".format(item["code"], item["detail"]))
    return "\n".join(lines)


def extract_archive(archive, destination):
    """Extract an npm ``.tgz`` and return its package root without path escapes."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle.getmembers():
            if member.isdir():
                continue
            name = Path(member.name)
            if not member.isfile() or name.is_absolute() or ".." in name.parts:
                raise ValueError("unsafe archive member: {0}".format(member.name))
            target = (destination / name).resolve()
            if not target.is_relative_to(base):
                raise ValueError("unsafe archive member: {0}".format(member.name))
            target.parent.mkdir(parents=True, exist_ok=True)
            source = bundle.extractfile(member)
            if source is None:
                raise ValueError("unreadable archive member: {0}".format(member.name))
            with source, open(target, "wb") as stream:
                shutil.copyfileobj(source, stream)
    package = destination / "package"
    return package if package.is_dir() else destination


def install_package(archive, *, profile=None, dsh=None, run=subprocess.run):
    """Install one built archive through the DSH CLI's own plugin command."""
    archive = Path(archive)
    if not archive.is_file():
        raise FileNotFoundError(archive)
    if profile is not None:
        if not isinstance(profile, str) or not profile or profile.startswith("-") \
                or any(char in profile for char in "\0\r\n"):
            raise ValueError("invalid DSH profile name: {0!r}".format(profile))
    executable = dsh or shutil.which("dsh")
    if not executable:
        raise SystemExit("DeepSeek Harness CLI (dsh) not found; pass --dsh or add it to PATH.")
    command = [executable, "plugin"]
    if profile:
        command += ["--profile", profile]
    command += ["add", str(archive)]
    run(command, check=True)
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT)
    parser.add_argument("--install", action="store_true", help="Install the built archive through dsh plugin add.")
    parser.add_argument("--profile", help="DSH profile passed to dsh plugin --profile.")
    parser.add_argument("--dsh", help="Explicit dsh CLI path used by --install.")
    parser.add_argument("--doctor", action="store_true", help="Inspect a package without building it.")
    parser.add_argument("--package", type=Path, help="Package directory or .tgz inspected by --doctor.")
    parser.add_argument("--reference", type=Path, help="Source runtime directory compared by --doctor.")
    parser.add_argument("--json", action="store_true", help="Print the doctor report as JSON.")
    args = parser.parse_args()
    if args.profile and not args.install:
        parser.error("--profile requires --install")

    if args.doctor:
        with tempfile.TemporaryDirectory(prefix="dsh-doctor-") as temporary:
            if args.package is None:
                package = Path(temporary) / "package"
                stage_package(package)
            elif args.package.is_file():
                package = extract_archive(args.package, Path(temporary) / "extract")
            else:
                package = args.package
            reference = args.reference
            if reference is None and (ROOT / "plugin" / "server.py").is_file():
                reference = ROOT / "plugin"
            report = doctor_package(package, reference=reference)
        print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else format_report(report))
        raise SystemExit(0 if report["ok"] else 1)

    preflight_release()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise SystemExit("npm is required to build the plugin.")
    subprocess.run([npm, "run", "build"], cwd=ROOT / "ui-src", check=True)
    with tempfile.TemporaryDirectory(prefix="dsh-codex-monitor-") as temporary:
        package = Path(temporary)
        stage_package(package)
        result = subprocess.run([npm, "pack", "--json", "--pack-destination", str(output)],
                                cwd=package, check=True, stdout=subprocess.PIPE, encoding="utf-8")
    archive = output / json.loads(result.stdout)[0]["filename"]
    with tarfile.open(archive, "r:gz") as bundle:
        missing = {"package/" + name for name in REQUIRED_FILES | {"monitor/build-manifest.json"}}
        missing.difference_update(member.name for member in bundle if member.isfile())
        if missing:
            raise SystemExit("Missing package files: " + ", ".join(sorted(missing)))
    print(f"Packed and verified {archive}")
    if args.install:
        install_package(archive, profile=args.profile, dsh=args.dsh)
        print(f"Installed {archive}" + (f" for profile {args.profile}" if args.profile else ""))


if __name__ == "__main__":
    main()
