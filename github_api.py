"""Minimal async GitHub REST client for Actions workflows and artifacts."""

from __future__ import annotations

import asyncio
import base64
import logging
import statistics
import time
from datetime import datetime
from typing import Any

import aiohttp

log = logging.getLogger("ipa-bot.github")

API = "https://api.github.com"
ETA_CACHE_TTL = 120.0
INLINE_FILE_MAX = 512 * 1024
INLINE_TOTAL_MAX = 8 * 1024 * 1024
BLOB_CONCURRENCY = 12


class GitHubError(RuntimeError):
    """GitHub API failure carrying status and body excerpt."""


class GitHub:
    def __init__(self, token: str, repo: str, session: aiohttp.ClientSession) -> None:
        self.repo = repo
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
        binaries and oversized files fall back to the blob endpoint.
        """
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
