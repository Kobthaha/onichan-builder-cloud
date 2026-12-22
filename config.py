"""Environment configuration for the IPA / APK / EXE build bot."""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """Raised when the environment is not usable."""


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"missing env var {name}")
    return value


def _optional(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _optional_repo(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value and (value.count("/") != 1 or not all(part.strip() for part in value.split("/"))):
        raise ConfigError(f"{name} must be owner/name")
    return value


@dataclass(frozen=True)
class Config:
    bot_token: str
    github_token: str
    repo: str
    workflow: str
    branch: str
    allowed_users: frozenset[int]
    poll_interval: float
    dispatch_timeout: float
    build_timeout: float
    max_download_mb: float
    upload_repo: str
    upload_workflow: str
    apk_workflow: str
    upload_branch: str
    eta_fallback: float
    apk_eta_fallback: float
    exe_workflow: str = "build-exe.yml"
    exe_eta_fallback: float = 300.0
    # Public host repo that runs the build workflows; empty = run in upload repo.
    build_repo: str = ""
    build_branch: str = "main"
    # macOS runner labels tried in order when a queued build gets no machine.
    runner_labels: tuple[str, ...] = ("macos-15", "macos-15-intel")
    runner_rotate_seconds: float = 30.0
    ai_base_url: str = "http://127.0.0.1:11434/v1"
    ai_api_key: str = ""
    ai_model: str = ""
    ai_timeout: float = 300.0
    ai_max_tokens: int = 8192
    ai_context_chars: int = 40000
    ai_temperature: float = 0.2
    telegram_api_base: str = ""
    telegram_api_local: bool = False
    # Cloud persistence + self-chaining (all optional; empty/0 restores plain local mode).
    data_repo: str = ""
    data_branch: str = "main"
    self_repo: str = ""
    self_workflow: str = "runner.yml"
    self_ref: str = "main"
    bot_lifetime: float = 0.0
    shutdown_grace: float = 1200.0
    handover_lead: float = 300.0

    @classmethod
    def from_env(cls) -> "Config":
        repo = _require("GITHUB_REPO")
        if repo.count("/") != 1:
            raise ConfigError("GITHUB_REPO must be owner/name")

        raw_users = _require("ALLOWED_USER_IDS")
        users = frozenset(
            int(part)
            for part in raw_users.replace(",", " ").split()
            if part.strip().isdigit()
        )
        if not users:
            raise ConfigError(
                "ALLOWED_USER_IDS must contain at least one numeric Telegram user id"
            )

        return cls(
            bot_token=_require("TELEGRAM_BOT_TOKEN"),
            github_token=_require("GITHUB_TOKEN"),
            repo=repo,
            workflow=_optional("WORKFLOW_FILE", "build-ipa.yml"),
            branch=_optional("DEFAULT_BRANCH", "main"),
            allowed_users=users,
            poll_interval=float(_optional("POLL_INTERVAL", "5")),
            dispatch_timeout=float(_optional("DISPATCH_TIMEOUT", "180")),
            build_timeout=float(_optional("BUILD_TIMEOUT", "2400")),
            max_download_mb=float(_optional("MAX_DOWNLOAD_MB", "200")),
            upload_repo=_optional("UPLOAD_REPO", ""),
            upload_workflow=_optional("UPLOAD_WORKFLOW", "build-ipa.yml"),
            apk_workflow=_optional("APK_WORKFLOW", "build-apk.yml"),
            upload_branch=_optional("UPLOAD_BRANCH", "main"),
            eta_fallback=float(_optional("ETA_FALLBACK_SECONDS", "150")),
            apk_eta_fallback=float(_optional("APK_ETA_FALLBACK_SECONDS", "240")),
            exe_workflow=_optional("EXE_WORKFLOW", "build-exe.yml"),
            exe_eta_fallback=float(_optional("EXE_ETA_FALLBACK_SECONDS", "300")),
            build_repo=_optional_repo("BUILD_REPO"),
            build_branch=_optional("BUILD_BRANCH", "main"),
            runner_labels=tuple(
                part.strip()
                for part in _optional("RUNNER_LABELS", "macos-15,macos-15-intel").split(",")
                if part.strip()
            ),
            runner_rotate_seconds=float(_optional("RUNNER_ROTATE_SECONDS", "30")),
            ai_base_url=_optional("AI_BASE_URL", "http://127.0.0.1:11434/v1"),
            ai_api_key=os.environ.get("AI_API_KEY", "").strip(),
            ai_model=_optional("AI_MODEL", ""),
            ai_timeout=float(_optional("AI_TIMEOUT", "300")),
            ai_max_tokens=int(_optional("AI_MAX_TOKENS", "8192")),
            ai_context_chars=int(_optional("AI_CONTEXT_CHARS", "40000")),
            ai_temperature=float(_optional("AI_TEMPERATURE", "0.2")),
            telegram_api_base=_optional("TELEGRAM_API_BASE", "").rstrip("/"),
            telegram_api_local=_optional("TELEGRAM_API_LOCAL", "0").strip().lower()
            in ("1", "true", "yes", "on"),
            data_repo=_optional_repo("GITHUB_DATA_REPO"),
            data_branch=_optional("DATA_BRANCH", "main"),
            self_repo=_optional_repo("SELF_REPO"),
            self_workflow=_optional("SELF_WORKFLOW", "runner.yml"),
            self_ref=_optional("SELF_REF", "main"),
            bot_lifetime=float(_optional("BOT_LIFETIME_SECONDS", "0")),
            shutdown_grace=float(_optional("SHUTDOWN_GRACE_SECONDS", "1200")),
            handover_lead=float(_optional("HANDOVER_LEAD_SECONDS", "300")),
        )
