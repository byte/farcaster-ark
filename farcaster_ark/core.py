#!/usr/bin/env python3
"""Create, resume, and verify local Farcaster account archives.

Farcaster Ark has no third-party Python dependencies and uses Neynar's HTTP APIs.
API keys are sent only to Neynar; media hosts never receive the key.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import http.client
import ipaddress
import json
import math
import mimetypes
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterable
import urllib.error
import urllib.parse
import urllib.request


VERSION = "0.1.0"
TOOL_NAME = "farcaster-ark"
SNAPCHAIN_BASE = "https://snapchain-api.neynar.com"
API_BASE = "https://api.neynar.com"
DEFAULT_MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MEDIA_PREFIXES = ("image/", "video/", "audio/")
MEDIA_TYPES = {"application/pdf"}
STREAM_TYPES = {
    "application/dash+xml",
    "application/mpegurl",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
}
STREAM_SUFFIXES = {".m3u8", ".mpd"}
MEDIA_SUFFIXES = {
    ".avif", ".bmp", ".gif", ".heic", ".heif", ".jpeg", ".jpg", ".m4a",
    ".m4v", ".mov", ".mp3", ".mp4", ".mpeg", ".ogg", ".pdf", ".png",
    ".svg", ".webm", ".webp", ".wav",
}
CONTENT_TYPE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/svg+xml": ".svg",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "application/pdf": ".pdf",
}


class BackupError(RuntimeError):
    pass


def confined_path(root: Path, relative: str) -> Path:
    """Resolve a manifest path while preventing traversal outside ``root``."""
    if not relative or Path(relative).is_absolute():
        raise BackupError(f"Unsafe archive path: {relative!r}")
    resolved_root = root.resolve()
    resolved = (resolved_root / relative).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as error:
        raise BackupError(f"Archive path escapes its root: {relative!r}") from error
    return resolved


def validate_public_media_url(url: str) -> None:
    """Reject media URLs that can reach local or otherwise non-public networks."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BackupError("media URL must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise BackupError("media URL must not contain credentials")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise BackupError("media URL resolves to a local host")
    try:
        addresses = {ipaddress.ip_address(hostname)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(item[4][0])
                for item in socket.getaddrinfo(
                    hostname,
                    parsed.port or (443 if parsed.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
            }
        except socket.gaierror as error:
            raise BackupError(f"media host did not resolve: {hostname}") from error
    if not addresses or any(not address.is_global for address in addresses):
        raise BackupError("media URL resolves to a non-public network address")


class PublicMediaRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect before urllib follows it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        validate_public_media_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_z(value: dt.datetime | None = None) -> str:
    value = value or utc_now()
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def log(message: str) -> None:
    print(f"[{iso_z()}] {message}", flush=True)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def clean_content_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def suffix_for(content_type: str, url: str) -> str:
    if content_type in CONTENT_TYPE_EXTENSIONS:
        return CONTENT_TYPE_EXTENSIONS[content_type]
    guessed = mimetypes.guess_extension(content_type) if content_type else None
    if guessed:
        return guessed
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return suffix if suffix in MEDIA_SUFFIXES else ".bin"


def appears_media(content_type: str, url: str) -> bool:
    if content_type.startswith(MEDIA_PREFIXES) or content_type in MEDIA_TYPES:
        return True
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return content_type in {"", "application/octet-stream"} and suffix in MEDIA_SUFFIXES


def appears_stream_manifest(content_type: str, url: str) -> bool:
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return content_type in STREAM_TYPES or suffix in STREAM_SUFFIXES


def normalize_url(value: str) -> str | None:
    value = value.strip().rstrip(".,;:!?)]}")
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    # Old embeds sometimes contain spaces or non-ASCII characters. Preserve
    # already-escaped bytes while making the URL safe for an HTTP request.
    path = urllib.parse.quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(parsed.query, safe="=&%/:?@,+;!$'()*-._~")
    fragment = urllib.parse.quote(parsed.fragment, safe="=&%/:?@,+;!$'()*-._~")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, fragment))


def urls_in_tree(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for nested in value.values():
            yield from urls_in_tree(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from urls_in_tree(nested)
    elif isinstance(value, str):
        candidate = normalize_url(value)
        if candidate:
            yield candidate


def cast_media_urls(cast: dict[str, Any]) -> set[str]:
    urls: set[str] = set()
    body = cast.get("data", {}).get("castAddBody", {})
    for embed in body.get("embeds", []):
        urls.update(urls_in_tree(embed))
    for value in body.get("embedsDeprecated", []):
        candidate = normalize_url(value) if isinstance(value, str) else None
        if candidate:
            urls.add(candidate)
    text = body.get("text", "")
    if isinstance(text, str):
        for match in URL_RE.findall(text):
            candidate = normalize_url(match)
            if candidate:
                urls.add(candidate)
    return urls


def enriched_cast_media_urls(cast: dict[str, Any]) -> set[str]:
    urls: set[str] = set()
    for embed in cast.get("embeds", []):
        urls.update(urls_in_tree(embed))
    text = cast.get("text", "")
    if isinstance(text, str):
        for match in URL_RE.findall(text):
            candidate = normalize_url(match)
            if candidate:
                urls.add(candidate)
    return urls


class NeynarClient:
    def __init__(self, api_key: str, timeout: float = 45.0, retries: int = 5):
        self.api_key = api_key
        self.timeout = timeout
        self.retries = retries
        self.request_attempts = 0
        self.attempts_by_path: dict[str, int] = {}

    def get(self, base: str, path: str, params: dict[str, Any] | None = None) -> Any:
        encoded = urllib.parse.urlencode(
            [(key, value) for key, value in (params or {}).items() if value is not None]
        )
        url = f"{base}{path}" + (f"?{encoded}" if encoded else "")
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"{TOOL_NAME}/{VERSION}",
                "x-api-key": self.api_key,
            },
        )
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            self.request_attempts += 1
            self.attempts_by_path[path] = self.attempts_by_path.get(path, 0) + 1
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                body = error.read(4096).decode("utf-8", "replace")
                if error.code not in {429, 500, 502, 503, 504} or attempt == self.retries:
                    raise BackupError(f"Neynar HTTP {error.code} for {path}: {body}") from error
                retry_after = error.headers.get("Retry-After")
                delay = min(float(retry_after), 30.0) if retry_after and retry_after.isdigit() else min(2**attempt, 30)
                last_error = error
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
                if attempt == self.retries:
                    raise BackupError(f"Neynar request failed for {path}: {error}") from error
                delay = min(2**attempt, 30)
                last_error = error
            time.sleep(delay)
        raise BackupError(f"Neynar request failed for {path}: {last_error}")


