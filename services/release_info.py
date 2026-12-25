"""Report the installed series fingerprints without exposing config, paths or messages."""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

SERIES = ("chat_dynamics", "dynamics_memory", "dynamics_world", "visual_media", "steam_monitor", "game_wiki")


def fingerprint(root: Path) -> str:
    """Hash logical source paths and bytes, excluding mutable data and old front-end chunks."""
    digest = hashlib.sha256()
    for f in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = f.relative_to(root)
        if not f.is_file() or f.is_symlink() or any(part in ("pages", "web_dist", "__pycache__", "data") for part in rel.parts):
            continue
        if f.suffix != ".py" and rel.as_posix() not in {"metadata.yaml", "config_schema.json", "_conf_schema.json"}:
            continue
        digest.update(rel.as_posix().encode("utf-8") + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return digest.hexdigest()[:12]


def _panel(folder: Path, manifest: dict) -> dict:
    directory = folder / "pages" / "dynamics"
    if not directory.is_dir():
        directory = folder / "web_dist"
    index = directory / "index.html"
    if not index.is_file() or index.is_symlink():
        return {"status": "missing"}
    html = index.read_text("utf-8-sig")
    refs = set(re.findall(r'(?:src|href)=["\'](?:\./)?assets/([a-zA-Z0-9_.-]+)["\']', html))
    entries = sorted(ref for ref in refs if ref.startswith("index-") and ref.endswith(".js"))
    shipped = {key.split("/")[-1] for key in manifest if key.startswith("pages/dynamics/assets/")}
    available = {path.name for path in (directory / "assets").glob("*") if path.is_file() and not path.is_symlink()}
    return {"status": "ok" if len(entries) == 1 and refs <= available else "incomplete",
            "entry": entries[0] if len(entries) == 1 else "", "references": len(refs),
            "missing": len(refs - available), "unreferenced": len(available - refs - shipped),
            "index_sha256": hashlib.sha256(index.read_bytes()).hexdigest()[:12]}


def _release(folder: Path) -> dict:
    raw = (folder / "metadata.yaml").read_text("utf-8-sig")
    version = re.search(r"(?m)^version:\s*v?([^\s]+)", raw)
    marker = folder / "_build.json"
    summary = {"version": version[1] if version else "", "verified": None}
    expected = {}
    if marker.is_file() and not marker.is_symlink():
        info = json.loads(marker.read_text("utf-8-sig"))
        if not isinstance(info, dict) or not isinstance(info.get("files"), dict):
            raise ValueError("Invalid release manifest")
        expected = info["files"]
        if len(expected) > 8192:
            raise ValueError("Invalid file count")
        missing = changed = 0
        for name, digest in expected.items():
            dest = folder / name
            if not dest.resolve().is_relative_to(folder.resolve()) or not dest.is_file() or dest.is_symlink():
                missing += 1
            elif hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
                changed += 1
        verified = (not missing and not changed and bool(expected) and info.get("module") == folder.name
                    and summary["version"] == info.get("version"))
        summary.update(build_id=info.get("build_id", ""), verified=verified, missing=missing, changed=changed,
                       files=len(expected), image_host=str(info.get("image_host") or ""),
                       tested_hosts=info.get("tested_hosts", []))
    if folder.name.removeprefix("astrbot_plugin_") == "chat_dynamics":
        summary["panel"] = _panel(folder, expected)
    return summary


@lru_cache(maxsize=1)
def runtime_build() -> dict[str, Any]:
    """Snapshot the on-disk backend once after load. The Web entry is inspected separately."""
    try:
        from astrbot import __version__ as host
    except ImportError:
        host = ""
    core = Path(__file__).resolve().parents[1]
    prefix = "astrbot_plugin_" if core.name.startswith("astrbot_plugin_") else ""
    result: dict[str, Any] = {"host": str(host), "modules": {}}
    for name in SERIES:
        folder = core.parent / (prefix + name)
        if not (folder / "metadata.yaml").is_file() or folder.is_symlink():
            continue
        try:
            schema = json.loads((folder / "config_schema.json").read_text(encoding="utf-8-sig"))
            fields = [item for group in schema["groups"] for item in group["items"]]
            result["modules"][name] = {
                "fingerprint": fingerprint(folder), "fields": len(fields), **_release(folder),
                "planned": sum(bool(item.get("planned")) for item in fields),
            }
        except (OSError, ValueError, TypeError, KeyError):
            result["modules"][name] = {"fingerprint": "unknown"}
    return result
