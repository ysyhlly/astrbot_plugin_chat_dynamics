"""Persistent recent-image metadata store & bounded local file cache for Chat Dynamics v2."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import os
import socket
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..defaults import (
    DEFAULT_IMAGE_CACHE_MAX_BYTES,
    DEFAULT_IMAGE_CACHE_MAX_FILES,
    DEFAULT_IMAGE_CACHE_MAX_ROWS_PER_UMO,
    DEFAULT_IMAGE_CACHE_TTL_SECONDS,
)
from ..sdk import SQLiteStore

logger = logging.getLogger("chat_dynamics.image_store")

# Consumers take a newest-first slice, then reverse it for chronological display.
_RECENT_ORDER = "created_at DESC, msg_id DESC, attachment_index DESC, rowid DESC"

_MAGIC_EXT: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _guess_ext(data: bytes, content_type: str = "") -> str:
    for magic, ext in _MAGIC_EXT:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    low = (content_type or "").lower()
    if "png" in low:
        return ".png"
    if "gif" in low:
        return ".gif"
    if "webp" in low:
        return ".webp"
    return ".jpg"


def _make_image_id(umo: str, msg_id: str, index: int, ref: str, ts: float) -> str:
    raw = f"{umo}|{msg_id}|{index}|{ref}|{int(ts * 1000)}"
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"img_{digest}"


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_remote_image_url(url: str, *, resolve_dns: bool = True) -> str:
    """Reject non-http(s), localhost, or private/loopback/link-local IP targets (SSRF guard)."""
    clean = str(url or "").strip()
    sp = urlsplit(clean)
    if sp.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported image URL scheme: {sp.scheme or 'empty'}")
    if sp.username or sp.password:
        raise ValueError("Image URL credentials are not allowed.")
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain", "ip6-localhost"} or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Blocked internal image host: {host or 'empty'}")
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if _is_forbidden_ip(ip_literal):
            raise ValueError(f"Blocked non-public image IP: {host}")
        return clean
    if resolve_dns:
        port = sp.port or (443 if sp.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Failed to resolve image host '{host}': {exc}") from exc
        if not infos:
            raise ValueError(f"Image host '{host}' resolved to no addresses.")
        for info in infos:
            addr_raw = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr_raw.split("%", 1)[0])
            except ValueError as exc:
                raise ValueError(f"Unparseable resolved IP '{addr_raw}'") from exc
            if _is_forbidden_ip(resolved_ip):
                raise ValueError(f"Blocked image host '{host}' resolving to non-public IP {resolved_ip}")
    return clean


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_remote_image_url(newurl, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_image_sync(url: str, *, max_bytes: int, timeout: float = 10.0) -> tuple[bytes, str]:
    safe_url = validate_remote_image_url(url, resolve_dns=True)
    req = urllib.request.Request(safe_url, headers={"User-Agent": "AstrBot-ChatDynamics/2.0"})
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:  # noqa: S310
        ctype = str(resp.headers.get("Content-Type") or "")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Image exceeds max cache size ({max_bytes} bytes)")
            chunks.append(chunk)
        return b"".join(chunks), ctype


class RecentImageStore:
    """Stores recent per-UMO chat images in `chat_dynamics.db` with bounded local disk caching."""

    def __init__(
        self,
        store_or_path: SQLiteStore | str | Path,
        *,
        cache_dir: str | Path | None = None,
        retention_seconds: float = DEFAULT_IMAGE_CACHE_TTL_SECONDS,
        max_rows_per_umo: int = DEFAULT_IMAGE_CACHE_MAX_ROWS_PER_UMO,
        max_cache_files: int = DEFAULT_IMAGE_CACHE_MAX_FILES,
        max_image_bytes: int = DEFAULT_IMAGE_CACHE_MAX_BYTES,
    ) -> None:
        if isinstance(store_or_path, SQLiteStore):
            self._store, self._owns_store = store_or_path, False
        else:
            self._store = SQLiteStore(store_or_path, schema_version=1)
            self._store.init()
            self._owns_store = True
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._retention_seconds = max(300.0, float(retention_seconds))
        self._max_rows_per_umo = max(20, int(max_rows_per_umo))
        self._max_cache_files = max(20, int(max_cache_files))
        self._max_image_bytes = max(65536, int(max_image_bytes))
        self._writes_since_prune = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        with self._store.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS recent_images (
                    image_id TEXT PRIMARY KEY,
                    umo TEXT NOT NULL,
                    msg_id TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    topic_id TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL DEFAULT '',
                    sha256 TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    attachment_index INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_recent_images_umo_ts
                    ON recent_images (umo, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_recent_images_umo_msg
                    ON recent_images (umo, msg_id);
                """
            )
            if "attachment_index" not in {r["name"] for r in conn.execute("PRAGMA table_info(recent_images)")}:
                # Old captures were inserted in component order in one executemany.
                conn.execute("ALTER TABLE recent_images ADD COLUMN attachment_index INTEGER NOT NULL DEFAULT 0")
                conn.execute(
                    """
                    WITH positions AS (
                        SELECT rowid AS id, ROW_NUMBER() OVER (
                            PARTITION BY umo, msg_id, created_at ORDER BY rowid
                        ) - 1 AS position FROM recent_images
                    )
                    UPDATE recent_images SET attachment_index = (
                        SELECT position FROM positions WHERE id = recent_images.rowid
                    )
                    """
                )

    def record_message_images(
        self,
        *,
        umo: str,
        msg_id: str,
        user_id: str,
        sender_name: str,
        attachments: list[dict[str, Any]],
        topic_id: str = "",
        timestamp: float | None = None,
        schedule_download: bool = True,
    ) -> list[dict[str, Any]]:
        """Persist image attachments for a message and return enriched attachment dicts with `image_id`."""
        if not umo or not attachments:
            return []
        now = time.time() if timestamp is None else float(timestamp)
        enriched: list[dict[str, Any]] = []
        rows: list[tuple[Any, ...]] = []
        for idx, raw in enumerate(attachments):
            if not isinstance(raw, dict):
                continue
            url = str(raw.get("url") or "").strip()
            fp = str(raw.get("file_path") or "").strip()
            if fp.startswith("file:///"):
                fp = fp[7:] if Path(fp[7:]).exists() else fp[8:]
            elif fp.startswith("file://"):
                fp = fp[7:]
            if not url and not fp and not raw.get("base64") and not raw.get("bytes"):
                continue
            local_fp = fp if (fp and not fp.startswith(("http://", "https://")) and Path(fp).is_file()) else ""
            if not url and fp.startswith(("http://", "https://")):
                url = fp
            img_id = str(raw.get("image_id") or "").strip() or _make_image_id(umo, msg_id, idx, local_fp or url or str(idx), now)
            item = {
                **raw,
                "image_id": img_id,
                "url": url,
                "file_path": local_fp or fp,
                "msg_id": msg_id,
                "user_id": user_id,
                "sender_name": sender_name or user_id,
                "timestamp": now,
                "attachment_index": idx,
            }
            enriched.append(item)
            rows.append((img_id, umo, msg_id, user_id, sender_name or user_id, topic_id, url, local_fp or fp, "", now, idx))
        if not rows:
            return []
        with self._store.transaction() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO recent_images
                (image_id, umo, msg_id, user_id, sender_name, topic_id, source_url, file_path, sha256, created_at, attachment_index)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._writes_since_prune += len(rows)
            if self._writes_since_prune >= 25:
                self._writes_since_prune = 0
                self._prune_locked(conn, umo=umo, now=now)
        if schedule_download and self._cache_dir is not None:
            for item in enriched:
                self.schedule_cache(item["image_id"], url=item.get("url", ""), existing_file_path=item.get("file_path", ""))
        return enriched

    def update_topic(self, umo: str, msg_id: str, topic_id: str) -> None:
        if not umo or not msg_id or not topic_id:
            return
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE recent_images SET topic_id = ? WHERE umo = ? AND msg_id = ?",
                (topic_id, umo, msg_id),
            )

    def update_file_path(self, image_id: str, file_path: str, *, sha256: str = "") -> None:
        if not image_id or not file_path:
            return
        with self._store.transaction() as conn:
            conn.execute(
                "UPDATE recent_images SET file_path = ?, sha256 = COALESCE(NULLIF(?, ''), sha256) WHERE image_id = ?",
                (file_path, sha256, image_id),
            )

    def get_by_ids(self, umo: str, image_ids: list[str]) -> list[dict[str, Any]]:
        clean = [str(i).strip() for i in image_ids if str(i).strip()]
        if not umo or not clean:
            return []
        placeholders = ",".join("?" for _ in clean)
        rows = self._store.fetchall(
            f"SELECT * FROM recent_images WHERE umo = ? AND image_id IN ({placeholders})",
            (umo, *clean),
        )
        by_id = {str(r["image_id"]): self._row_to_dict(r) for r in rows}
        return [by_id[i] for i in clean if i in by_id]

    def get_by_msg_id(self, umo: str, msg_id: str) -> list[dict[str, Any]]:
        if not umo or not msg_id:
            return []
        rows = self._store.fetchall(
            "SELECT * FROM recent_images WHERE umo = ? AND msg_id = ? ORDER BY created_at, attachment_index, rowid",
            (umo, msg_id),
        )
        return [self._row_to_dict(r) for r in rows]

    def list_recent(
        self,
        umo: str,
        *,
        limit: int = 8,
        sender_name: str = "",
        max_age_seconds: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        if not umo:
            return []
        lim = max(1, min(32, int(limit)))
        clauses = ["umo = ?"]
        params: list[Any] = [umo]
        if max_age_seconds is not None and max_age_seconds > 0:
            ref_now = time.time() if now is None else float(now)
            clauses.append("created_at >= ?")
            params.append(ref_now - float(max_age_seconds))
        if sname := (sender_name or "").strip():
            clauses.append("(sender_name LIKE ? OR user_id = ?)")
            params.extend([f"%{sname}%", sname])
        sql = f"SELECT * FROM recent_images WHERE {' AND '.join(clauses)} ORDER BY {_RECENT_ORDER} LIMIT ?"
        params.append(lim)
        rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_dict(r) for r in rows]

    def schedule_cache(self, image_id: str, *, url: str = "", existing_file_path: str = "") -> None:
        if not image_id or self._cache_dir is None:
            return
        if existing_file_path and not existing_file_path.startswith(("http://", "https://")) and Path(existing_file_path).is_file():
            return
        if not url.startswith(("http://", "https://")):
            return
        try:
            validate_remote_image_url(url, resolve_dns=False)
        except ValueError as exc:
            logger.warning("Skipped unsafe image cache URL for %s: %s", image_id, exc)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._cache_url_worker(image_id, url), name=f"img-cache-{image_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _cache_url_worker(self, image_id: str, url: str) -> None:
        if self._cache_dir is None:
            return
        try:
            data, ctype = await asyncio.to_thread(_download_image_sync, url, max_bytes=self._max_image_bytes)
            if not data:
                return
            digest = hashlib.sha256(data).hexdigest()
            ext = _guess_ext(data, ctype)
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            dest = self._cache_dir / f"{image_id}{ext}"
            await asyncio.to_thread(dest.write_bytes, data)
            self.update_file_path(image_id, str(dest), sha256=digest)
            await asyncio.to_thread(self._prune_cache_dir)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Background image cache failed for %s: %s", image_id, exc)

    def _prune_locked(self, conn: Any, *, umo: str, now: float) -> None:
        cutoff = now - self._retention_seconds
        conn.execute("DELETE FROM recent_images WHERE created_at < ?", (cutoff,))
        conn.execute(
            f"""
            DELETE FROM recent_images
            WHERE umo = ? AND image_id NOT IN (
                SELECT image_id FROM recent_images WHERE umo = ? ORDER BY {_RECENT_ORDER} LIMIT ?
            )
            """,
            (umo, umo, self._max_rows_per_umo),
        )

    def _prune_cache_dir(self) -> None:
        if self._cache_dir is None or not self._cache_dir.is_dir():
            return
        now = time.time()
        files: list[tuple[float, Path]] = []
        for entry in self._cache_dir.iterdir():
            if not entry.is_file():
                continue
            try:
                mt = entry.stat().st_mtime
            except OSError:
                continue
            if now - mt > self._retention_seconds:
                with contextlib.suppress(OSError):
                    os.unlink(entry)
            else:
                files.append((mt, entry))
        if len(files) > self._max_cache_files:
            files.sort(key=lambda pair: pair[0])
            for _, stale in files[: len(files) - self._max_cache_files]:
                with contextlib.suppress(OSError):
                    os.unlink(stale)

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "image_id": str(row["image_id"]),
            "umo": str(row["umo"]),
            "msg_id": str(row["msg_id"]),
            "user_id": str(row["user_id"]),
            "sender_name": str(row["sender_name"]),
            "topic_id": str(row["topic_id"]),
            "url": str(row["source_url"]),
            "file_path": str(row["file_path"]),
            "sha256": str(row["sha256"]),
            "timestamp": float(row["created_at"]),
            "attachment_index": int(row["attachment_index"]),
        }

    async def aclose(self) -> None:
        pending = [t for t in list(self._tasks) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        if self._owns_store:
            self._store.close()