def write_paginated_jsonl(
    client: NeynarClient,
    destination: Path,
    *,
    base: str,
    path: str,
    params: dict[str, Any],
    item_key: str,
    next_path: tuple[str, ...],
    cursor_param: str,
    on_item: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    items = 0
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            while True:
                page_params = dict(params)
                if cursor:
                    page_params[cursor_param] = cursor
                payload = client.get(base, path, page_params)
                page_items = payload.get(item_key)
                if not isinstance(page_items, list):
                    raise BackupError(f"Unexpected response from {path}: missing {item_key!r} list")
                pages += 1
                for item in page_items:
                    handle.write(json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n")
                    items += 1
                    if on_item and isinstance(item, dict):
                        on_item(item)
                next_value: Any = payload
                for key in next_path:
                    next_value = next_value.get(key) if isinstance(next_value, dict) else None
                cursor = next_value if isinstance(next_value, str) and next_value else None
                if not cursor:
                    break
                if cursor in seen_cursors:
                    requested_size = params.get("pageSize") or params.get("limit")
                    if isinstance(requested_size, int) and len(page_items) < requested_size:
                        log(
                            f"Warning: {path} repeated its cursor after a short final page; "
                            "treating the page as complete"
                        )
                        break
                    raise BackupError(f"Pagination cursor repeated for {path} before a complete final page")
                seen_cursors.add(cursor)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        raise
    return {"calls": pages, "items": items}


class MediaMirror:
    def __init__(
        self,
        archive_root: Path,
        *,
        workers: int,
        max_bytes: int,
        refresh: bool,
        timeout: float = 60.0,
        allow_private_hosts: bool = False,
    ):
        self.root = archive_root
        self.media_root = archive_root / "media"
        self.blob_root = self.media_root / "blobs"
        self.index_path = self.media_root / "index.json"
        self.workers = workers
        self.max_bytes = max_bytes
        self.refresh = refresh
        self.timeout = timeout
        self.allow_private_hosts = allow_private_hosts
        self.public_opener = urllib.request.build_opener(PublicMediaRedirectHandler())
        self.ffmpeg = shutil.which("ffmpeg")
        if not self.ffmpeg:
            for candidate in ("/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"):
                if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                    self.ffmpeg = candidate
                    break
        self.index: dict[str, dict[str, Any]] = {}
        if self.index_path.exists():
            try:
                loaded = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.index = loaded
            except (OSError, json.JSONDecodeError) as error:
                raise BackupError(f"Cannot read media index {self.index_path}: {error}") from error

    def _cached(self, url: str, contexts: list[str]) -> dict[str, Any] | None:
        record = self.index.get(url)
        if self.refresh or not record:
            return None
        relative = record.get("path")
        if not isinstance(relative, str) or not (self.root / relative).is_file():
            return None
        result = dict(record)
        result.update({"url": url, "contexts": contexts, "status": "cached"})
        return result

    def _download(self, url: str, contexts: list[str]) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "image/*, video/*, audio/*, application/pdf;q=0.9, */*;q=0.1",
                "User-Agent": f"{TOOL_NAME}/{VERSION}",
            },
        )
        try:
            if self.allow_private_hosts:
                response_context = urllib.request.urlopen(request, timeout=self.timeout)
            else:
                validate_public_media_url(url)
                response_context = self.public_opener.open(request, timeout=self.timeout)
            with response_context as response:
                content_type = clean_content_type(response.headers.get("Content-Type"))
                final_url = response.geturl()
                if appears_stream_manifest(content_type, final_url):
                    return self._download_stream(url, final_url, contexts, content_type)
                if not appears_media(content_type, final_url):
                    return {
                        "url": url,
                        "final_url": final_url,
                        "contexts": contexts,
                        "status": "not_media",
                        "content_type": content_type,
                    }
                length = response.headers.get("Content-Length")
                if self.max_bytes and length and length.isdigit() and int(length) > self.max_bytes:
                    return {
                        "url": url,
                        "final_url": final_url,
                        "contexts": contexts,
                        "status": "too_large",
                        "content_type": content_type,
                        "reported_bytes": int(length),
                    }
                self.media_root.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".media-", dir=self.media_root)
                digest = hashlib.sha256()
                total = 0
                try:
                    with os.fdopen(fd, "wb") as handle:
                        while True:
                            chunk = response.read(1024 * 1024)
                            if not chunk:
                                break
                            total += len(chunk)
                            if self.max_bytes and total > self.max_bytes:
                                raise BackupError(f"media exceeds {self.max_bytes} bytes")
                            digest.update(chunk)
                            handle.write(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    sha256 = digest.hexdigest()
                    suffix = suffix_for(content_type, final_url)
                    relative = Path("media") / "blobs" / sha256[:2] / f"{sha256}{suffix}"
                    destination = self.root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        os.unlink(temporary)
                    else:
                        os.replace(temporary, destination)
                    return {
                        "url": url,
                        "final_url": final_url,
                        "contexts": contexts,
                        "status": "downloaded",
                        "content_type": content_type,
                        "bytes": total,
                        "sha256": sha256,
                        "path": relative.as_posix(),
                        "etag": response.headers.get("ETag"),
                        "last_modified": response.headers.get("Last-Modified"),
                        "archived_at": iso_z(),
                    }
                except BaseException:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary)
                    raise
        except BackupError as error:
            status = "too_large" if "exceeds" in str(error) else "blocked"
            return {"url": url, "contexts": contexts, "status": status, "error": str(error)}
        except urllib.error.HTTPError as error:
            return {"url": url, "contexts": contexts, "status": "error", "error": f"HTTP {error.code}"}
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            ValueError,
            UnicodeError,
            http.client.InvalidURL,
        ) as error:
            return {"url": url, "contexts": contexts, "status": "error", "error": str(error)}

    def _download_stream(
        self,
        url: str,
        final_url: str,
        contexts: list[str],
        source_content_type: str,
    ) -> dict[str, Any]:
        if not self.ffmpeg:
            return {
                "url": url,
                "final_url": final_url,
                "contexts": contexts,
                "status": "stream_requires_ffmpeg",
                "content_type": source_content_type,
            }
        self.media_root.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".stream-", suffix=".mkv", dir=self.media_root)
        os.close(fd)
        command = [
            self.ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "http,https,tcp,tls,crypto",
            "-i",
            final_url,
            "-map",
            "0",
            "-c",
            "copy",
            temporary,
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=max(600.0, self.timeout * 20),
                check=False,
            )
            if completed.returncode != 0:
                return {
                    "url": url,
                    "final_url": final_url,
                    "contexts": contexts,
                    "status": "error",
                    "content_type": source_content_type,
                    "error": f"ffmpeg failed with exit code {completed.returncode}",
                }
            total = Path(temporary).stat().st_size
            if self.max_bytes and total > self.max_bytes:
                return {
                    "url": url,
                    "final_url": final_url,
                    "contexts": contexts,
                    "status": "too_large",
                    "content_type": source_content_type,
                    "bytes": total,
                }
            sha256 = sha256_file(Path(temporary))
            relative = Path("media") / "blobs" / sha256[:2] / f"{sha256}.mkv"
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                os.unlink(temporary)
            else:
                os.replace(temporary, destination)
            return {
                "url": url,
                "final_url": final_url,
                "contexts": contexts,
                "status": "downloaded",
                "content_type": "video/x-matroska",
                "source_content_type": source_content_type,
                "bytes": total,
                "sha256": sha256,
                "path": relative.as_posix(),
                "archived_at": iso_z(),
                "stream_capture": "ffmpeg stream copy",
            }
        except (OSError, subprocess.TimeoutExpired) as error:
            return {
                "url": url,
                "final_url": final_url,
                "contexts": contexts,
                "status": "error",
                "content_type": source_content_type,
                "error": type(error).__name__,
            }
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    def mirror(self, candidates: dict[str, set[str]], manifest_path: Path) -> dict[str, int]:
        results: list[dict[str, Any]] = []
        pending: list[tuple[str, list[str]]] = []
        journal_path = manifest_path.parent / ".media-journal.jsonl"
        journal: dict[str, dict[str, Any]] = {}
        if journal_path.is_file():
            for line in journal_path.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("url"), str):
                    journal[item["url"]] = item
        for url in sorted(candidates):
            contexts = sorted(candidates[url])
            cached = self._cached(url, contexts)
            if cached:
                results.append(cached)
            elif url in journal:
                recovered = dict(journal[url])
                relative = recovered.get("path")
                if relative and not (self.root / relative).is_file():
                    pending.append((url, contexts))
                    continue
                recovered["contexts"] = contexts
                results.append(recovered)
            else:
                pending.append((url, contexts))

        if pending:
            log(f"Downloading/probing {len(pending)} new media URL(s) with {self.workers} worker(s)")
            journal_path.parent.mkdir(parents=True, exist_ok=True)
            with journal_path.open("a", encoding="utf-8", newline="\n") as journal_handle:
                with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as executor:
                    futures = {
                        executor.submit(self._download, url, contexts): (url, contexts)
                        for url, contexts in pending
                    }
                    for future in concurrent.futures.as_completed(futures):
                        url, contexts = futures[future]
                        try:
                            result = future.result()
                        except Exception as error:
                            result = {
                                "url": url,
                                "contexts": contexts,
                                "status": "error",
                                "error": f"{type(error).__name__}: {error}",
                            }
                        results.append(result)
                        journal_handle.write(
                            json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n"
                        )
                        journal_handle.flush()

        results.sort(key=lambda item: item["url"])
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            manifest_path,
            "".join(json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n" for item in results),
        )
        for item in results:
            if item["status"] in {"downloaded", "cached"} and item.get("sha256"):
                stored = {key: value for key, value in item.items() if key not in {"contexts", "status", "url"}}
                self.index[item["url"]] = stored
        atomic_write_json(self.index_path, self.index)
        with contextlib.suppress(FileNotFoundError):
            journal_path.unlink()
        counts: dict[str, int] = {}
        for item in results:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return counts


