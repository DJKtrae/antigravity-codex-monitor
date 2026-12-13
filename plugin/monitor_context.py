"""Resolve the local Monitor host and data directories."""

import os
from pathlib import PureWindowsPath

if __package__:
    from . import codex_paths
else:
    import codex_paths


LEDGER_NAME = "antigravity-monitor.sqlite"


def resolve() -> dict:
    profile = os.environ.get("DSH_PROFILE", "")
    host = os.environ.get("ANTIGRAVITY_MONITOR_HOST", "").strip().lower()
    if not host:
        host = "dsh" if profile else "antigravity"
    data_mode = (os.environ.get("ANTIGRAVITY_MONITOR_DATA_MODE") or "shared").strip().lower()
    if data_mode not in ("shared", "host", "profile"):
        raise ValueError("ANTIGRAVITY_MONITOR_DATA_MODE must be shared, host or profile")
    return {
        "host": "dsh" if host == "dsh" else "antigravity",
        "profile": profile,
        "codex_home": codex_paths.codex_home(),
        "dsh_home": codex_paths.dsh_home(),
        "data_mode": data_mode,
    }


def ledger_path(context):
    directory = context["codex_home"]
    mode = context["data_mode"]
    if mode != "shared":
        directory = directory / "monitor" / "ledgers" / context["host"]
    if mode == "profile":
        profile = context["profile"] or "default"
        if (profile in (".", "..") or any(c in profile for c in "/\\:\0")
                or (os.name == "nt" and (profile.endswith((" ", ".")) or any(c in profile for c in '<>"|?*')
                                         or (os.path.isreserved(profile) if hasattr(os.path, "isreserved")
                                             else PureWindowsPath(profile).is_reserved())))):
            raise ValueError("DSH_PROFILE must be a valid directory name")
        directory /= profile
    return directory / LEDGER_NAME
