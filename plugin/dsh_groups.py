"""Send monitor-owned sessions to the workspace registry in the DSH desktop process."""
import codecs
import json
import hashlib
import os
from pathlib import Path
import re
import tempfile

if __package__:
    from .monitor_language import localize
    from .codex_paths import dsh_home
    from .dispatch_log import retry_sharing
else:
    from monitor_language import localize
    from codex_paths import dsh_home
    from dispatch_log import retry_sharing


def home():
    return dsh_home(resolve=False)


def atomic_write(path, content):
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        retry_sharing(os.replace, tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def enqueue(session_id, cwd, title):
    if not re.fullmatch(r"session-[A-Za-z0-9_-]{1,128}", session_id or ""):
        return
    pending = home() / "antigravity-monitor" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    payload = dict(session=session_id, cwd=str(cwd), title=title)
    atomic_write(pending / (session_id + ".json"), json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def request_title(workspace_id, previous, title):
    if not re.fullmatch(r"[a-fA-F0-9-]{36}", workspace_id):
        return
    pending = home() / "antigravity-monitor/pending"
    content = json.dumps(dict(workspace=workspace_id, previous=previous, title=title), ensure_ascii=False).encode("utf-8")
    token = hashlib.sha256(content).hexdigest()[:16]
    path = pending / f"name-{workspace_id}-{token}.json"
    try:
        if path.read_bytes() == content:
            return
    except FileNotFoundError:
        pass
    pending.mkdir(parents=True, exist_ok=True)
    atomic_write(path, content)


GROUP_START = "# BEGIN antigravity-codex-monitor workspace groups"
GROUP_END = "# END antigravity-codex-monitor workspace groups"
WORKSPACE_PLUGIN = "./monitor/scripts/dsh-workspaces.mjs"


def insert_desktop_group(text, newline):
    # Locate only the root collection. Keep the user's YAML entries, comments,
    # quoting and encoding intact, even when upgrading an older installation
    # whose Python environment has no YAML parser.
    path = WORKSPACE_PLUGIN
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.lstrip(" \t")
        if re.match(r"---(?=\s|$)", content):
            content = content[3:].lstrip(" \t")
        # A sequence may have an explicit tag and/or an anchor before it.
        content = re.sub(r"^(?:(?:&[^\s,\[\]{}]+|!<[^>]+>|![^\s]*)[ \t]+)*", "", content)
        value = content.strip()
        if not value or value.startswith(("#", "%")) or re.fullmatch(r"(?:&\S+|!\S*)", value):
            offset += len(line)
            continue
        if value.startswith("["):
            # A trailing comma is valid even when the original flow list is empty.
            pos = offset + len(line) - len(content) + 1
            entry = {"id": "codex-monitor", "config": {"workspaceModule": path}}
            addition = newline.join((" " + GROUP_START + " (flow)", json.dumps(entry, ensure_ascii=False) + ",",
                                     GROUP_END + " (flow)", ""))
            return text[:pos] + addition + text[pos:]
        if re.match(r"-(?:\s|$)", value):
            indent = " " * (len(line) - len(content))
            # Keep explicit document boundaries after the new block item.
            end = re.search(r"(?m)^(?:\.\.\.|---)(?=\s|$)", text[offset:])
            pos = offset + end.start() if end else len(text)
            # With an unterminated last line, a new newline could change the
            # value of a trailing YAML block scalar. Insert before the list.
            if not end and not text.endswith("\n"):
                pos = offset
            item = (GROUP_START, indent + "- id: codex-monitor", indent + "  config:",
                    indent + "    workspaceModule: " + json.dumps(path), GROUP_END, "")
            return text[:pos] + newline.join(item) + text[pos:]
        if re.match(r"\.\.\.(?:\s|$)", value):
            break
        raise ValueError(localize("DSH 桌面配置的根节点须为补丁列表，请检查 cordis.patch.yml。"))
    # An empty document (possibly comments or a document header) is an empty
    # patch list. Leave that list in place when the bridge is later removed.
    prefix = text[:offset]
    if prefix and not prefix.endswith("\n"):
        prefix += newline
    return insert_desktop_group(prefix + "[]" + newline + text[offset:], newline)


def desktop_change(enable=True, *, data_home=None):
    profile = (data_home if data_home is not None else home()) / "profiles" / "desktop"
    if not profile.is_dir():
        return False
    patch = profile / "cordis.patch.yml"
    original = patch.read_bytes() if patch.exists() else None
    raw = original or b""
    bom, encoding = next(((b, e) for b, e in ((codecs.BOM_UTF16_LE, "utf-16-le"),
                         (codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF8, "utf-8"))
                         if raw.startswith(b)), (b"", "utf-8"))
    try:
        text = raw[len(bom):].decode(encoding)
    except UnicodeError as exc:
        raise ValueError(localize("请将 DSH 配置保存为 UTF-8 或带 BOM 的 UTF-16：{0}", patch)) from exc
    newline = "\r\n" if "\r\n" in text else "\n"
    start, end = re.escape(GROUP_START), re.escape(GROUP_END)
    clean = re.sub(r"(?m) " + start + r" \(flow\)\r?\n[\s\S]*?^" + end + r" \(flow\)(?:\r?\n|$)", "", text)
    clean = re.sub(r"(?m)^" + start + r"\r?\n[\s\S]*?^" + end + r"(?:\r?\n|$)", "", clean)
    if not enable and clean == text:
        return patch, original, raw
    result = insert_desktop_group(clean, newline) if enable else clean
    if not enable and not any(s.strip() and not s.lstrip().startswith("#") for s in result.splitlines()):
        result = result.rstrip() + newline + "[]" + newline
    return patch, original, bom + result.encode(encoding)


def publish_desktop(change):
    if not change:
        return False
    patch, original, result = change
    if (patch.read_bytes() if patch.exists() else None) != original:
        raise RuntimeError(localize("DSH 配置在安装期间发生了变化，请重试：{0}", patch))
    if result != (original or b""):
        atomic_write(patch, result)
    return True


def configure_desktop(_legacy_plugin=None, enable=True, *, data_home=None):
    return publish_desktop(desktop_change(enable, data_home=data_home))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Manage the legacy Monitor workspace section in a DSH desktop profile.")
    parser.add_argument("--remove-legacy", action="store_true", required=True)
    configure_desktop(enable=False)