def add_media(candidates: dict[str, set[str]], url: str, context: str) -> None:
    candidate = normalize_url(url)
    if candidate:
        candidates.setdefault(candidate, set()).add(context)


def resolve_identity(client: NeynarClient, username: str, fid: int | None) -> tuple[int, dict[str, Any]]:
    if fid is None:
        proof = client.get(SNAPCHAIN_BASE, "/v1/userNameProofByName", {"name": username})
        resolved = proof.get("fid")
        if not isinstance(resolved, int) or resolved < 1:
            raise BackupError(f"Could not resolve @{username} to an FID")
        fid = resolved
    else:
        proof = client.get(SNAPCHAIN_BASE, "/v1/userNameProofByName", {"name": username})
        proof_fid = proof.get("fid")
        if proof_fid != fid:
            raise BackupError(f"@{username} resolves to FID {proof_fid}, not requested FID {fid}")
    return fid, proof


def checksum_snapshot(snapshot: Path) -> None:
    lines: list[str] = []
    for path in sorted(p for p in snapshot.rglob("*") if p.is_file() and p.name != "SHA256SUMS"):
        relative = path.relative_to(snapshot).as_posix()
        lines.append(f"{sha256_file(path)}  {relative}\n")
    atomic_write_text(snapshot / "SHA256SUMS", "".join(lines))


def iter_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as error:
                raise BackupError(f"Malformed JSON in {path} line {line_number}") from error
            if isinstance(item, dict):
                yield item


