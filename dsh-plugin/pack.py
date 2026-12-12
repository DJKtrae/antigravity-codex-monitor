"""Build the installable DeepSeek Harness bundle from the current Monitor source."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile


PLUGIN = Path(__file__).resolve().parent
ROOT = PLUGIN.parent
REQUIRED_FILES = {
    "package.json", "index.js", "client.js", "cordis.patch.yml",
    "monitor/dashboard_server.py", "monitor/server.py", "monitor/requirements.txt",
    "monitor/ui/app.html", "monitor/scripts/dsh-workspaces.mjs",
    "monitor/skills/monitor-dispatch/SKILL.md",
}


def stage_package(package):
    for name in ("package.json", "index.js", "client.js", "cordis.patch.yml", "README.md"):
        shutil.copy2(PLUGIN / name, package / name)
    shutil.copy2(ROOT / "LICENSE", package / "LICENSE")
    monitor = package / "monitor"
    shutil.copytree(ROOT / "plugin", monitor, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "mcp_config.json", "build-manifest.json"))
    shutil.copy2(ROOT / "requirements.txt", monitor / "requirements.txt")
    for key_file in sorted(REQUIRED_FILES):
        if not (package / key_file).is_file():
            raise FileNotFoundError(package / key_file)
    version = json.loads((package / "package.json").read_text("utf-8"))["version"]
    manifest = {
        "version": version,
        "sha256": {
            path.relative_to(monitor).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(monitor.rglob("*")) if path.is_file()
        },
    }
    (monitor / "build-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT)
    output = parser.parse_args().output.resolve()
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


if __name__ == "__main__":
    main()
