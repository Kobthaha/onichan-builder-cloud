"""GitHub-backed saved-project persistence and workflow self-dispatch for the cloud bot."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger("ipa-bot.remote")

API = "https://api.github.com"
PID_RE = re.compile(r"^[0-9a-f]{6,16}$")
PROJECT_FILES = ("meta.json", "source.zip")
BLOB_CONCURRENCY = 6
PUSH_RETRIES = 4
MAX_META_BYTES = 2 * 1024 * 1024
MAX_ZIP_BYTES = 100 * 1024 * 1024


class RemoteStoreError(RuntimeError):
    """GitHub remote API failure carrying status and body excerpt."""


def valid_remote_pid(pid: str) -> bool:
    return isinstance(pid, str) and bool(PID_RE.fullmatch(pid))


def validate_repo(repo: str) -> str:
    value = (repo or "").strip()
    if value.count("/") != 1 or not all(part.strip() for part in value.split("/")):
        raise RemoteStoreError("repo must be owner/name")
    return value


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _headers(token: str, accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "tg-ipa-bot/1.0",
    }


async def _backoff(attempt: int, resp: aiohttp.ClientResponse | None = None) -> float:
    try:
        retry_after = resp.headers.get("retry-after") if resp is not None else None
        if retry_after and retry_after.isdigit():
            return min(float(retry_after), 60.0)
        if resp is not None and resp.headers.get("x-ratelimit-remaining") == "0":
            reset = int(resp.headers.get("x-ratelimit-reset", "0"))
            return min(max(reset - int(time.time()), 5), 90)
    except (ValueError, TypeError):
        pass
    return min(2.0 * (attempt + 1), 30.0)


class RemoteStore:
    """Mirror `data/projects/<chat>/<pid>/{meta.json,source.zip}` into a GitHub repo.

    Each push/delete is one commit against the branch head via the Git Data API;
    pull walks one recursive tree and downloads only blobs that differ locally.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        repo: str,
        branch: str = "main",
        api_url: str = API,
    ) -> None:
        self.repo = validate_repo(repo)
        if not token:
            raise RemoteStoreError("missing github token")
        self._session = session
        self._token = token
        self._branch = (branch or "main").strip() or "main"
        self._api = (api_url or API).rstrip("/")
        # Blob shas already present in the data repo; re-pushing unchanged files
        # (meta on re-analysis, zip after metadata-only saves) skips the upload.
        self._known_blobs: set[str] = set()
        self._remote_projects: dict[tuple[int, str], dict[str, str]] = {}

    async def _call(
        self,
        method: str,
        path: str,
        *,
        expect: str = "json",
        retries: int = 3,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        merged = _headers(self._token)
        if headers:
            merged.update(headers)
        last = ""
        for attempt in range(retries + 1):
            try:
                async with self._session.request(
                    method, f"{self._api}{path}", headers=merged, **kwargs
                ) as resp:
                    if 200 <= resp.status < 300:
                        if expect == "raw":
                            return await resp.read()
                        if resp.status == 204:
                            return None
                        content_type = resp.headers.get("content-type") or ""
                        if expect == "json" and "json" in content_type:
                            return await resp.json(content_type=None)
                        if expect == "json":
                            return await resp.json(content_type=None)
                        return await resp.text()

                    body = await resp.text()
                    last = f"HTTP {resp.status} on {method} {path}: {body[:300]}"
                    retryable = resp.status >= 500 or resp.status in (403, 429)
                    if resp.status == 403 and resp.headers.get("x-ratelimit-remaining") != "0":
                        if "rate limit" not in body.lower():
                            retryable = False
                    if not retryable:
                        raise RemoteStoreError(last)
                    if attempt < retries:
                        wait = await _backoff(attempt, resp)
                        log.warning("github remote %s %s -> %d, retry in %.0fs", method, path, resp.status, wait)
                        await asyncio.sleep(wait)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = f"{type(exc).__name__} on {method} {path}: {exc}"
                if attempt < retries:
                    await asyncio.sleep(min(2.0 * (attempt + 1), 20.0))
        raise RemoteStoreError(last or f"remote {method} {path} failed")

    def _project_key(self, chat_id: int, pid: str) -> str:
        try:
            chat = int(chat_id)
        except (TypeError, ValueError) as exc:
            raise RemoteStoreError("chat id must be an integer") from exc
        if chat <= 0:
            raise RemoteStoreError("chat id must be positive")
        if not valid_remote_pid(pid):
            raise RemoteStoreError("invalid project id")
        return f"{chat}/{pid}"

    async def _head(self) -> tuple[str, str]:
        # One commits call returns both the branch head and its tree sha.
        commit = await self._call(
            "GET", f"/repos/{self.repo}/commits/{self._branch}"
        )
        commit_sha = str((commit or {}).get("sha") or "")
        if not commit_sha:
            raise RemoteStoreError("branch ref has no commit sha")
        tree_sha = str(
            (((commit or {}).get("commit") or {}).get("tree") or {}).get("sha") or ""
        )
        if not tree_sha:
            raise RemoteStoreError("commit has no tree sha")
        return commit_sha, tree_sha

    async def _tree(self) -> list[dict]:
        _, tree_sha = await self._head()
        data = await self._call(
            "GET",
            f"/repos/{self.repo}/git/trees/{tree_sha}?recursive=1",
        )
        entries = list((data or {}).get("tree") or [])
        for entry in entries:
            if entry.get("type") == "blob":
                sha = str(entry.get("sha") or "")
                if sha:
                    self._known_blobs.add(sha)
        if (data or {}).get("truncated"):
            log.warning("data repo tree truncated; some saved projects may be skipped")
        return entries

    async def _blob(self, sha: str) -> bytes:
        raw = await self._call(
            "GET",
            f"/repos/{self.repo}/git/blobs/{sha}",
            expect="raw",
            headers={"Accept": "application/vnd.github.raw"},
        )
        if not isinstance(raw, (bytes, bytearray)):
            raise RemoteStoreError(f"blob {sha} returned non-binary payload")
        return bytes(raw)

    async def _create_blob(self, data: bytes) -> str:
        payload = await self._call(
            "POST",
            f"/repos/{self.repo}/git/blobs",
            json={"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"},
        )
        sha = str((payload or {}).get("sha") or "")
        if not sha:
            raise RemoteStoreError("blob upload returned no sha")
        return sha

    async def _commit_tree(self, entries: list[dict], message: str) -> None:
        last = ""
        for attempt in range(PUSH_RETRIES):
            commit_sha, base_tree_sha = await self._head()
            try:
                tree = await self._call(
                    "POST",
                    f"/repos/{self.repo}/git/trees",
                    json={"base_tree": base_tree_sha, "tree": entries},
                )
                tree_sha = str((tree or {}).get("sha") or "")
                if not tree_sha:
                    raise RemoteStoreError("tree creation returned no sha")
                commit = await self._call(
                    "POST",
                    f"/repos/{self.repo}/git/commits",
                    json={
                        "message": message,
                        "tree": tree_sha,
                        "parents": [commit_sha],
                    },
                )
                new_commit = str((commit or {}).get("sha") or "")
                if not new_commit:
                    raise RemoteStoreError("commit creation returned no sha")
                await self._call(
                    "PATCH",
                    f"/repos/{self.repo}/git/refs/heads/{self._branch}",
                    json={"sha": new_commit, "force": False},
                )
                return
            except RemoteStoreError as exc:
                last = str(exc)
                text = last.lower()
                conflict = (
                    "HTTP 422" in last
                    or "HTTP 409" in last
                    or "not a fast forward" in text
                    or "update is not a fast forward" in text
                    or "reference cannot be updated" in text
                )
                if conflict and attempt < PUSH_RETRIES - 1:
                    log.warning("data branch moved during push, retrying (%d)", attempt + 1)
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise
        raise RemoteStoreError(last or "failed to commit data tree")

    async def fetch_blob(self, sha: str) -> bytes:
        data = await self._blob(sha)
        if git_blob_sha(data) != sha:
            raise RemoteStoreError(f"blob checksum mismatch for {sha}")
        return data

    async def pull_metadata(self, projects_root: Path) -> int:
        """Sync saved-project metadata; source zips download on first open.

        Cold runner starts used to pull every saved source zip (hundreds of MB)
        before polling began. The marker file names the source blob; load_saved_async
        fetches just that zip on demand.
        """
        entries = await self._tree()
        wanted: dict[tuple[int, str], dict[str, str]] = {}
        prefix = "projects/"
        for entry in entries:
            if entry.get("type") != "blob":
                continue
            path = str(entry.get("path") or "")
            if not path.startswith(prefix):
                continue
            parts = path.split("/")
            if len(parts) != 4:
                continue
            _, chat_raw, pid, filename = parts
            if filename not in PROJECT_FILES:
                continue
            if not chat_raw.isdigit() or not valid_remote_pid(pid):
                continue
            chat = int(chat_raw)
            if chat <= 0:
                continue
            sha = str(entry.get("sha") or "")
            if not sha:
                continue
            wanted.setdefault((chat, pid), {})[filename] = sha
        self._remote_projects = wanted
        if not wanted:
            return 0

        root = Path(projects_root)
        semaphore = asyncio.Semaphore(BLOB_CONCURRENCY)

        async def fetch_meta(sha: str) -> bytes:
            async with semaphore:
                return await self.fetch_blob(sha)

        async def sync_project(chat: int, pid: str, files: dict[str, str]) -> bool:
            if "meta.json" not in files or "source.zip" not in files:
                log.warning("skipping incomplete remote project %s/%s", chat, pid)
                return False
            target = root / str(chat) / pid
            meta_path = target / "meta.json"
            zip_path = target / "source.zip"
            marker = target / "source.zip.remote"
            existing = b""
            if meta_path.is_file():
                try:
                    existing = await asyncio.to_thread(meta_path.read_bytes)
                except OSError:
                    existing = b""
            changed = False
            meta_bytes = existing
            if git_blob_sha(existing) != files["meta.json"]:
                meta_bytes = await fetch_meta(files["meta.json"])
                changed = True
            try:
                meta = json.loads(meta_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise RemoteStoreError(f"remote meta invalid for {chat}/{pid}") from exc
            if not isinstance(meta, dict) or str(meta.get("id") or "") != pid:
                raise RemoteStoreError(f"remote meta id mismatch for {chat}/{pid}")
            if not zip_path.is_file():
                marker_sha = ""
                if marker.is_file():
                    try:
                        marker_sha = (
                            await asyncio.to_thread(marker.read_text, encoding="utf-8")
                        ).strip()
                    except OSError:
                        marker_sha = ""
                if marker_sha != files["source.zip"]:
                    changed = True
            if not changed:
                return False
            await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
            tmp_meta = meta_path.with_name("meta.json.tmp")
            await asyncio.to_thread(tmp_meta.write_bytes, meta_bytes)
            await asyncio.to_thread(tmp_meta.replace, meta_path)
            if not zip_path.is_file():
                tmp_marker = marker.with_name("source.zip.remote.tmp")
                await asyncio.to_thread(
                    tmp_marker.write_text, files["source.zip"], encoding="utf-8"
                )
                await asyncio.to_thread(tmp_marker.replace, marker)
            else:
                with suppress(OSError):
                    await asyncio.to_thread(marker.unlink)
            return True

        results = await asyncio.gather(
            *(sync_project(chat, pid, files) for (chat, pid), files in wanted.items()),
            return_exceptions=True,
        )
        synced = 0
        errors: list[BaseException] = []
        for item in results:
            if isinstance(item, BaseException):
                errors.append(item)
            elif item:
                synced += 1
        if errors:
            raise RemoteStoreError(
                f"{len(errors)} remote project(s) failed to sync: {errors[0]}"
            )
        return synced

    async def pull_projects(self, projects_root: Path) -> int:
        """Materialize remote saved projects locally; returns projects written/synced."""
        entries = await self._tree()
        wanted: dict[tuple[int, str], dict[str, str]] = {}
        prefix = "projects/"
        for entry in entries:
            if entry.get("type") != "blob":
                continue
            path = str(entry.get("path") or "")
            if not path.startswith(prefix):
                continue
            parts = path.split("/")
            if len(parts) != 4:
                continue
            _, chat_raw, pid, filename = parts
            if filename not in PROJECT_FILES:
                continue
            if not chat_raw.isdigit() or not valid_remote_pid(pid):
                continue
            chat = int(chat_raw)
            if chat <= 0:
                continue
            sha = str(entry.get("sha") or "")
            if not sha:
                continue
            wanted.setdefault((chat, pid), {})[filename] = sha

        if not wanted:
            return 0

        root = Path(projects_root)
        semaphore = asyncio.Semaphore(BLOB_CONCURRENCY)
        synced = 0

        async def fetch_blob(sha: str) -> bytes:
            async with semaphore:
                return await self._blob(sha)

        async def sync_project(chat: int, pid: str, files: dict[str, str]) -> bool:
            if "meta.json" not in files or "source.zip" not in files:
                log.warning("skipping incomplete remote project %s/%s", chat, pid)
                return False
            target = root / str(chat) / pid
            payloads: dict[str, bytes] = {}
            changed = False
            for name in PROJECT_FILES:
                sha = files[name]
                local = target / name
                if local.is_file():
                    try:
                        existing = await asyncio.to_thread(local.read_bytes)
                    except OSError:
                        existing = b""
                    if git_blob_sha(existing) == sha:
                        payloads[name] = existing
                        continue
                remote = await fetch_blob(sha)
                if git_blob_sha(remote) != sha:
                    raise RemoteStoreError(f"blob checksum mismatch for {chat}/{pid}/{name}")
                payloads[name] = remote
                changed = True
            try:
                meta = json.loads(payloads["meta.json"].decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise RemoteStoreError(f"remote meta invalid for {chat}/{pid}") from exc
            if not isinstance(meta, dict) or str(meta.get("id") or "") != pid:
                raise RemoteStoreError(f"remote meta id mismatch for {chat}/{pid}")
            if changed:
                await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
                for name, data in payloads.items():
                    dest = target / name
                    tmp = dest.with_name(dest.name + ".tmp")
                    await asyncio.to_thread(tmp.write_bytes, data)
                    await asyncio.to_thread(tmp.replace, dest)
                log.info(
                    "pulled saved project %s/%s (%d bytes zip)",
                    chat, pid, len(payloads["source.zip"]),
                )
            return changed

        results = await asyncio.gather(
            *(sync_project(chat, pid, files) for (chat, pid), files in wanted.items()),
            return_exceptions=True,
        )
        errors: list[BaseException] = []
        for item in results:
            if isinstance(item, BaseException):
                errors.append(item)
            elif item:
                synced += 1
        if errors:
            raise RemoteStoreError(
                f"{len(errors)} remote project(s) failed to sync: {errors[0]}"
            )
        return synced

    async def push_project(
        self, chat_id: int, pid: str, meta_path: Path, zip_path: Path
    ) -> None:
        key = self._project_key(chat_id, pid)
        meta_file, zip_file = Path(meta_path), Path(zip_path)
        try:
            meta = await asyncio.to_thread(meta_file.read_bytes)
            zip_bytes = await asyncio.to_thread(zip_file.read_bytes)
        except OSError as exc:
            raise RemoteStoreError(f"local project {key} unreadable: {exc}") from exc
        if len(meta) > MAX_META_BYTES:
            raise RemoteStoreError(f"project {key} meta too large ({len(meta)} bytes)")
        if len(zip_bytes) > MAX_ZIP_BYTES:
            raise RemoteStoreError(f"project {key} zip too large ({len(zip_bytes)} bytes)")
        try:
            parsed = json.loads(meta.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RemoteStoreError(f"project {key} meta is not valid json") from exc
        if not isinstance(parsed, dict) or str(parsed.get("id") or "") != pid:
            raise RemoteStoreError(f"project {key} meta id mismatch")

        meta_sha = git_blob_sha(meta)
        zip_sha = git_blob_sha(zip_bytes)
        uploads: list[tuple[str, bytes]] = []
        if meta_sha not in self._known_blobs:
            uploads.append(("meta", meta))
        if zip_sha not in self._known_blobs:
            uploads.append(("zip", zip_bytes))
        if uploads:
            shas = await asyncio.gather(*(self._create_blob(data) for _, data in uploads))
            for (kind, _), sha in zip(uploads, shas):
                if kind == "meta":
                    meta_sha = sha
                else:
                    zip_sha = sha
        self._known_blobs.update((meta_sha, zip_sha))
        entries = [
            {
                "path": f"projects/{key}/meta.json",
                "mode": "100644",
                "type": "blob",
                "sha": meta_sha,
            },
            {
                "path": f"projects/{key}/source.zip",
                "mode": "100644",
                "type": "blob",
                "sha": zip_sha,
            },
        ]
        await self._commit_tree(entries, f"save project {key}")
        log.info("pushed saved project %s (%d bytes zip)", key, len(zip_bytes))

    async def delete_project(self, chat_id: int, pid: str) -> bool:
        key = self._project_key(chat_id, pid)
        entries = await self._tree()
        prefix = f"projects/{key}/"
        removals = [
            {
                "path": str(entry["path"]),
                "mode": "100644",
                "type": "blob",
                "sha": None,
            }
            for entry in entries
            if entry.get("type") == "blob"
            and str(entry.get("path") or "").startswith(prefix)
        ]
        if not removals:
            return False
        await self._commit_tree(removals, f"delete project {key}")
        log.info("deleted remote saved project %s", key)
        return True


async def dispatch_workflow(
    session: aiohttp.ClientSession,
    token: str,
    repo: str,
    workflow: str = "runner.yml",
    ref: str = "main",
    inputs: dict[str, str] | None = None,
    api_url: str = API,
) -> None:
    """Trigger workflow_dispatch (used by the bot to chain its next lifetime run)."""
    target = validate_repo(repo)
    name = (workflow or "runner.yml").strip() or "runner.yml"
    payload: dict[str, Any] = {"ref": (ref or "main").strip() or "main"}
    if inputs:
        payload["inputs"] = {str(k): str(v) for k, v in inputs.items()}
    url = f"{(api_url or API).rstrip('/')}/repos/{target}/actions/workflows/{name}/dispatches"
    headers = _headers(token)
    last = ""
    for attempt in range(4):
        try:
            async with session.request("POST", url, headers=headers, json=payload) as resp:
                if resp.status == 204:
                    return
                body = await resp.text()
                last = f"HTTP {resp.status} on dispatch: {body[:300]}"
                retryable = resp.status >= 500 or resp.status in (403, 429)
                if resp.status == 403 and resp.headers.get("x-ratelimit-remaining") != "0":
                    if "rate limit" not in body.lower():
                        retryable = False
                if not retryable:
                    raise RemoteStoreError(last)
                if attempt < 3:
                    wait = await _backoff(attempt, resp)
                    log.warning("workflow dispatch failed (%s), retry in %.0fs", resp.status, wait)
                    await asyncio.sleep(wait)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last = f"dispatch network error: {exc}"
            if attempt < 3:
                await asyncio.sleep(2.0 * (attempt + 1))
    raise RemoteStoreError(last or "workflow dispatch failed")