def line_count(path: Path) -> int:
    with path.open("rb") as handle:
        return sum(1 for line in handle if line.strip())


def latest_manifest(root: Path) -> tuple[Path, dict[str, Any]] | None:
    latest = root / "LATEST"
    if not latest.is_file():
        return None
    snapshot = resolve_snapshot(root, "latest")
    manifest_path = snapshot / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise BackupError(f"Cannot read previous manifest {manifest_path}: {error}") from error
    if not isinstance(manifest, dict):
        raise BackupError(f"Previous manifest is not a JSON object: {manifest_path}")
    return snapshot, manifest


def estimate_from_manifest(manifest: dict[str, Any], protocol_only: bool = False) -> int | None:
    api_stats = manifest.get("api_stats")
    if isinstance(api_stats, dict):
        estimate = 0
        found = False
        for name, item in api_stats.items():
            if protocol_only and name in {"enriched_casts", "followers"}:
                continue
            if not isinstance(item, dict):
                continue
            calls = item.get("calls")
            credits = item.get("credits_per_call")
            if isinstance(calls, int) and isinstance(credits, int):
                estimate += calls * credits
                found = True
        if found:
            return estimate
    value = manifest.get("estimated_known_neynar_credits")
    return value if isinstance(value, int) and not protocol_only else None


def estimate_command(args: argparse.Namespace) -> bool:
    root = args.output.expanduser().resolve()
    previous = latest_manifest(root)
    if not previous:
        raise BackupError(f"No completed snapshot is available in {root}; cannot estimate a first run")
    snapshot, manifest = previous
    estimate = estimate_from_manifest(manifest, args.protocol_only)
    if estimate is None:
        raise BackupError(f"Snapshot {snapshot.name} does not contain a usable credit estimate")
    mode = "protocol-only" if args.protocol_only else "full"
    print(
        f"Estimated known-minimum Neynar credits for the next {mode} run: {estimate} "
        f"(based on snapshot {snapshot.name})"
    )
    return True


def launchd_command(args: argparse.Namespace) -> bool:
    username = args.username.removeprefix("@").strip()
    if not username:
        raise BackupError("username cannot be empty")
    executable_value = args.executable or shutil.which(TOOL_NAME)
    if not executable_value:
        raise BackupError(
            "Cannot find the farcaster-ark executable; pass its absolute path with --executable"
        )
    executable = Path(executable_value).expanduser().resolve()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise BackupError(f"Farcaster Ark executable is not runnable: {executable}")
    archive = args.output.expanduser().resolve()
    key_file = args.api_key_file.expanduser().resolve()
    if not key_file.is_file():
        raise BackupError(f"Neynar API key file does not exist: {key_file}")
    if stat.S_IMODE(key_file.stat().st_mode) & 0o077:
        raise BackupError(f"API key file {key_file} is not private; run chmod 600 on it")
    safe_username = re.sub(r"[^A-Za-z0-9_.-]+", "-", username).strip("-") or "account"
    label = f"dev.farcaster-ark.{safe_username}.monthly"
    logs = Path("~/Library/Logs").expanduser()
    program_arguments = [
        str(executable),
        "backup",
        username,
        "--output",
        str(archive),
        "--api-key-file",
        str(key_file),
    ]
    if args.protocol_only:
        program_arguments.append("--protocol-only")
    if args.credit_budget is not None:
        program_arguments.extend(["--credit-budget", str(args.credit_budget)])
    plist = {
        "Label": label,
        "ProgramArguments": program_arguments,
        "StartCalendarInterval": {"Day": args.day, "Hour": args.hour, "Minute": 0},
        "StandardOutPath": str(logs / f"farcaster-ark-{safe_username}.log"),
        "StandardErrorPath": str(logs / f"farcaster-ark-{safe_username}.error.log"),
    }
    text = plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")
    if args.install:
        destination = Path(f"~/Library/LaunchAgents/{label}.plist").expanduser()
        atomic_write_text(destination, text)
        print(f"Installed {destination}")
        print(f'Load it with: launchctl bootstrap "gui/$(id -u)" "{destination}"')
    else:
        sys.stdout.write(text)
    return True


@contextlib.contextmanager
def exclusive_archive_lock(root: Path) -> Iterable[None]:
    lock_handle = (root / ".backup.lock").open("a+")
    try:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BackupError(f"Another backup is already running for {root}") from error
        yield
    finally:
        lock_handle.close()


def archive_backup(args: argparse.Namespace) -> Path:
    root = args.output.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    previous = latest_manifest(root)
    estimate = estimate_from_manifest(previous[1], args.protocol_only) if previous else None
    if estimate is not None:
        log(
            f"Previous snapshot projects a known-minimum of about {estimate} Neynar credits "
            f"for this {'protocol-only' if args.protocol_only else 'full'} run"
        )
    if args.credit_budget is not None:
        if estimate is None:
            raise BackupError(
                "Cannot enforce --credit-budget without a previous completed snapshot; "
                "run once without the budget (using --protocol-only if desired)"
            )
        if estimate > args.credit_budget:
            raise BackupError(
                f"Projected known-minimum Neynar credits ({estimate}) exceed "
                f"--credit-budget ({args.credit_budget})"
            )
    with exclusive_archive_lock(root):
        return archive_backup_locked(args, root)


