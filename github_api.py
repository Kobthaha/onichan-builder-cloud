"""Minimal async GitHub REST client for Actions workflows and artifacts."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import statistics
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger("ipa-bot.github")

API = "https://api.github.com"
ETA_CACHE_TTL = 120.0
INLINE_FILE_MAX = 512 * 1024
INLINE_TOTAL_MAX = 8 * 1024 * 1024
BLOB_CONCURRENCY = 12
# GitHub's git/blobs endpoint rejects large base64 JSON bodies with HTTP 422
# ("input was too large to process"). Past these limits the branch is pushed
# with the git CLI instead, which handles big binaries fine.
GIT_PUSH_TOTAL_BYTES = 24 * 1024 * 1024
GIT_PUSH_FILE_BYTES = 20 * 1024 * 1024
ACTIVE_RUN_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")


class GitHubError(RuntimeError):
    """GitHub API failure carrying status and body excerpt."""


class GitHub:
    def __init__(self, token: str, repo: str, session: aiohttp.ClientSession) -> None:
        self.repo = repo
        self._token = token
        self._session = session
        self._eta_cache: dict[str, tuple[float, int | None]] = {}
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tg-ipa-bot/1.0",
        }

    async def _call(self, method: str, path: str, *, retries: int = 3, **kwargs: Any) -> Any:
        last = ""
        for attempt in range(retries + 1):
            async with self._session.request(
                method, f"{API}{path}", headers=self._headers, **kwargs
            ) as resp:
                if resp.status == 204:
                    return None
                if 200 <= resp.status < 300:
                    content_type = resp.headers.get("content-type") or ""
                    if "json" in content_type:
                        return await resp.json(content_type=None)
                    return await resp.text()

                body = await resp.text()
                last = f"HTTP {resp.status} on {method} {path}: {body[:300]}"

                if resp.status >= 500:
                    wait = 2 * (attempt + 1)
                elif resp.status in (403, 429):
                    retry_after = resp.headers.get("retry-after")
                    if resp.headers.get("x-ratelimit-remaining") == "0":
                        reset = int(resp.headers.get("x-ratelimit-reset", "0"))
                        wait = min(max(reset - int(time.time()), 5), 90)
                        log.warning("rate limited, sleeping %ss", wait)
                    elif retry_after or "rate limit" in body.lower():
                        wait = min(
                            int(retry_after)
                            if retry_after and retry_after.isdigit()
                            else 5 * (attempt + 1),
                            60,
                        )
                        log.warning("secondary rate limit, sleeping %ss", wait)
                    else:
                        raise GitHubError(last)
                else:
                    raise GitHubError(last)

                if attempt < retries:
                    await asyncio.sleep(wait)
        raise GitHubError(last)

    async def check(self) -> dict:
        return await self._call("GET", f"/repos/{self.repo}")

    async def dispatch(self, workflow: str, ref: str, inputs: dict[str, str]) -> None:
        await self._call(
            "POST",
            f"/repos/{self.repo}/actions/workflows/{workflow}/dispatches",
            json={"ref": ref, "inputs": inputs},
        )

    async def find_run(self, marker: str, baseline: int = 0) -> dict | None:
        """Newest build run whose title carries marker, past baseline."""
        data = await self._call(
            "GET",
            f"/repos/{self.repo}/actions/runs",
            params={"per_page": 20, "event": "workflow_dispatch"},
        )
        found: dict | None = None
        for run in (data or {}).get("workflow_runs") or []:
            if not str(run.get("path") or "").startswith(".github/workflows/build-"):
                continue
            if int(run.get("id") or 0) <= baseline:
                continue
            title = f"{run.get('display_title') or ''} {run.get('name') or ''}"
            if marker not in title:
                continue
            if found is None or int(run["id"]) > int(found["id"]):
                found = run
        return found

    async def newest_build_run_id(self) -> int:
        """Newest run that belongs to a build workflow, ignoring bot runs."""
        data = await self._call(
            "GET", f"/repos/{self.repo}/actions/runs", params={"per_page": 30}
        )
        ids = [
            int(r["id"])
            for r in (data or {}).get("workflow_runs") or []
            if str(r.get("path") or "").startswith(".github/workflows/build-")
        ]
        return max(ids, default=0)

    async def active_workflow_run_ids(
        self, workflow: str, *, exclude_events: tuple[str, ...] = ()
    ) -> set[int]:
        """Run ids of one workflow still queued or in progress."""
        data = await self._call(
            "GET",
            f"/repos/{self.repo}/actions/workflows/{workflow}/runs",
            params={"per_page": 50},
        )
        result: set[int] = set()
        for run in (data or {}).get("workflow_runs") or []:
            if str(run.get("status") or "") not in ACTIVE_RUN_STATUSES:
                continue
            if exclude_events and str(run.get("event") or "") in exclude_events:
                continue
            raw_id = run.get("id")
            if isinstance(raw_id, int) or (
                isinstance(raw_id, str) and raw_id.isdigit()
            ):
                result.add(int(raw_id))
        return result

    async def newest_run_id(self, branch: str | None = None) -> int:
        params: dict[str, object] = {"per_page": 10}
        if branch:
            params["branch"] = branch
            params["event"] = "workflow_dispatch"
        data = await self._call(
            "GET",
            f"/repos/{self.repo}/actions/runs",
            params=params,
        )
        runs = (data or {}).get("workflow_runs") or []
        return max((int(r["id"]) for r in runs), default=0)

    async def get_run(self, run_id: int) -> dict:
        return await self._call("GET", f"/repos/{self.repo}/actions/runs/{run_id}")

    async def artifacts(self, run_id: int) -> list[dict]:
        data = await self._call(
            "GET", f"/repos/{self.repo}/actions/runs/{run_id}/artifacts"
        )
        return (data or {}).get("artifacts") or []

    async def average_duration(self, workflow: str, sample: int = 5) -> int | None:
        """Median wall time of recent successful runs, cached briefly per workflow."""
        now = time.monotonic()
        cached = self._eta_cache.get(workflow)
        if cached is not None and now - cached[0] < ETA_CACHE_TTL:
            return cached[1]

        data = await self._call(
            "GET",
            f"/repos/{self.repo}/actions/workflows/{workflow}/runs",
            params={"per_page": 20},
        )
        durations: list[float] = []
        for run in (data or {}).get("workflow_runs") or []:
            if run.get("status") != "completed" or run.get("conclusion") != "success":
                continue
            start = run.get("created_at")
            end = run.get("updated_at")
            if not start or not end:
                continue
            try:
                a = datetime.fromisoformat(start.replace("Z", "+00:00"))
                b = datetime.fromisoformat(end.replace("Z", "+00:00"))
            except ValueError:
                continue
            durations.append((b - a).total_seconds())
            if len(durations) >= sample:
                break
        value = max(int(statistics.median(durations)), 30) if durations else None
        self._eta_cache[workflow] = (now, value)
        return value

    async def run_jobs(self, run_id: int) -> list[dict]:
        data = await self._call(
            "GET",
            f"/repos/{self.repo}/actions/runs/{run_id}/jobs",
            params={"per_page": 50},
        )
        return (data or {}).get("jobs") or []

    async def rerun_failed_jobs(self, run_id: int) -> bool:
        """Re-run failed/cancelled jobs; False when GitHub refuses (e.g. already rerun)."""
        try:
            await self._call(
                "POST",
                f"/repos/{self.repo}/actions/runs/{run_id}/rerun-failed-jobs",
            )
        except GitHubError as exc:
            log.warning("rerun failed jobs for run %s: %s", run_id, exc)
            return False
        return True

    async def cancel(self, run_id: int) -> None:
        await self._call("POST", f"/repos/{self.repo}/actions/runs/{run_id}/cancel")

    async def _blob(self, data: bytes) -> str:
        payload = await self._call(
            "POST",
            f"/repos/{self.repo}/git/blobs",
            json={"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"},
        )
        return payload["sha"]

    async def push_branch(
        self, branch: str, files: dict[str, bytes], message: str
    ) -> None:
        """Create an orphan commit carrying files and point a fresh branch at it.

        Small UTF-8 text files ride inline in the tree request (one call);
        binaries and oversized files fall back to the blob endpoint. When the
        payload is too big for the blob endpoint, push with the git CLI.
        """
        total = sum(len(d) for d in files.values())
        if total >= GIT_PUSH_TOTAL_BYTES or any(
            len(d) >= GIT_PUSH_FILE_BYTES for d in files.values()
        ):
            await self._push_branch_git(branch, files, message)
            return

        entries: list[dict[str, str]] = []
        inline_total = 0
        pending: list[tuple[str, bytes]] = []
        for path, data in files.items():
            if len(data) <= INLINE_FILE_MAX and inline_total + len(data) <= INLINE_TOTAL_MAX:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    entries.append(
                        {"path": path, "mode": "100644", "type": "blob", "content": text}
                    )
                    inline_total += len(data)
                    continue
            pending.append((path, data))

        if pending:
            semaphore = asyncio.Semaphore(BLOB_CONCURRENCY)

            async def one(path: str, data: bytes) -> dict[str, str]:
                async with semaphore:
                    sha = await self._blob(data)
                return {"path": path, "mode": "100644", "type": "blob", "sha": sha}

            entries.extend(await asyncio.gather(*(one(p, d) for p, d in pending)))

        tree = await self._call(
            "POST", f"/repos/{self.repo}/git/trees", json={"tree": entries}
        )
        commit = await self._call(
            "POST",
            f"/repos/{self.repo}/git/commits",
            json={"message": message, "tree": tree["sha"], "parents": []},
        )
        await self._call(
            "POST",
            f"/repos/{self.repo}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]},
        )

    def _remote_url(self) -> str:
        return f"https://github.com/{self.repo}.git"

    async def _git(
        self, cmd: list[str], env: dict[str, str], timeout: float = 180.0
    ) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise GitHubError(f"git unavailable for large upload: {exc}") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise GitHubError(f"git command timed out after {int(timeout)}s") from exc
        if proc.returncode != 0:
            raw = (err or out).decode("utf-8", "replace").strip()
            for secret in (
                self._token,
                base64.b64encode(f"x-access-token:{self._token}".encode()).decode(),
            ):
                if secret:
                    raw = raw.replace(secret, "***")
            raise GitHubError(
                f"git push failed (exit {proc.returncode}): {raw[:300]}"
            )

    async def _push_branch_git(
        self, branch: str, files: dict[str, bytes], message: str
    ) -> None:
        tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="onichan-upload-")
        root = Path(tmp)

        def write_tree() -> None:
            for path, data in files.items():
                parts = [p for p in path.split("/") if p and p not in (".", "..")]
                if not parts or ".git" in parts:
                    continue
                dest = root.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)

        try:
            await asyncio.to_thread(write_tree)
            auth = base64.b64encode(
                f"x-access-token:{self._token}".encode()
            ).decode("ascii")
            env = {
                **os.environ,
                "HOME": tmp,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
            }
            git = [
                "git",
                "-C",
                tmp,
                "-c",
                f"http.https://github.com/.extraheader=AUTHORIZATION: basic {auth}",
                "-c",
                "user.name=onichan-builder",
                "-c",
                "user.email=onichan-builder@users.noreply.github.com",
                # Level 1 keeps push CPU low; GitHub recompresses server-side.
                "-c",
                "core.compression=1",
            ]
            t0 = time.monotonic()
            await self._git(git + ["init", "-q"], env)
            await self._git(git + ["add", "-A", "-f"], env)
            await self._git(git + ["commit", "-q", "-m", message], env)
            await self._git(
                git
                + ["push", "-q", self._remote_url(), f"HEAD:refs/heads/{branch}"],
                env,
                timeout=420.0,
            )
            log.info(
                "git-pushed %d files (%d bytes) to %s in %.1fs",
                len(files),
                sum(len(d) for d in files.values()),
                branch,
                time.monotonic() - t0,
            )
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)

    async def delete_branch(self, branch: str) -> None:
        try:
            await self._call("DELETE", f"/repos/{self.repo}/git/refs/heads/{branch}")
        except GitHubError as exc:
            if "HTTP 404" in str(exc) or "HTTP 422" in str(exc):
                return
            raise

    async def download(self, artifact_id: int) -> bytes:
        url = f"{API}/repos/{self.repo}/actions/artifacts/{artifact_id}/zip"
        async with self._session.get(
            url, headers=self._headers, allow_redirects=False
        ) as resp:
            if 200 <= resp.status < 300:
                return await resp.read()
            location = resp.headers.get("Location")
            if resp.status not in (301, 302, 303, 307, 308) or not location:
                body = await resp.text()
                raise GitHubError(f"artifact download HTTP {resp.status}: {body[:200]}")
        async with self._session.get(location) as resp:
            if not 200 <= resp.status < 300:
                body = await resp.text()
                raise GitHubError(f"artifact blob HTTP {resp.status}: {body[:200]}")
            return await resp.read()
