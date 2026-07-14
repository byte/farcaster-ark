from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest import mock
import urllib.parse

from farcaster_ark import core as backup


class FakeClient:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.params = []

    def get(self, base, path, params):
        self.params.append(dict(params))
        return next(self.pages)


class FakeResponse:
    def __init__(self, url, body, content_type):
        self.url = url
        self.body = io.BytesIO(body)
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}

    def read(self, size=-1):
        return self.body.read(size)

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.body.close()


class BackupTests(unittest.TestCase):
    def test_end_to_end_snapshot_with_mocked_neynar(self):
        image = b"\x89PNG\r\n\x1a\nfull-backup-test"

        def open_request(request, timeout):
            parsed = urllib.parse.urlsplit(request.full_url)
            path = parsed.path
            if parsed.netloc == "media.example":
                return FakeResponse(request.full_url, image, "image/png")
            if path == "/v1/userNameProofByName":
                payload = {"fid": 42, "name": "alice", "owner": "0xabc", "signature": "sig"}
            elif path == "/v2/farcaster/user/bulk":
                payload = {
                    "users": [{"fid": 42, "username": "alice", "pfp_url": "https://media.example/image"}]
                }
            elif path == "/v1/castsByFid":
                payload = {
                    "messages": [
                        {
                            "hash": "0xcast",
                            "data": {
                                "castAddBody": {
                                    "text": "hello",
                                    "embeds": [{"url": "https://media.example/image"}],
                                }
                            },
                        }
                    ],
                    "nextPageToken": "",
                }
            elif path in {
                "/v1/reactionsByFid",
                "/v1/linksByFid",
                "/v1/linksByTargetFid",
                "/v1/castsByMention",
                "/v1/userDataByFid",
                "/v1/verificationsByFid",
            }:
                payload = {"messages": [], "nextPageToken": ""}
            elif path == "/v1/userNameProofsByFid":
                payload = {"proofs": []}
            elif path == "/v1/storageLimitsByFid":
                payload = {"limits": []}
            elif path == "/v1/onChainEventsByFid":
                payload = {"events": []}
            elif path == "/v2/farcaster/feed/user/casts/":
                payload = {"casts": [], "next": {"cursor": ""}}
            elif path == "/v2/farcaster/followers/":
                payload = {"users": [], "next": {"cursor": ""}}
            else:
                raise AssertionError(f"unexpected request: {request.full_url}")
            return FakeResponse(request.full_url, json.dumps(payload).encode(), "application/json")

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "urllib.request.urlopen", side_effect=open_request
        ):
            root = Path(directory)
            key_file = root / "key"
            key_file.write_text("test-key\n")
            key_file.chmod(0o600)
            output = root / "archive"
            result = backup.main(
                [
                    "backup",
                    "alice",
                    "--output",
                    str(output),
                    "--api-key-file",
                    str(key_file),
                    "--media-workers",
                    "1",
                    "--allow-private-media-hosts",
                ]
            )
            self.assertEqual(result, 0)
            snapshot = output / "snapshots" / (output / "LATEST").read_text().strip()
            manifest = json.loads((snapshot / "manifest.json").read_text())
            self.assertEqual(manifest["fid"], 42)
            self.assertEqual(manifest["api_stats"]["casts"]["items"], 1)
            self.assertEqual(manifest["media_stats"], {"downloaded": 1})
            self.assertTrue(backup.verify_archive(argparse.Namespace(output=output, snapshot="latest")))

    def test_paginated_jsonl_uses_returned_cursor(self):
        client = FakeClient(
            [
                {"messages": [{"hash": "one"}], "nextPageToken": "next+token=="},
                {"messages": [{"hash": "two"}], "nextPageToken": ""},
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "items.jsonl"
            stats = backup.write_paginated_jsonl(
                client,
                destination,
                base="https://example.test",
                path="/v1/items",
                params={"fid": 1, "pageSize": 1000},
                item_key="messages",
                next_path=("nextPageToken",),
                cursor_param="pageToken",
            )
            records = [json.loads(line) for line in destination.read_text().splitlines()]
        self.assertEqual(records, [{"hash": "one"}, {"hash": "two"}])
        self.assertEqual(stats, {"calls": 2, "items": 2})
        self.assertNotIn("pageToken", client.params[0])
        self.assertEqual(client.params[1]["pageToken"], "next+token==")

    def test_paginated_jsonl_accepts_repeated_cursor_only_after_short_final_page(self):
        client = FakeClient(
            [
                {"messages": [{"hash": "one"}, {"hash": "two"}], "nextPageToken": "terminal"},
                {"messages": [{"hash": "three"}], "nextPageToken": "terminal"},
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "items.jsonl"
            stats = backup.write_paginated_jsonl(
                client,
                destination,
                base="https://example.test",
                path="/v1/items",
                params={"fid": 1, "pageSize": 2},
                item_key="messages",
                next_path=("nextPageToken",),
                cursor_param="pageToken",
            )
            records = [json.loads(line) for line in destination.read_text().splitlines()]
        self.assertEqual([item["hash"] for item in records], ["one", "two", "three"])
        self.assertEqual(stats, {"calls": 2, "items": 3})

    def test_extracts_embed_deprecated_and_text_urls(self):
        cast = {
            "data": {
                "castAddBody": {
                    "embeds": [{"url": "https://cdn.example/image.png"}],
                    "embedsDeprecated": ["https://old.example/video.mp4"],
                    "text": "more at https://files.example/audio.mp3).",
                }
            }
        }
        self.assertEqual(
            backup.cast_media_urls(cast),
            {
                "https://cdn.example/image.png",
                "https://old.example/video.mp4",
                "https://files.example/audio.mp3",
            },
        )

    def test_detects_hls_and_dash_stream_manifests(self):
        self.assertTrue(backup.appears_stream_manifest("application/vnd.apple.mpegurl", "https://x/video"))
        self.assertTrue(backup.appears_stream_manifest("application/octet-stream", "https://x/video.mpd"))
        self.assertFalse(backup.appears_stream_manifest("video/mp4", "https://x/video.mp4"))

    def test_media_mirror_downloads_media_and_rejects_html(self):
        image = b"\x89PNG\r\n\x1a\nbackup-test"

        def open_request(request, timeout):
            if request.full_url.endswith("/image"):
                self.assertNotIn("x-api-key", {key.lower() for key in request.headers})
                return FakeResponse(request.full_url, image, "image/png")
            return FakeResponse(request.full_url, b"<html>not media</html>", "text/html; charset=utf-8")

        candidates = {
            "https://media.example/image": {"cast:one"},
            "https://media.example/page": {"cast:two"},
        }
        with mock.patch("urllib.request.urlopen", side_effect=open_request):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                mirror = backup.MediaMirror(
                    root,
                    workers=2,
                    max_bytes=1024,
                    refresh=False,
                    allow_private_hosts=True,
                )
                stats = mirror.mirror(candidates, root / "snapshot" / "media-manifest.jsonl")
                records = [
                    json.loads(line)
                    for line in (root / "snapshot" / "media-manifest.jsonl").read_text().splitlines()
                ]
                downloaded = next(item for item in records if item["status"] == "downloaded")
                blob = root / downloaded["path"]
                self.assertTrue(blob.is_file())
                self.assertEqual(blob.read_bytes(), image)
                self.assertEqual(downloaded["sha256"], hashlib.sha256(image).hexdigest())
            self.assertEqual(stats, {"downloaded": 1, "not_media": 1})

    def test_verify_checks_snapshot_and_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "snapshots" / "2026-07-14T000000Z"
            snapshot.mkdir(parents=True)
            (snapshot / "manifest.json").write_text("{}\n")
            media = root / "media" / "blobs" / "ab" / "blob.bin"
            media.parent.mkdir(parents=True)
            media.write_bytes(b"blob")
            media_hash = hashlib.sha256(b"blob").hexdigest()
            (snapshot / "media-manifest.jsonl").write_text(
                json.dumps({"path": "media/blobs/ab/blob.bin", "sha256": media_hash}) + "\n"
            )
            backup.checksum_snapshot(snapshot)
            (root / "LATEST").write_text(snapshot.name + "\n")
            args = argparse.Namespace(output=root, snapshot="latest")
            self.assertTrue(backup.verify_archive(args))

    def test_api_key_file_must_be_private(self):
        with tempfile.TemporaryDirectory() as directory:
            key_file = Path(directory) / "key"
            key_file.write_text("secret\n")
            key_file.chmod(0o644)
            args = argparse.Namespace(api_key_file=key_file)
            with mock.patch.dict("os.environ", {}, clear=True):
                with self.assertRaisesRegex(backup.BackupError, "chmod 600"):
                    backup.load_api_key(args)
            key_file.chmod(0o600)
            with mock.patch.dict("os.environ", {}, clear=True):
                self.assertEqual(backup.load_api_key(args), "secret")

    def test_private_media_hosts_are_blocked(self):
        for url in (
            "http://localhost/image.png",
            "http://127.0.0.1/image.png",
            "http://10.2.3.4/image.png",
            "http://[::1]/image.png",
        ):
            with self.subTest(url=url), self.assertRaises(backup.BackupError):
                backup.validate_public_media_url(url)
        backup.validate_public_media_url("https://8.8.8.8/image.png")

    def test_media_mirror_does_not_connect_to_private_host(self):
        with tempfile.TemporaryDirectory() as directory:
            mirror = backup.MediaMirror(
                Path(directory), workers=1, max_bytes=1024, refresh=False
            )
            with mock.patch.object(mirror.public_opener, "open") as open_request:
                result = mirror._download("http://127.0.0.1/image.png", ["cast:test"])
            self.assertEqual(result["status"], "blocked")
            open_request.assert_not_called()

    def test_credit_estimate_and_budget_use_previous_manifest_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "snapshots" / "2026-07-14T000000Z"
            snapshot.mkdir(parents=True)
            (snapshot / "manifest.json").write_text(
                json.dumps(
                    {
                        "api_stats": {
                            "casts": {"calls": 2, "credits_per_call": 200},
                            "enriched_casts": {"calls": 3, "credits_per_call": 4},
                            "followers": {"calls": 1, "credits_per_call": None},
                        }
                    }
                )
            )
            (root / "LATEST").write_text(snapshot.name + "\n")
            self.assertEqual(backup.estimate_from_manifest(json.loads((snapshot / "manifest.json").read_text())), 412)
            self.assertEqual(
                backup.estimate_from_manifest(
                    json.loads((snapshot / "manifest.json").read_text()), protocol_only=True
                ),
                400,
            )
            args = argparse.Namespace(output=root, protocol_only=False, credit_budget=411)
            with self.assertRaisesRegex(backup.BackupError, "exceed"):
                backup.archive_backup(args)

    def test_verify_rejects_checksum_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "snapshots" / "2026-07-14T000000Z"
            snapshot.mkdir(parents=True)
            outside = root / "outside.txt"
            outside.write_text("outside")
            digest = hashlib.sha256(outside.read_bytes()).hexdigest()
            (snapshot / "SHA256SUMS").write_text(f"{digest}  ../../outside.txt\n")
            (root / "LATEST").write_text(snapshot.name + "\n")
            self.assertFalse(
                backup.verify_archive(argparse.Namespace(output=root, snapshot="latest"))
            )

    def test_launchd_generator_uses_generic_executable_and_username(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "farcaster-ark"
            executable.write_text("#!/bin/sh\n")
            executable.chmod(0o755)
            key_file = Path(directory) / "key"
            key_file.write_text("secret\n")
            key_file.chmod(0o600)
            args = argparse.Namespace(
                username="@alice",
                executable=str(executable),
                output=Path(directory) / "archive",
                api_key_file=key_file,
                day=1,
                hour=3,
                protocol_only=False,
                credit_budget=5000,
                install=False,
            )
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                self.assertTrue(backup.launchd_command(args))
            plist = plistlib.loads(stdout.getvalue().encode())
            self.assertEqual(plist["Label"], "dev.farcaster-ark.alice.monthly")
            self.assertEqual(
                plist["ProgramArguments"][:3], [str(executable.resolve()), "backup", "alice"]
            )
            self.assertEqual(plist["ProgramArguments"][-2:], ["--credit-budget", "5000"])

    def test_resume_finishes_protocol_only_stage_without_api_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "snapshots" / ".2026-07-14T000000Z.in-progress"
            (stage / "account").mkdir(parents=True)
            (stage / "protocol").mkdir()
            (stage / "neynar").mkdir()
            (stage / "account" / "profile.json").write_text(
                json.dumps({"users": [{"fid": 42, "username": "alice"}]})
            )
            (stage / "account" / "resolved-username-proof.json").write_text("{}")
            for name in (
                "casts",
                "likes",
                "recasts",
                "following",
                "mentions",
                "user-data",
                "verifications",
            ):
                (stage / "protocol" / f"{name}.jsonl").write_text("")
            (stage / "protocol" / "username-proofs.json").write_text('{"proofs":[]}')
            (stage / "protocol" / "storage-limits.json").write_text('{"limits":[]}')
            (stage / "protocol" / "onchain-events.json").write_text("{}")
            (stage / "neynar" / "casts.jsonl").write_text("")
            (stage / "neynar" / "followers.jsonl").write_text("")
            (stage / "run-config.json").write_text(
                '{"protocol_only":true,"skip_media":true}'
            )
            result = backup.main(["resume", "--output", str(root)])
            self.assertEqual(result, 0)
            final = root / "snapshots" / "2026-07-14T000000Z"
            manifest = json.loads((final / "manifest.json").read_text())
            self.assertTrue(manifest["protocol_only"])
            self.assertEqual(manifest["api_stats"]["enriched_casts"]["calls"], 0)
            self.assertTrue(backup.verify_archive(argparse.Namespace(output=root, snapshot="latest")))

    def test_protocol_only_skips_enriched_casts_and_followers(self):
        seen_paths: list[str] = []

        class ProtocolClient:
            def __init__(self, api_key, timeout=45.0, retries=5):
                self.request_attempts = 0
                self.attempts_by_path = {}

            def get(self, base, path, params=None):
                seen_paths.append(path)
                self.request_attempts += 1
                self.attempts_by_path[path] = self.attempts_by_path.get(path, 0) + 1
                if path == "/v1/userNameProofByName":
                    return {"fid": 42, "name": "alice"}
                if path == "/v2/farcaster/user/bulk":
                    return {"users": [{"fid": 42, "username": "alice"}]}
                if path in {
                    "/v1/castsByFid",
                    "/v1/reactionsByFid",
                    "/v1/linksByFid",
                    "/v1/castsByMention",
                    "/v1/userDataByFid",
                    "/v1/verificationsByFid",
                }:
                    return {"messages": [], "nextPageToken": ""}
                if path == "/v1/userNameProofsByFid":
                    return {"proofs": []}
                if path == "/v1/storageLimitsByFid":
                    return {"limits": []}
                if path == "/v1/onChainEventsByFid":
                    return {"events": []}
                raise AssertionError(f"unexpected request: {path}")

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            backup, "NeynarClient", ProtocolClient
        ):
            root = Path(directory)
            key_file = root / "key"
            key_file.write_text("test-key\n")
            key_file.chmod(0o600)
            output = root / "archive"
            result = backup.main(
                [
                    "backup",
                    "alice",
                    "--output",
                    str(output),
                    "--api-key-file",
                    str(key_file),
                    "--protocol-only",
                    "--skip-media",
                ]
            )
            self.assertEqual(result, 0)
            self.assertNotIn("/v2/farcaster/feed/user/casts/", seen_paths)
            self.assertNotIn("/v2/farcaster/followers/", seen_paths)
            snapshot = output / "snapshots" / (output / "LATEST").read_text().strip()
            manifest = json.loads((snapshot / "manifest.json").read_text())
            self.assertTrue(manifest["protocol_only"])
            self.assertEqual(manifest["api_stats"]["enriched_casts"]["calls"], 0)


if __name__ == "__main__":
    unittest.main()