def archive_backup_locked(args: argparse.Namespace, root: Path) -> Path:

    started = utc_now()
    snapshot_id = started.strftime("%Y-%m-%dT%H%M%SZ")
    snapshots = root / "snapshots"
    stage = snapshots / f".{snapshot_id}.in-progress"
    final = snapshots / snapshot_id
    if stage.exists() or final.exists():
        raise BackupError(f"Snapshot path already exists for {snapshot_id}; retry in a moment")
    stage.mkdir(parents=True)
    atomic_write_json(
        stage / "run-config.json",
        {
            "tool": TOOL_NAME,
            "tool_version": VERSION,
            "username": args.username,
            "protocol_only": args.protocol_only,
            "skip_media": args.skip_media,
        },
    )

    client = NeynarClient(args.api_key, timeout=args.timeout, retries=args.retries)
    api_stats: dict[str, dict[str, Any]] = {}
    candidates: dict[str, set[str]] = {}

    try:
        log(f"Resolving @{args.username}")
        fid, proof = resolve_identity(client, args.username, args.fid)
        atomic_write_json(stage / "account" / "resolved-username-proof.json", proof)
        api_stats["resolve_username"] = {"calls": 1, "items": 1, "credits_per_call": 2}

        profile_payload = client.get(API_BASE, "/v2/farcaster/user/bulk", {"fids": fid})
        users = profile_payload.get("users", [])
        if not users or users[0].get("fid") != fid:
            raise BackupError(f"Neynar did not return profile data for FID {fid}")
        profile = users[0]
        atomic_write_json(stage / "account" / "profile.json", profile_payload)
        api_stats["profile"] = {"calls": 1, "items": len(users), "credits_per_call": len(users)}
        profile_details = profile.get("profile") or {}
        banner = profile_details.get("banner") or {}
        for value in (profile.get("pfp_url"), banner.get("url")):
            if isinstance(value, str):
                add_media(candidates, value, "profile")

        raw_specs = [
            ("casts", "/v1/castsByFid", {"fid": fid, "pageSize": args.page_size}, 200, cast_media_urls),
            ("likes", "/v1/reactionsByFid", {"fid": fid, "reaction_type": "Like", "pageSize": args.page_size}, 200, None),
            ("recasts", "/v1/reactionsByFid", {"fid": fid, "reaction_type": "Recast", "pageSize": args.page_size}, 200, None),
            ("following", "/v1/linksByFid", {"fid": fid, "link_type": "follow", "pageSize": args.page_size}, 200, None),
            ("mentions", "/v1/castsByMention", {"fid": fid, "pageSize": args.page_size}, 200, None),
            ("user-data", "/v1/userDataByFid", {"fid": fid, "pageSize": args.page_size}, 1, None),
            ("verifications", "/v1/verificationsByFid", {"fid": fid, "pageSize": args.page_size}, 5, None),
        ]
        for name, path, params, credits, extractor in raw_specs:
            log(f"Snapshotting {name}")

            def on_item(item: dict[str, Any], source: str = name, extract: Any = extractor) -> None:
                if extract:
                    for url in extract(item):
                        add_media(candidates, url, source)
                if source == "user-data":
                    body = item.get("data", {}).get("userDataBody", {})
                    if body.get("type") == "USER_DATA_TYPE_PFP" and isinstance(body.get("value"), str):
                        add_media(candidates, body["value"], source)

            stats = write_paginated_jsonl(
                client,
                stage / "protocol" / f"{name}.jsonl",
                base=SNAPCHAIN_BASE,
                path=path,
                params=params,
                item_key="messages",
                next_path=("nextPageToken",),
                cursor_param="pageToken",
                on_item=on_item,
            )
            stats["credits_per_call"] = credits
            api_stats[name] = stats

        username_proofs = client.get(SNAPCHAIN_BASE, "/v1/userNameProofsByFid", {"fid": fid})
        atomic_write_json(stage / "protocol" / "username-proofs.json", username_proofs)
        api_stats["username_proofs"] = {
            "calls": 1,
            "items": len(username_proofs.get("proofs", [])),
            "credits_per_call": 2,
        }

        storage = client.get(SNAPCHAIN_BASE, "/v1/storageLimitsByFid", {"fid": fid})
        atomic_write_json(stage / "protocol" / "storage-limits.json", storage)
        api_stats["storage_limits"] = {"calls": 1, "items": len(storage.get("limits", [])), "credits_per_call": 5}

        onchain: dict[str, Any] = {}
        for event_type in (
            "EVENT_TYPE_ID_REGISTER",
            "EVENT_TYPE_SIGNER",
            "EVENT_TYPE_SIGNER_MIGRATED",
            "EVENT_TYPE_STORAGE_RENT",
        ):
            onchain[event_type] = client.get(
                SNAPCHAIN_BASE,
                "/v1/onChainEventsByFid",
                {"fid": fid, "event_type": event_type},
            )
        atomic_write_json(stage / "protocol" / "onchain-events.json", onchain)
        api_stats["onchain_events"] = {
            "calls": 4,
            "items": sum(len(value.get("events", [])) for value in onchain.values()),
            "credits_per_call": None,
            "note": "Neynar's public credits table does not list this endpoint",
        }

        if args.protocol_only:
            log("Skipping enriched casts and v2 followers in protocol-only mode")
            atomic_write_text(stage / "neynar" / "casts.jsonl", "")
            atomic_write_text(stage / "neynar" / "followers.jsonl", "")
            api_stats["enriched_casts"] = {
                "calls": 0,
                "items": 0,
                "credits_per_call": 4,
                "skipped_by_option": True,
            }
            api_stats["followers"] = {
                "calls": 0,
                "items": 0,
                "credits_per_call": None,
                "skipped_by_option": True,
            }
        else:
            log("Snapshotting enriched cast views")

            def enriched_item(item: dict[str, Any]) -> None:
                cast_hash = item.get("hash", "unknown")
                for url in enriched_cast_media_urls(item):
                    add_media(candidates, url, f"enriched-cast:{cast_hash}")

            enriched_stats = write_paginated_jsonl(
                client,
                stage / "neynar" / "casts.jsonl",
                base=API_BASE,
                path="/v2/farcaster/feed/user/casts/",
                params={"fid": fid, "limit": min(args.enriched_page_size, 150), "include_replies": "true"},
                item_key="casts",
                next_path=("next", "cursor"),
                cursor_param="cursor",
                on_item=enriched_item,
            )
            enriched_stats.update(
                {"credits_per_call": 4, "note": "estimated from Neynar feed endpoint pricing"}
            )
            api_stats["enriched_casts"] = enriched_stats

            log("Snapshotting current followers through Neynar v2")
            follower_stats = write_paginated_jsonl(
                client,
                stage / "neynar" / "followers.jsonl",
                base=API_BASE,
                path="/v2/farcaster/followers/",
                params={"fid": fid, "limit": 100, "sort_type": "desc_chron"},
                item_key="users",
                next_path=("next", "cursor"),
                cursor_param="cursor",
            )
            follower_stats.update(
                {
                    "credits_per_call": None,
                    "note": "v2 used because the raw incoming-link endpoint can repeat cursors",
                }
            )
            api_stats["followers"] = follower_stats

        media_stats: dict[str, int]
        if args.skip_media:
            media_stats = {"skipped_by_option": len(candidates)}
            atomic_write_text(stage / "media-manifest.jsonl", "")
        else:
            mirror = MediaMirror(
                root,
                workers=args.media_workers,
                max_bytes=args.max_media_bytes,
                refresh=args.refresh_media,
                timeout=args.media_timeout,
                allow_private_hosts=args.allow_private_media_hosts,
            )
            media_stats = mirror.mirror(candidates, stage / "media-manifest.jsonl")

        known_credits = sum(
            int(stats["calls"]) * int(stats["credits_per_call"])
            for stats in api_stats.values()
            if isinstance(stats.get("credits_per_call"), int)
        )
        manifest = {
            "schema_version": 1,
            "tool": TOOL_NAME,
            "tool_version": VERSION,
            "snapshot_id": snapshot_id,
            "started_at": iso_z(started),
            "completed_at": iso_z(),
            "username": args.username,
            "fid": fid,
            "profile_url": f"https://farcaster.xyz/{args.username}",
            "api_stats": api_stats,
            "estimated_known_neynar_credits": known_credits,
            "neynar_http_attempts": client.request_attempts,
            "neynar_http_attempts_by_path": client.attempts_by_path,
            "protocol_only": args.protocol_only,
            "media_candidates": len(candidates),
            "media_stats": media_stats,
            "completeness": {
                "kind": "point-in-time account-state snapshot",
                "includes": [
                    "current authored casts and replies",
                    "current likes and recasts",
                    "current following as signed protocol records",
                    "current mentions",
                    "profile, username proofs, verifications, storage, and on-chain events",
                    "downloadable media referenced by profile and authored casts",
                ] + ([] if args.protocol_only else [
                    "complete current followers via Neynar v2",
                    "Neynar-enriched cast views",
                ]),
                "known_exclusions": [
                    "messages deleted before the first snapshot",
                    "DMs, drafts, bookmarks, mutes, blocks, and other client-private state",
                    "complete incoming replies/reactions for every authored cast",
                    "media that its host no longer serves or rejects",
                ],
            },
        }
        atomic_write_json(stage / "manifest.json", manifest)
        checksum_snapshot(stage)
        os.replace(stage, final)
        atomic_write_text(root / "LATEST", snapshot_id + "\n")
        log(f"Completed snapshot {final}")
        return final
    except BaseException as error:
        with contextlib.suppress(Exception):
            atomic_write_json(stage / "FAILED.json", {"failed_at": iso_z(), "error": str(error)})
        raise


def resume_staged_backup(args: argparse.Namespace) -> Path:
    """Finish the newest complete API staging directory without API requests."""
    root = args.output.expanduser().resolve()
    snapshots = root / "snapshots"
    required = (
        "account/profile.json",
        "account/resolved-username-proof.json",
        "protocol/casts.jsonl",
        "protocol/likes.jsonl",
        "protocol/recasts.jsonl",
        "protocol/following.jsonl",
        "protocol/mentions.jsonl",
        "protocol/user-data.jsonl",
        "protocol/verifications.jsonl",
        "protocol/username-proofs.json",
        "protocol/storage-limits.json",
        "protocol/onchain-events.json",
        "neynar/casts.jsonl",
        "neynar/followers.jsonl",
    )
    stages = [
        path
        for path in snapshots.glob(".*.in-progress")
        if all((path / relative).is_file() for relative in required)
    ]
    if not stages:
        raise BackupError(f"No complete staged API snapshot is available in {snapshots}")
    stage = sorted(stages)[-1]
    snapshot_id = stage.name[1 : -len(".in-progress")]
    final = snapshots / snapshot_id
    if final.exists():
        raise BackupError(f"Final snapshot already exists: {final}")

    with exclusive_archive_lock(root):
        log(f"Resuming staged snapshot {snapshot_id} without Neynar API requests")
        profile_payload = json.loads((stage / "account/profile.json").read_text(encoding="utf-8"))
        users = profile_payload.get("users", [])
        if not users or not isinstance(users[0].get("fid"), int):
            raise BackupError("Staged profile does not contain a valid FID")
        profile = users[0]
        fid = profile["fid"]
        username = profile.get("username") or f"fid-{fid}"
        run_config: dict[str, Any] = {}
        run_config_path = stage / "run-config.json"
        if run_config_path.is_file():
            loaded_config = json.loads(run_config_path.read_text(encoding="utf-8"))
            if isinstance(loaded_config, dict):
                run_config = loaded_config
        protocol_only = bool(run_config.get("protocol_only", False))
        skip_media = bool(run_config.get("skip_media", False))
        candidates: dict[str, set[str]] = {}

        profile_details = profile.get("profile") or {}
        banner = profile_details.get("banner") or {}
        for value in (profile.get("pfp_url"), banner.get("url")):
            if isinstance(value, str):
                add_media(candidates, value, "profile")

        for item in iter_jsonl(stage / "protocol/casts.jsonl"):
            for url in cast_media_urls(item):
                add_media(candidates, url, "casts")
        for item in iter_jsonl(stage / "protocol/user-data.jsonl"):
            body = item.get("data", {}).get("userDataBody", {})
            if body.get("type") == "USER_DATA_TYPE_PFP" and isinstance(body.get("value"), str):
                add_media(candidates, body["value"], "user-data")
        for item in iter_jsonl(stage / "neynar/casts.jsonl"):
            cast_hash = item.get("hash", "unknown")
            for url in enriched_cast_media_urls(item):
                add_media(candidates, url, f"enriched-cast:{cast_hash}")

        if skip_media:
            media_stats = {"skipped_by_option": len(candidates)}
            atomic_write_text(stage / "media-manifest.jsonl", "")
        else:
            mirror = MediaMirror(
                root,
                workers=args.media_workers,
                max_bytes=args.max_media_bytes,
                refresh=False,
                timeout=args.media_timeout,
                allow_private_hosts=args.allow_private_media_hosts,
            )
            media_stats = mirror.mirror(candidates, stage / "media-manifest.jsonl")

        specs = {
            "casts": (stage / "protocol/casts.jsonl", args.page_size, 200),
            "likes": (stage / "protocol/likes.jsonl", args.page_size, 200),
            "recasts": (stage / "protocol/recasts.jsonl", args.page_size, 200),
            "following": (stage / "protocol/following.jsonl", args.page_size, 200),
            "mentions": (stage / "protocol/mentions.jsonl", args.page_size, 200),
            "user-data": (stage / "protocol/user-data.jsonl", args.page_size, 1),
            "verifications": (stage / "protocol/verifications.jsonl", args.page_size, 5),
            "enriched_casts": (stage / "neynar/casts.jsonl", 150, 4),
            "followers": (stage / "neynar/followers.jsonl", 100, None),
        }
        api_stats: dict[str, dict[str, Any]] = {
            "resolve_username": {"calls": 1, "items": 1, "credits_per_call": 2},
            "profile": {"calls": 1, "items": 1, "credits_per_call": 1},
        }
        for name, (path, page_size, credits) in specs.items():
            items = line_count(path)
            skipped = protocol_only and name in {"enriched_casts", "followers"}
            api_stats[name] = {
                "calls": 0 if skipped else max(1, math.ceil(items / page_size)),
                "items": items,
                "credits_per_call": credits,
                "recovered_from_staging": True,
            }
            if skipped:
                api_stats[name]["skipped_by_option"] = True
        username_proofs = json.loads(
            (stage / "protocol/username-proofs.json").read_text(encoding="utf-8")
        )
        storage = json.loads((stage / "protocol/storage-limits.json").read_text(encoding="utf-8"))
        onchain = json.loads((stage / "protocol/onchain-events.json").read_text(encoding="utf-8"))
        api_stats["username_proofs"] = {
            "calls": 1,
            "items": len(username_proofs.get("proofs", [])),
            "credits_per_call": 2,
        }
        api_stats["storage_limits"] = {
            "calls": 1,
            "items": len(storage.get("limits", [])),
            "credits_per_call": 5,
        }
        api_stats["onchain_events"] = {
            "calls": 4,
            "items": sum(len(value.get("events", [])) for value in onchain.values()),
            "credits_per_call": None,
        }
        known_credits = sum(
            int(stats["calls"]) * int(stats["credits_per_call"])
            for stats in api_stats.values()
            if isinstance(stats.get("credits_per_call"), int)
        )
        started = dt.datetime.strptime(snapshot_id, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        manifest = {
            "schema_version": 1,
            "tool": TOOL_NAME,
            "tool_version": VERSION,
            "snapshot_id": snapshot_id,
            "started_at": iso_z(started),
            "completed_at": iso_z(),
            "username": username,
            "fid": fid,
            "profile_url": f"https://farcaster.xyz/{username}",
            "api_stats": api_stats,
            "estimated_known_neynar_credits": known_credits,
            "protocol_only": protocol_only,
            "media_candidates": len(candidates),
            "media_stats": media_stats,
            "recovered_from_complete_api_staging": True,
            "completeness": {
                "kind": "point-in-time account-state snapshot",
                "includes": [
                    "current authored casts and replies",
                    "current likes and recasts",
                    "current following as signed protocol records",
                    "current mentions",
                    "profile, username proofs, verifications, storage, and on-chain events",
                    "downloadable media referenced by profile and authored casts",
                ] + ([] if protocol_only else [
                    "complete current followers via Neynar v2",
                    "Neynar-enriched cast views",
                ]),
                "known_exclusions": [
                    "messages deleted before the first snapshot",
                    "DMs, drafts, bookmarks, mutes, blocks, and other client-private state",
                    "complete incoming replies/reactions for every authored cast",
                    "media that its host no longer serves or rejects",
                ],
            },
        }
        with contextlib.suppress(FileNotFoundError):
            (stage / "FAILED.json").unlink()
        atomic_write_json(stage / "manifest.json", manifest)
        checksum_snapshot(stage)
        os.replace(stage, final)
        atomic_write_text(root / "LATEST", snapshot_id + "\n")
        log(f"Completed resumed snapshot {final}")
        return final
def resolve_snapshot(root: Path, requested: str) -> Path:
    if requested == "latest":
        latest = root / "LATEST"
        if not latest.is_file():
            raise BackupError(f"No LATEST snapshot marker in {root}")
        requested = latest.read_text(encoding="utf-8").strip()
    if not requested or Path(requested).name != requested:
        raise BackupError(f"Invalid snapshot ID: {requested!r}")
    snapshot = confined_path(root / "snapshots", requested)
    if not snapshot.is_dir():
        raise BackupError(f"Snapshot does not exist: {snapshot}")
    return snapshot


def verify_archive(args: argparse.Namespace) -> bool:
    root = args.output.expanduser().resolve()
    snapshot = resolve_snapshot(root, args.snapshot)
    checksum_path = snapshot / "SHA256SUMS"
    if not checksum_path.is_file():
        raise BackupError(f"Missing {checksum_path}")
    failures: list[str] = []
    checked = 0
    for line in checksum_path.read_text(encoding="utf-8").splitlines():
        if "  " not in line:
            failures.append(f"Malformed checksum line: {line}")
            continue
        expected, relative = line.split("  ", 1)
        try:
            path = confined_path(snapshot, relative)
        except BackupError as error:
            failures.append(str(error))
            continue
        if not path.is_file():
            failures.append(f"Missing snapshot file: {relative}")
        elif sha256_file(path) != expected:
            failures.append(f"Checksum mismatch: {relative}")
        checked += 1

    media_checked: set[str] = set()
    media_manifest = snapshot / "media-manifest.jsonl"
    if media_manifest.is_file():
        for line_number, line in enumerate(media_manifest.read_text(encoding="utf-8").splitlines(), 1):
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                failures.append(f"Malformed media manifest line {line_number}")
                continue
            relative = item.get("path")
            expected = item.get("sha256")
            if not isinstance(relative, str) or not isinstance(expected, str) or relative in media_checked:
                continue
            media_checked.add(relative)
            try:
                path = confined_path(root, relative)
                path.relative_to((root / "media" / "blobs").resolve())
            except (BackupError, ValueError):
                failures.append(f"Unsafe media path on line {line_number}: {relative}")
                continue
            if not path.is_file():
                failures.append(f"Missing media blob: {relative}")
            elif sha256_file(path) != expected:
                failures.append(f"Media checksum mismatch: {relative}")

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        print(f"Verification failed: {len(failures)} problem(s)", file=sys.stderr)
        return False
    print(f"Verified {snapshot.name}: {checked} snapshot file(s), {len(media_checked)} media blob(s)")
    return True


def load_api_key(args: argparse.Namespace) -> str:
    key_path = args.api_key_file
    environment_key = os.environ.get("NEYNAR_API_KEY", "").strip()
    if key_path:
        key_path = key_path.expanduser()
    elif not environment_key:
        key_path = Path("~/.config/farcaster-ark/neynar-api-key").expanduser()

    if key_path:
        try:
            mode = stat.S_IMODE(key_path.stat().st_mode)
            if mode & 0o077:
                raise BackupError(
                    f"API key file {key_path} is accessible by other users; run chmod 600 on it"
                )
            value = key_path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise BackupError(f"Cannot read API key file {key_path}: {error}") from error
    else:
        value = environment_key
    if not value:
        raise BackupError(
            "Set NEYNAR_API_KEY, pass --api-key-file, or create "
            "~/.config/farcaster-ark/neynar-api-key"
        )
    return value


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup = subparsers.add_parser("backup", help="create a new point-in-time snapshot")
    backup.add_argument("username", help="Farcaster username, with or without a leading @")
    backup.add_argument("--fid", type=positive_int, help="optional FID cross-check")
    backup.add_argument("--output", type=Path, default=Path("~/FarcasterArk"))
    backup.add_argument("--api-key-file", type=Path, help="file containing only the Neynar API key")
    backup.add_argument("--page-size", type=positive_int, default=1000)
    backup.add_argument("--enriched-page-size", type=positive_int, default=150)
    backup.add_argument("--media-workers", type=positive_int, default=4)
    backup.add_argument("--max-media-bytes", type=nonnegative_int, default=DEFAULT_MAX_MEDIA_BYTES,
                        help="per-file limit; 0 means unlimited (default: 2 GiB)")
    backup.add_argument("--skip-media", action="store_true")
    backup.add_argument(
        "--protocol-only",
        action="store_true",
        help="skip Neynar-enriched casts and the v2 follower list to reduce API credits",
    )
    backup.add_argument(
        "--credit-budget",
        type=nonnegative_int,
        help="abort when the previous snapshot projects more known-minimum credits",
    )
    backup.add_argument("--refresh-media", action="store_true", help="redownload URLs already in the media index")
    backup.add_argument("--timeout", type=float, default=45.0, help="Neynar request timeout in seconds")
    backup.add_argument("--media-timeout", type=float, default=60.0, help="media request timeout in seconds")
    backup.add_argument(
        "--allow-private-media-hosts",
        action="store_true",
        help="allow media downloads from localhost/private networks (unsafe for untrusted data)",
    )
    backup.add_argument("--retries", type=nonnegative_int, default=5)

    verify = subparsers.add_parser("verify", help="verify snapshot and referenced media checksums")
    verify.add_argument("--output", type=Path, default=Path("~/FarcasterArk"))
    verify.add_argument("--snapshot", default="latest", help="snapshot ID or 'latest'")

    resume = subparsers.add_parser(
        "resume", help="finish the newest complete staged API snapshot without API requests"
    )
    resume.add_argument("--output", type=Path, default=Path("~/FarcasterArk"))
    resume.add_argument("--page-size", type=positive_int, default=1000)
    resume.add_argument("--media-workers", type=positive_int, default=8)
    resume.add_argument("--max-media-bytes", type=nonnegative_int, default=DEFAULT_MAX_MEDIA_BYTES)
    resume.add_argument("--media-timeout", type=float, default=30.0)
    resume.add_argument("--allow-private-media-hosts", action="store_true")

    estimate = subparsers.add_parser(
        "estimate", help="estimate known-minimum credits from the latest snapshot without API calls"
    )
    estimate.add_argument("--output", type=Path, default=Path("~/FarcasterArk"))
    estimate.add_argument("--protocol-only", action="store_true")

    launchd = subparsers.add_parser(
        "launchd", help="generate or install a monthly macOS launchd job"
    )
    launchd.add_argument("username", help="Farcaster username")
    launchd.add_argument("--output", type=Path, default=Path("~/FarcasterArk"))
    launchd.add_argument(
        "--api-key-file",
        type=Path,
        default=Path("~/.config/farcaster-ark/neynar-api-key"),
    )
    launchd.add_argument("--day", type=positive_int, default=1, help="day of month (default: 1)")
    launchd.add_argument("--hour", type=nonnegative_int, default=3, help="local hour (default: 3)")
    launchd.add_argument("--executable", help="absolute farcaster-ark executable path")
    launchd.add_argument("--protocol-only", action="store_true")
    launchd.add_argument("--credit-budget", type=nonnegative_int)
    launchd.add_argument("--install", action="store_true", help="write into ~/Library/LaunchAgents")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            args.username = args.username.removeprefix("@").strip()
            if not args.username:
                raise BackupError("username cannot be empty")
            args.api_key = load_api_key(args)
            archive_backup(args)
            return 0
        if args.command == "resume":
            resume_staged_backup(args)
            return 0
        if args.command == "estimate":
            return 0 if estimate_command(args) else 1
        if args.command == "launchd":
            if args.day > 31 or args.hour > 23:
                raise BackupError("launchd day must be 1-31 and hour must be 0-23")
            return 0 if launchd_command(args) else 1
        return 0 if verify_archive(args) else 1
    except (BackupError, OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
