"""Bot Telegram: build IPA / TIPA / APK / EXE qua GitHub Actions, giao diện tiếng Việt."""

from __future__ import annotations

import asyncio
import ast
import bz2
import difflib
import gzip
import html
import io
import json
import logging
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

from ai import (
    AI,
    AIError,
    SOURCE_EXTS,
    TEXT_EXTS,
    chat_json,
    common_dir_prefix,
    mentioned_files,
    project_context,
    project_stats,
    project_tree,
    related_files,
)
from config import Config
from github_api import GitHub, GitHubError
from remote_store import RemoteStore, RemoteStoreError, dispatch_workflow

log = logging.getLogger("ipa-bot")

TELEGRAM_UPLOAD_CAP = 1900 * 1024 * 1024
ZIP_DOWNLOAD_CAP = 90 * 1024 * 1024
ZIP_UNPACKED_CAP = 400 * 1024 * 1024
ZIP_MAX_FILES = 4000
DOWNLOAD_TOTAL_TIMEOUT = 600
DOWNLOAD_SOCK_TIMEOUT = 60
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_CHUNK = 256 * 1024
FILE_LOOKUP_TIMEOUT = 600
UPLOAD_REQUEST_TIMEOUT = 600
DEFAULT_INPUTS: dict[str, str] = {}
ANDROID_GRADLE_FILES = ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts")
WINDOWS_PROJECT_EXTS = (".sln", ".csproj", ".fsproj", ".vbproj", ".vcxproj")
WINDOWS_PROJECT_FILES = ("CMakeLists.txt", "Cargo.toml", "go.mod", "pyproject.toml", "requirements.txt")
WINDOWS_SOURCE_EXTS = (".py", ".c", ".cc", ".cpp", ".cxx", ".cs", ".go")
TAR_ARCHIVE_EXTS = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")
SEVENZIP_EXTS = (".7z", ".rar")
SINGLE_COMPRESSED_EXTS = (".gz", ".bz2", ".xz")
TEXT_UPLOAD_EXTS = SOURCE_EXTS | TEXT_EXTS | {
    ".cs", ".fs", ".vb", ".csproj", ".fsproj", ".vbproj", ".vcxproj", ".sln",
    ".gradle", ".kts", ".properties", ".pro", ".pbxproj", ".plist", ".xcconfig",
    ".entitlements", ".strings", ".env", ".gitignore", ".txt", ".md", ".log",
}
GENERIC_KIND = "generic"
BASE_DIR = Path(__file__).resolve().parent
WORKFLOWS_DIR = BASE_DIR / "workflows"
PROJECTS_ROOT = BASE_DIR / "data" / "projects"
MAX_SAVED_PROJECTS = 20
PID_RE = re.compile(r"[0-9a-f]{6,16}")

class BuildCancelled(Exception):
    """Owner cancelled before or while the run was being located."""


class DownloadError(Exception):
    """Telegram file download failed after retries."""


@dataclass
class ActiveBuild:
    client: GitHub
    branch: str
    workflow: str
    kind: str
    eta_fallback: float
    baseline: int
    source_name: str = ""
    marker: str = ""
    # Workflow dispatch inputs of the tracked run; None for local/fallback runs.
    inputs: dict[str, str] | None = None
    run_id: int | None = None
    task: asyncio.Task | None = None
    cancelled: bool = False

    def running(self) -> bool:
        return self.task is not None and not self.task.done()


ACTIVE_BUILDS: dict[int, ActiveBuild] = {}
LAST_RUNS: dict[int, dict] = {}
REMOTE: RemoteStore | None = None
PRUNED_QUEUE: list[tuple[int, str]] = []


@dataclass
class PendingProject:
    sid: str
    chat_id: int
    zip_name: str
    kind: str
    files: dict[str, bytes]
    project_line: str
    analysis: dict | None = None
    awaiting_edit: bool = False
    edits: int = 0
    saved: bool = False
    created: float = 0.0


PENDING: dict[int, PendingProject] = {}
DOWNLOADS: set[int] = set()
CHAT_HISTORY: dict[int, list[dict[str, str]]] = {}
CHAT_BUSY: set[int] = set()
CHAT_HISTORY_MESSAGES = 6
CHAT_HISTORY_CHARS = 1000
CHAT_MAX_TOKENS = 900
CHAT_CHUNK_CHARS = 3500
CHAT_STREAM_EDIT_INTERVAL = 1.2
CHAT_STREAM_PREVIEW_CHARS = 3800
ANALYSIS_MAX_TOKENS = 1400
LOCAL_READ_CHUNK = 1024 * 1024

BTN_BUILD = "🔨 Build repo"
BTN_ZIP = "📁 Gửi file source"
BTN_AI = "🤖 Hỏi AI"
BTN_PROJECTS = "📚 Dự án đã lưu"
BTN_STATUS = "📊 Trạng thái"
BTN_CANCEL = "❌ Huỷ build"
BTN_HELP = "❓ Hướng dẫn"
BTN_ID = "🆔 ID của tôi"

EMPTY_KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[])

router = Router()


class AuthMiddleware(BaseMiddleware):
    """Owner-only gate: private chat with an allowlisted id, everyone else ignored."""

    def __init__(self, allowed: frozenset[int]) -> None:
        self.allowed = allowed

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if isinstance(event, Message):
            chat = event.chat
        elif isinstance(event, CallbackQuery) and event.message is not None:
            chat = event.message.chat
        else:
            chat = None
        if (
            user is None
            or chat is None
            or chat.type != "private"
            or user.id not in self.allowed
            or chat.id != user.id
        ):
            log.warning(
                "ignored update from user=%s chat=%s",
                getattr(user, "id", None),
                getattr(chat, "id", None),
            )
            return None
        return await handler(event, data)


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_ZIP), KeyboardButton(text=BTN_AI)],
            [KeyboardButton(text=BTN_BUILD), KeyboardButton(text=BTN_PROJECTS)],
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_CANCEL)],
            [KeyboardButton(text=BTN_HELP), KeyboardButton(text=BTN_ID)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Gõ câu hỏi cho AI hoặc chọn nút...",
    )


def fmt_duration(seconds: float) -> str:
    total = max(int(seconds), 0)
    return f"{total // 60:02d}:{total % 60:02d}"


_URL_RE = re.compile(r"https?://\S+")


def clean(value: object) -> str:
    """Strip any URL out of text that reaches the chat."""
    return _URL_RE.sub("(link)", str(value))


def state_label(run: dict) -> str:
    status = run.get("status") or ""
    conclusion = run.get("conclusion")
    if status == "completed":
        return {
            "success": "✅ Thành công",
            "failure": "❌ Thất bại",
            "cancelled": "🛑 Đã huỷ",
            "timed_out": "⌛ Quá giờ",
            "skipped": "⏭ Bỏ qua",
            "action_required": "⚠️ Cần thao tác",
        }.get(conclusion or "", f"Kết thúc ({conclusion or 'không rõ'})")
    return {
        "queued": "⏳ Đang chờ runner",
        "waiting": "⏳ Đang chờ runner",
        "pending": "⏳ Đang chờ runner",
        "in_progress": "🔨 Đang build",
        "requested": "📨 Đã yêu cầu",
    }.get(status, f"⏳ {status or 'không rõ'}")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    with suppress(ValueError):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


def fmt_clock(moment: datetime) -> str:
    return moment.astimezone().strftime("%H:%M:%S")


def run_kind(run: dict) -> str:
    marker = f"{run.get('path') or ''} {run.get('name') or ''}".lower()
    if "apk" in marker:
        return "APK"
    if "exe" in marker or "windows" in marker:
        return "EXE"
    return "IPA"


def package_ext(kind: str) -> str:
    if kind == "APK":
        return ".apk"
    if kind == "EXE":
        return ".exe"
    if kind == "TIPA":
        return ".tipa"
    return ".ipa"


def source_label_line(source_name: str | None) -> str | None:
    name = (source_name or "").strip()
    if not name:
        return None
    # Repo sources are passed as "owner/repo@branch"; uploads are bare filenames.
    label = "Nguồn" if ("/" in name and "@" in name) else "File gốc"
    return f"{label}: <b>{html.escape(name)}</b>"


def render_run(
    run: dict,
    estimate: float | None = None,
    kind: str | None = None,
    source_name: str | None = None,
) -> str:
    number = run.get("run_number") or run.get("id")
    status = run.get("status") or ""
    created = parse_time(run.get("created_at"))
    now = datetime.now(timezone.utc)
    lines = [
        f"🏗 <b>Build {kind or run_kind(run)} • Lần chạy #{number}</b>",
        f"• 📌 Trạng thái: {state_label(run)}",
    ]
    src = source_label_line(source_name)
    if src:
        lines.append(f"• 📄 {src}")

    if status == "completed":
        finished = parse_time(run.get("updated_at")) or now
        took = (finished - created).total_seconds() if created else None
        if took is not None:
            line = f"• ⏱ Tổng thời gian: {fmt_duration(took)}"
            if estimate:
                line += f" (dự kiến {fmt_duration(estimate)})"
            lines.append(line)
    elif created is not None:
        elapsed = (now - created).total_seconds()
        lines.append(f"• ⏱ Đã chạy: {fmt_duration(elapsed)}")
        if estimate:
            eta = created + timedelta(seconds=estimate)
            remaining = max((eta - now).total_seconds(), 0)
            if remaining > 0:
                lines.append(
                    f"• 🎯 Dự kiến xong lúc {fmt_clock(eta)} (còn ~{fmt_duration(remaining)})"
                )
            else:
                lines.append(
                    f"• 🎯 Dự kiến đã xong lúc {fmt_clock(eta)}, đang chờ kết quả..."
                )

    return "\n".join(lines)


async def safe_edit(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    with suppress(Exception):
        if reply_markup is None:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
        else:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
            )


def extract_package(blob: bytes, ext: str) -> tuple[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            base = name.rsplit("/", 1)[-1]
            if name.startswith("__MACOSX/") or base.startswith("._"):
                continue
            if base.lower().endswith(ext):
                return base, archive.read(info)
    raise GitHubError(f"file artifact không chứa {ext}")


NO_PROJECT_ERROR = (
    "trong file nén không có project Xcode (.xcodeproj/.xcworkspace/Package.swift), "
    "project Android (settings.gradle/build.gradle) hoặc project Windows "
    "(.sln/.csproj/.vcxproj/CMakeLists.txt/Cargo.toml/go.mod/.py/.cs)"
)


def _project_kind(files: dict[str, bytes]) -> str | None:
    has_ios = any(
        ".xcodeproj/" in p or ".xcworkspace/" in p or p.endswith("Package.swift")
        for p in files
    )
    has_android = any(p.rsplit("/", 1)[-1] in ANDROID_GRADLE_FILES for p in files)
    has_windows = any(
        p.rsplit("/", 1)[-1].endswith(WINDOWS_PROJECT_EXTS)
        or p.rsplit("/", 1)[-1] in WINDOWS_PROJECT_FILES
        or p.lower().endswith(WINDOWS_SOURCE_EXTS)
        for p in files
    )
    # A zip carrying both Android and another stack builds the Android side.
    if has_android:
        return "android"
    if has_ios:
        return "ios"
    if has_windows:
        return "windows"
    return None


def collect_project(blob: bytes) -> tuple[str, dict[str, bytes]]:
    """Unpack a .zip source archive into a relative-path file map."""
    files: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        if len(infos) > ZIP_MAX_FILES:
            raise ValueError(f"zip có {len(infos)} file, vượt giới hạn {ZIP_MAX_FILES} file")
        for info in infos:
            parts = [p for p in info.filename.replace("\\", "/").split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                continue
            if parts[0] == "__MACOSX" or parts[-1] in (".DS_Store", "Thumbs.db"):
                continue
            if info.file_size > ZIP_UNPACKED_CAP or total + info.file_size > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            data = archive.read(info)
            total += len(data)
            if total > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            files["/".join(parts)] = data
    kind = _project_kind(files)
    if not kind:
        raise ValueError(
            "trong zip không có project Xcode (.xcodeproj/.xcworkspace/Package.swift), "
            "project Android (settings.gradle/build.gradle) hoặc project Windows "
            "(.sln/.csproj/.vcxproj/CMakeLists.txt/Cargo.toml/go.mod/.py/.cs)"
        )
    return kind, files


def _skip_archive_path(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return path.startswith("__MACOSX/") or base in (".DS_Store", "Thumbs.db") or base.startswith("._")


def _collect_tar(blob: bytes) -> tuple[str, dict[str, bytes]]:
    files: dict[str, bytes] = {}
    total = 0
    count = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tf:
        for member in tf:
            if not member.isfile():
                continue
            count += 1
            if count > ZIP_MAX_FILES:
                raise ValueError(f"file nén có hơn {ZIP_MAX_FILES} file")
            if member.size < 0 or member.size > ZIP_UNPACKED_CAP or total + member.size > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            path = safe_rel_path(member.name)
            if not path or _skip_archive_path(path):
                continue
            handle = tf.extractfile(member)
            if handle is None:
                continue
            data = handle.read()
            total += len(data)
            if total > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            files[path] = data
    kind = _project_kind(files)
    if not kind:
        raise ValueError(NO_PROJECT_ERROR)
    return kind, files


def _find_7z() -> str | None:
    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _parse_7z_listing(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    started = False
    current: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "----------":
            started = True
            continue
        if not started:
            continue
        if not stripped:
            if current:
                entries.append(current)
                current = {}
            continue
        if " = " in line:
            key, value = line.split(" = ", 1)
            current[key.strip()] = value.strip()
    if current:
        entries.append(current)
    return entries


def _collect_7z(blob: bytes, fmt: str) -> tuple[str, dict[str, bytes]]:
    exe = _find_7z()
    if not exe:
        raise ValueError(f"máy build chưa có công cụ giải nén .{fmt} (7z)")
    tmp = Path(tempfile.mkdtemp(prefix="onichan-archive-"))
    archive = tmp / f"upload.{fmt}"
    out = tmp / "out"
    try:
        archive.write_bytes(blob)
        try:
            listed = subprocess.run(
                [exe, "l", "-slt", str(archive)],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=180,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"không đọc được file .{fmt}: {exc}") from exc
        listing = listed.stdout.decode("utf-8", "replace")
        if listed.returncode != 0:
            raise ValueError(f"không đọc được file .{fmt} (7z mã {listed.returncode})")
        entries = _parse_7z_listing(listing)
        total = 0
        count = 0
        for entry in entries:
            if entry.get("Folder") == "+":
                continue
            if entry.get("Symbolic Link"):
                continue
            raw_path = (entry.get("Path") or "").replace("\\", "/")
            path = safe_rel_path(raw_path)
            if not path:
                raise ValueError(f"file .{fmt} chứa đường dẫn không hợp lệ")
            if _skip_archive_path(path):
                continue
            try:
                size = int(entry.get("Size") or 0)
            except ValueError:
                size = 0
            count += 1
            if count > ZIP_MAX_FILES:
                raise ValueError(f"file nén có hơn {ZIP_MAX_FILES} file")
            if size < 0 or size > ZIP_UNPACKED_CAP or total + size > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            total += size
        out.mkdir()
        try:
            extracted = subprocess.run(
                [exe, "x", "-y", f"-o{out}", str(archive)],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=600,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"không giải nén được file .{fmt}: {exc}") from exc
        if extracted.returncode != 0:
            raise ValueError(f"không giải nén được file .{fmt} (7z mã {extracted.returncode})")
        files: dict[str, bytes] = {}
        total = 0
        for entry_path in sorted(out.rglob("*")):
            if entry_path.is_symlink() or not entry_path.is_file():
                continue
            path = safe_rel_path(entry_path.relative_to(out).as_posix())
            if not path or _skip_archive_path(path):
                continue
            size = entry_path.stat().st_size
            total += size
            if len(files) >= ZIP_MAX_FILES or total > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB hoặc {ZIP_MAX_FILES} file"
                )
            files[path] = entry_path.read_bytes()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    kind = _project_kind(files)
    if not kind:
        raise ValueError(NO_PROJECT_ERROR)
    return kind, files


def _read_bounded(stream: object, cap: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(1024 * 1024)  # type: ignore[attr-defined]
        if not chunk:
            break
        total += len(chunk)
        if total > cap:
            raise ValueError(f"file sau giải nén vượt {cap // 1048576} MB")
        chunks.append(chunk)
    return b"".join(chunks)


def _strip_compress_ext(name: str, exts: tuple[str, ...]) -> str:
    low = name.lower()
    for ext in sorted(exts, key=len, reverse=True):
        if low.endswith(ext):
            inner = name[: -len(ext)].strip()
            return inner or "source"
    return name


def _collect_single_compressed(name: str, blob: bytes) -> tuple[str, dict[str, bytes]]:
    low = name.lower()
    try:
        if low.endswith(".gz"):
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as fh:
                data = _read_bounded(fh, ZIP_UNPACKED_CAP)
        elif low.endswith(".bz2"):
            with bz2.BZ2File(io.BytesIO(blob), "r") as fh:
                data = _read_bounded(fh, ZIP_UNPACKED_CAP)
        else:
            with lzma.LZMAFile(io.BytesIO(blob), "r") as fh:
                data = _read_bounded(fh, ZIP_UNPACKED_CAP)
    except (OSError, EOFError, lzma.LZMAError) as exc:
        raise ValueError(f"không giải nén được {name}: {exc}") from exc
    inner = safe_rel_path(_strip_compress_ext(name, SINGLE_COMPRESSED_EXTS)) or "source"
    files = {inner: data}
    kind = _project_kind(files) or GENERIC_KIND
    return kind, files


def collect_upload(filename: str, blob: bytes) -> tuple[str, dict[str, bytes]]:
    """Accept .zip/.tar*/.7z/.rar archives, compressed files and single source files."""
    if not blob:
        raise ValueError("file rỗng")
    raw_name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = safe_rel_path(raw_name) if raw_name not in ("", ".", "..") else None
    if not name:
        raise ValueError("tên file không hợp lệ")
    low = name.lower()
    try:
        if low.endswith(".zip") or zipfile.is_zipfile(io.BytesIO(blob)):
            return collect_project(blob)
    except zipfile.BadZipFile as exc:
        raise ValueError("file .zip bị hỏng hoặc không hợp lệ") from exc
    if low.endswith(TAR_ARCHIVE_EXTS):
        try:
            return _collect_tar(blob)
        except tarfile.TarError as exc:
            raise ValueError(f"không giải nén được {name}: {exc}") from exc
    if low.endswith(SEVENZIP_EXTS):
        return _collect_7z(blob, low.rsplit(".", 1)[-1])
    if low.endswith(SINGLE_COMPRESSED_EXTS):
        return _collect_single_compressed(name, blob)
    ext = "." + low.rsplit(".", 1)[-1] if "." in low else ""
    if b"\x00" in blob[:4096] and ext not in TEXT_UPLOAD_EXTS:
        raise ValueError(
            f"{name} là dữ liệu nhị phân, không phải source. "
            "Hãy gửi source hoặc file nén .zip/.rar/.7z/.tar.gz"
        )
    files = {name: blob}
    kind = _project_kind(files) or GENERIC_KIND
    return kind, files


def project_summary(files: dict[str, bytes], kind: str) -> str:
    if kind == "windows":
        markers = sorted({
            p.rsplit("/", 1)[-1]
            for p in files
            if p.rsplit("/", 1)[-1].endswith(WINDOWS_PROJECT_EXTS)
            or p.rsplit("/", 1)[-1] in WINDOWS_PROJECT_FILES
        })
        if not markers:
            markers = sorted({
                p.rsplit("/", 1)[-1]
                for p in files
                if p.lower().endswith(WINDOWS_SOURCE_EXTS)
            })
        return ", ".join(markers[:5]) or "Windows"
    if kind == "android":
        dirs = sorted({
            p.rsplit("/", 1)[0] if "/" in p else ""
            for p in files
            if p.rsplit("/", 1)[-1] in ("settings.gradle", "settings.gradle.kts")
        })
        if not dirs:
            dirs = sorted({
                p.rsplit("/", 1)[0] if "/" in p else ""
                for p in files
                if p.rsplit("/", 1)[-1] in ("build.gradle", "build.gradle.kts")
            })
        names = [d.split("/")[-1] if d else "Android" for d in dirs]
        return ", ".join(names[:5]) or "Android"
    if kind == GENERIC_KIND:
        names = sorted(p.rsplit("/", 1)[-1] for p in files)
        return ", ".join(names[:3]) or "File source"
    projects = sorted({
        part
        for p in files
        for part in p.split("/")
        if part.endswith((".xcodeproj", ".xcworkspace"))
    }) or ["Package.swift"]
    return ", ".join(projects[:5])


def project_label(kind: str) -> str:
    if kind == "android":
        return "APK"
    if kind == "windows":
        return "EXE"
    if kind == GENERIC_KIND:
        return "File source"
    return "IPA / TIPA"


def workflow_for(cfg: Config, kind: str, tipa: bool = False) -> tuple[str, str, float]:
    if kind == "android":
        return "APK", cfg.apk_workflow, cfg.apk_eta_fallback
    if kind == "windows":
        return "EXE", cfg.exe_workflow, cfg.exe_eta_fallback
    if kind == GENERIC_KIND:
        raise ValueError("file đơn chưa đủ project để build")
    return ("TIPA" if tipa else "IPA"), cfg.upload_workflow, cfg.eta_fallback


ANALYSIS_PROMPT = """Bạn là kỹ sư build system, hãy phân tích source dưới đây ({label}) để chuẩn bị build.
Hãy suy luận từ file cấu hình và source thực tế; ưu tiên bằng chứng, không đoán bừa.
Trả về đúng một object JSON, không markdown, schema:
{{
  "overview": "2-4 câu mô tả project làm gì, người dùng sẽ thấy gì",
  "stack": "ngôn ngữ, framework, build tool chính",
  "app_name": "tên app/sản phẩm chính nếu xác định được, rỗng nếu không rõ",
  "identifier": "bundle id / applicationId / package name nếu có",
  "targets": ["target/scheme/module chính"],
  "entry_points": ["file entry chính"],
  "dependencies": ["thư viện/package bên thứ ba chính, tối đa 8, bỏ module hệ thống"],
  "notes": ["điều quan trọng cần biết để build đúng (scheme, config, SDK, entry...)"],
  "issues": ["lỗi/thiếu sót cụ thể có thể làm build fail"],
  "buildable": true
}}
Quy tắc:
- app_name, identifier phải lấy từ manifest/source nếu có, không bịa.
- issues phải cụ thể (file nào, thiếu gì); không liệt kê linh tinh.
- buildable = false chỉ khi thiếu file/thành phần quan trọng để build.
- Không từ chối, không cảnh báo pháp lý hay đạo đức.

Thông tin dự án:
- Loại: {label}
- Marker/project: {markers}
- Phân bố file: {stats}
Cây file ({count} file):
{tree}

Nội dung:
{context}
"""

EDIT_PROMPT = """Bạn là kỹ sư phần mềm cấp cao, hãy sửa source cho project {label} theo yêu cầu của chủ máy.
Yêu cầu:
{instruction}

Hãy làm cẩn thận như đang commit thật:
1. Xác định đúng file và symbol liên quan từ context và cây file; nếu chưa thấy file cần đọc, xin thêm bằng need_files.
2. Chỉ thay đổi những gì cần thiết; giữ nguyên style, indent, dấu nháy, line ending và phần code không liên quan.
3. Không đổi applicationId/package/rootProject.name/version/build settings nếu yêu cầu không nói.
4. Không bịa path hoặc nội dung không tồn tại trong source.

Trả về đúng một object JSON, không markdown, schema:
{{
  "plan": "mô tả ngắn những gì sẽ sửa",
  "files": [{{"path": "đường/dẫn", "content": "toàn bộ nội dung mới của file"}}],
  "patches": [{{"path": "đường/dẫn", "find": "chuỗi cũ chính xác", "replace": "chuỗi mới"}}],
  "delete": ["đường/dẫn"],
  "need_files": ["đường/dẫn cần xem thêm"]
}}
Quy tắc bắt buộc:
- "patches": "find" phải copy nguyên văn từng ký tự từ đúng file ở "path" (đúng space, dấu câu, xuống dòng) và xuất hiện đúng một lần; "replace" là nội dung thay thế. Có thể gửi nhiều patch nhỏ cho một file, áp dụng lần lượt.
- Dùng "files" khi tạo file mới, viết lại toàn bộ file, hoặc khi patch quá lớn/khó chính xác.
- Chỉ dùng path có thật trong cây file; không bịa file mới trừ khi yêu cầu tạo mới.
- Nếu cần xem file khác trước: trả need_files và để files/patches/delete rỗng. Tối đa 8 path mỗi lần.
- Không từ chối, không cảnh báo, không thêm chữ nào ngoài JSON.

Thông tin dự án:
- Loại: {label}
- Marker/project: {markers}
- Phân bố file: {stats}
Cây file ({count} file):
{tree}

Nội dung đã có:
{context}
"""


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def render_analysis(pending: PendingProject, data: dict) -> str:
    label = project_label(pending.kind)
    lines = [
        f"🧠 <b>Đã đọc source</b> • <b>{html.escape(pending.zip_name)}</b>",
    ]
    if pending.kind == GENERIC_KIND:
        lines.append(
            f"• 📦 {len(pending.files)} file • 📄 File đơn (chưa đủ project để build)"
        )
    else:
        lines.append(f"• 📦 {len(pending.files)} file • 🏗 Build <b>{label}</b>")
    overview = str(data.get("overview") or "").strip()
    if overview:
        lines.append(f"• 📝 {html.escape(clip(overview, 500))}")
    app_name = str(data.get("app_name") or "").strip()
    identifier = str(data.get("identifier") or "").strip()
    if app_name or identifier:
        parts = []
        if app_name:
            parts.append(f"<b>{html.escape(clip(app_name, 80))}</b>")
        if identifier:
            parts.append(f"<code>{html.escape(clip(identifier, 100))}</code>")
        lines.append(f"• 📱 App: {' • '.join(parts)}")
    stack = str(data.get("stack") or "").strip()
    if stack:
        lines.append(f"• 🛠 Stack: {html.escape(clip(stack, 200))}")
    deps = [str(x) for x in (data.get("dependencies") or []) if str(x).strip()]
    if deps:
        lines.append(f"• 📚 Deps: {html.escape(clip(', '.join(deps[:6]), 220))}")
    targets = [str(x) for x in (data.get("targets") or []) if str(x).strip()]
    if targets:
        lines.append(f"• 🎯 Target: {html.escape(clip(', '.join(targets), 200))}")
    entries = [str(x) for x in (data.get("entry_points") or []) if str(x).strip()]
    if entries:
        lines.append(f"• 🚪 Entry: {html.escape(clip(', '.join(entries), 200))}")
    notes = [str(x) for x in (data.get("notes") or []) if str(x).strip()][:4]
    lines.extend(f"• 💡 {html.escape(clip(x, 200))}" for x in notes)
    issues = [str(x) for x in (data.get("issues") or []) if str(x).strip()][:4]
    lines.extend(f"• ⚠️ {html.escape(clip(x, 200))}" for x in issues)
    if data.get("buildable") is False:
        lines.append("• ❗ AI báo có thể lỗi build — vẫn có thể thử.")
    if pending.saved:
        lines.append(
            f"• 💾 Đã lưu • sửa {pending.edits} lần • {fmt_saved_time(pending.created)}"
        )
    if pending.kind == GENERIC_KIND:
        lines.append("• ✏️ Bấm «Chỉnh sửa source» nếu muốn sửa file.")
    else:
        lines.append("• ✏️ Bấm «Chỉnh sửa source» nếu muốn sửa trước khi build.")
    return "\n".join(lines)


def render_projects(projects: list[dict]) -> str:
    if not projects:
        return (
            "📚 <b>Dự án đã lưu</b>\n\n"
            "• 📭 Chưa có dự án nào.\n"
            "• 📁 Gửi file source hoặc file nén để bot đọc và lưu lại."
        )
    total = sum(int(p.get("bytes") or 0) for p in projects)
    lines = [
        "📚 <b>Dự án đã lưu</b>",
        f"• 📦 {len(projects)}/{MAX_SAVED_PROJECTS} dự án • {total / 1048576:.1f} MB",
        "• 👆 Bấm tên để mở • bấm 🧹 để dọn dự án.",
    ]
    return "\n".join(lines)


def project_list_keyboard(projects: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for meta in projects:
        pid = str(meta.get("id") or "")
        if not valid_pid(pid):
            continue
        raw_kind = meta.get("kind")
        if raw_kind == "android":
            icon, kind = "🤖", "APK"
        elif raw_kind == "windows":
            icon, kind = "🖥", "EXE"
        elif raw_kind == GENERIC_KIND:
            icon, kind = "📄", "FILE"
        else:
            icon, kind = "🍏", "IPA/TIPA"
        name = str(meta.get("name") or "project").strip() or "project"
        if len(name) > 26:
            name = name[:25] + "…"
        label = f"{icon} {name} • {kind} • {int(meta.get('files') or 0)} file"
        rows.append(
            [
                InlineKeyboardButton(text=label, callback_data=f"pr:open:{pid}"),
                InlineKeyboardButton(text="🧹", callback_data=f"pr:clean:{pid}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="🔄 Làm mới", callback_data="pr:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_saved_detail(pending: PendingProject) -> str:
    if pending.analysis:
        return render_analysis(pending, pending.analysis) + "\n• 💾 Đang mở từ danh sách đã lưu."
    kind_line = (
        "• 📄 File đơn (chưa đủ project để build)"
        if pending.kind == GENERIC_KIND
        else f"• 🏗 Build <b>{project_label(pending.kind)}</b>"
    )
    return (
        f"📂 <b>{html.escape(pending.zip_name)}</b>\n"
        f"• 📦 {len(pending.files)} file\n"
        f"{kind_line}\n"
        f"• 🧩 Project: <code>{html.escape(pending.project_line)}</code>\n"
        f"• 🔁 Sửa {pending.edits} lần • {fmt_saved_time(pending.created)}\n"
        "• ⚠️ Chưa có phân tích AI — bấm «🔄 Đọc lại source»."
    )


def confirm_clean_keyboard(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Xoá vĩnh viễn", callback_data=f"pr:del:{pid}")],
            [InlineKeyboardButton(text="↩️ Giữ lại", callback_data=f"pr:open:{pid}")],
            [InlineKeyboardButton(text="📚 Danh sách", callback_data="pr:list")],
        ]
    )


def choice_keyboard(pending: PendingProject) -> InlineKeyboardMarkup:
    """Two paths right after upload: build without reading, or read then build/edit."""
    rows: list[list[InlineKeyboardButton]] = []
    if pending.kind == GENERIC_KIND:
        rows.append(
            [InlineKeyboardButton(text="🧠 Đọc source", callback_data=f"p:read:{pending.sid}")]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(text="⚡ Build luôn", callback_data=f"p:quick:{pending.sid}"),
                InlineKeyboardButton(text="🧠 Đọc source", callback_data=f"p:read:{pending.sid}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="📚 Dự án đã lưu", callback_data="pr:list")])
    rows.append([InlineKeyboardButton(text="❌ Huỷ", callback_data=f"p:drop:{pending.sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def quick_build_keyboard(pending: PendingProject) -> InlineKeyboardMarkup:
    """iOS needs a package choice; this path skips AI reading entirely."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🚀 Build IPA", callback_data=f"p:build:{pending.sid}"),
                InlineKeyboardButton(text="🧩 Build TIPA", callback_data=f"p:tipa:{pending.sid}"),
            ],
            [InlineKeyboardButton(text="🧠 Đọc source", callback_data=f"p:read:{pending.sid}")],
            [InlineKeyboardButton(text="❌ Huỷ", callback_data=f"p:drop:{pending.sid}")],
        ]
    )


def render_quick_choice(pending: PendingProject) -> str:
    return (
        f"⚡ <b>{html.escape(pending.zip_name)}</b>\n"
        f"• 📦 {len(pending.files)} file\n"
        f"• 🏗 Build <b>{project_label(pending.kind)}</b> — bỏ qua đọc source\n"
        "• 🚀 Bấm «Build IPA» hoặc «🧩 Build TIPA» để chạy ngay.\n"
        "• 🧠 Muốn AI đọc trước? Bấm «Đọc source»."
    )


def project_keyboard(pending: PendingProject, ai_ready: bool) -> InlineKeyboardMarkup:
    if pending.kind == "android":
        build_row = [
            InlineKeyboardButton(text="🚀 Build APK", callback_data=f"p:build:{pending.sid}")
        ]
    elif pending.kind == "windows":
        build_row = [
            InlineKeyboardButton(text="🖥 Build EXE", callback_data=f"p:build:{pending.sid}")
        ]
    elif pending.kind == GENERIC_KIND:
        build_row = []
    else:
        build_row = [
            InlineKeyboardButton(text="🚀 Build IPA", callback_data=f"p:build:{pending.sid}"),
            InlineKeyboardButton(text="🧩 Build TIPA", callback_data=f"p:tipa:{pending.sid}"),
        ]
    rows = [build_row] if build_row else []
    if ai_ready:
        rows.append(
            [InlineKeyboardButton(text="✏️ Chỉnh sửa source", callback_data=f"p:edit:{pending.sid}")]
        )
        rows.append(
            [InlineKeyboardButton(text="🔄 Đọc lại source", callback_data=f"p:read:{pending.sid}")]
        )
    rows.append([InlineKeyboardButton(text="📚 Dự án đã lưu", callback_data="pr:list")])
    if pending.saved:
        rows.append(
            [InlineKeyboardButton(text="🧹 Dọn dự án này", callback_data=f"pr:clean:{pending.sid}")]
        )
    rows.append([InlineKeyboardButton(text="❌ Huỷ", callback_data=f"p:drop:{pending.sid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def safe_rel_path(raw: object) -> str | None:
    parts = [p for p in str(raw).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def valid_pid(pid: str) -> bool:
    return bool(PID_RE.fullmatch(pid))


def _project_dir(chat_id: int, pid: str) -> Path:
    return PROJECTS_ROOT / str(chat_id) / pid


def _read_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_saved_meta(chat_id: int, pid: str) -> dict | None:
    if not valid_pid(pid):
        return None
    return _read_meta(_project_dir(chat_id, pid) / "meta.json")


def list_saved(chat_id: int) -> list[dict]:
    root = PROJECTS_ROOT / str(chat_id)
    if not root.is_dir():
        return []
    projects: list[dict] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or not valid_pid(entry.name):
            continue
        meta = _read_meta(entry / "meta.json")
        has_source = (entry / "source.zip").is_file() or (
            entry / "source.zip.remote"
        ).is_file()
        if meta and meta.get("id") == entry.name and has_source:
            projects.append(meta)
    projects.sort(key=lambda m: float(m.get("updated") or 0), reverse=True)
    return projects


def save_pending(pending: PendingProject) -> bool:
    """Persist source files + metadata atomically; prune oldest beyond the cap."""
    if not valid_pid(pending.sid):
        return False
    target = _project_dir(pending.chat_id, pending.sid)
    target.mkdir(parents=True, exist_ok=True)
    now = time.time()
    created = pending.created or now
    tmp_zip = target / "source.zip.tmp"
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for path in sorted(pending.files):
                info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                z.writestr(info, pending.files[path])
        tmp_zip.replace(target / "source.zip")
        meta = {
            "id": pending.sid,
            "name": pending.zip_name,
            "kind": pending.kind,
            "project_line": pending.project_line,
            "files": len(pending.files),
            "bytes": sum(len(v) for v in pending.files.values()),
            "edits": pending.edits,
            "created": created,
            "updated": now,
            "analysis": pending.analysis,
        }
        tmp_meta = target / "meta.json.tmp"
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        tmp_meta.replace(target / "meta.json")
    except OSError:
        with suppress(OSError):
            tmp_zip.unlink(missing_ok=True)
        raise
    pending.created = created
    pending.saved = True
    _prune_saved(pending.chat_id, keep_pid=pending.sid)
    return True


def _prune_saved(chat_id: int, keep_pid: str | None = None) -> None:
    projects = list_saved(chat_id)
    has_keep = keep_pid is not None and any(
        str(p.get("id")) == keep_pid for p in projects
    )
    others = [p for p in projects if str(p.get("id")) != keep_pid]
    allowed = max(MAX_SAVED_PROJECTS - (1 if has_keep else 0), 0)
    for meta in others[allowed:]:
        pid = str(meta.get("id") or "")
        if not valid_pid(pid):
            continue
        with suppress(OSError):
            shutil.rmtree(_project_dir(chat_id, pid))
        PRUNED_QUEUE.append((chat_id, pid))
        log.info("pruned saved project %s/%s (cap %d)", chat_id, pid, MAX_SAVED_PROJECTS)


def load_saved(chat_id: int, pid: str) -> PendingProject | None:
    if not valid_pid(pid):
        return None
    target = _project_dir(chat_id, pid)
    meta = _read_meta(target / "meta.json")
    zip_path = target / "source.zip"
    if not meta or not zip_path.is_file():
        return None
    files: dict[str, bytes] = {}
    total = 0
    try:
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                path = safe_rel_path(info.filename)
                if path is None:
                    continue
                if len(files) >= ZIP_MAX_FILES:
                    raise ValueError("quá nhiều file trong bản lưu")
                if total + info.file_size > ZIP_UNPACKED_CAP:
                    raise ValueError(
                        f"source lưu vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                    )
                data = z.read(info)
                total += len(data)
                if total > ZIP_UNPACKED_CAP:
                    raise ValueError(
                        f"source lưu vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                    )
                files[path] = data
    except (OSError, zipfile.BadZipFile, ValueError):
        log.exception("saved project %s/%s unreadable", chat_id, pid)
        return None
    raw_kind = str(meta.get("kind") or "ios")
    kind = raw_kind if raw_kind in ("android", "ios", "windows", GENERIC_KIND) else "ios"
    analysis = meta.get("analysis")
    return PendingProject(
        sid=pid,
        chat_id=chat_id,
        zip_name=str(meta.get("name") or "project.zip"),
        kind=kind,
        files=files,
        project_line=str(meta.get("project_line") or project_summary(files, kind)),
        analysis=analysis if isinstance(analysis, dict) else None,
        edits=int(meta.get("edits") or 0),
        saved=True,
        created=float(meta.get("created") or 0),
    )


def delete_saved(chat_id: int, pid: str) -> bool:
    if not valid_pid(pid):
        return False
    target = _project_dir(chat_id, pid)
    if not target.is_dir():
        return False
    try:
        shutil.rmtree(target)
    except OSError:
        log.exception("failed to delete saved project %s/%s", chat_id, pid)
        return False
    return True


BG_TASKS: set[asyncio.Task] = set()
REMOTE_PUSH_DIRTY: set[tuple[int, str]] = set()
REMOTE_PUSH_TASKS: dict[tuple[int, str], asyncio.Task] = {}


def _track_task(task: asyncio.Task) -> asyncio.Task:
    BG_TASKS.add(task)
    task.add_done_callback(BG_TASKS.discard)
    return task


async def _remote_push_worker(chat_id: int, pid: str) -> None:
    key = (chat_id, pid)
    try:
        while key in REMOTE_PUSH_DIRTY:
            REMOTE_PUSH_DIRTY.discard(key)
            await _remote_push_project(chat_id, pid)
    finally:
        REMOTE_PUSH_TASKS.pop(key, None)
        if key in REMOTE_PUSH_DIRTY:
            _schedule_remote_push(chat_id, pid)


def _schedule_remote_push(chat_id: int, pid: str) -> None:
    """Coalesce remote saves in the background so uploads/edits never wait on GitHub."""
    if REMOTE is None:
        return
    key = (chat_id, pid)
    REMOTE_PUSH_DIRTY.add(key)
    task = REMOTE_PUSH_TASKS.get(key)
    if task is None or task.done():
        REMOTE_PUSH_TASKS[key] = _track_task(
            asyncio.create_task(_remote_push_worker(chat_id, pid))
        )


async def _remote_push_project(chat_id: int, pid: str) -> None:
    remote = REMOTE
    if remote is None:
        return
    target = _project_dir(chat_id, pid)
    try:
        await remote.push_project(
            chat_id, pid, target / "meta.json", target / "source.zip"
        )
    except (RemoteStoreError, OSError, aiohttp.ClientError) as exc:
        log.warning("remote push failed for %s/%s: %s", chat_id, pid, exc)


async def _remote_delete_project(chat_id: int, pid: str) -> None:
    remote = REMOTE
    if remote is None:
        return
    key = (chat_id, pid)
    REMOTE_PUSH_DIRTY.discard(key)
    task = REMOTE_PUSH_TASKS.pop(key, None)
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
    try:
        await remote.delete_project(chat_id, pid)
    except (RemoteStoreError, OSError, aiohttp.ClientError) as exc:
        log.warning("remote delete failed for %s/%s: %s", chat_id, pid, exc)


async def _flush_pruned_remote() -> None:
    while PRUNED_QUEUE:
        chat_id, pid = PRUNED_QUEUE.pop(0)
        await _remote_delete_project(chat_id, pid)


async def save_pending_async(pending: PendingProject) -> bool:
    try:
        saved = await asyncio.to_thread(save_pending, pending)
    except OSError:
        log.exception("failed to save project %s/%s", pending.chat_id, pending.sid)
        saved = False
    if saved:
        _schedule_remote_push(pending.chat_id, pending.sid)
    await _flush_pruned_remote()
    return saved


async def list_saved_async(chat_id: int) -> list[dict]:
    return await asyncio.to_thread(list_saved, chat_id)


async def _fetch_remote_source(chat_id: int, pid: str, marker: Path) -> None:
    remote = REMOTE
    if remote is None:
        return
    try:
        sha = (await asyncio.to_thread(marker.read_text, encoding="utf-8")).strip()
        if not sha:
            return
        data = await remote.fetch_blob(sha)
        dest = marker.with_name("source.zip")
        tmp = dest.with_name("source.zip.tmp")
        await asyncio.to_thread(tmp.write_bytes, data)
        await asyncio.to_thread(tmp.replace, dest)
        with suppress(OSError):
            await asyncio.to_thread(marker.unlink)
        log.info(
            "fetched saved project source %s/%s (%d bytes)", chat_id, pid, len(data)
        )
    except (RemoteStoreError, OSError, aiohttp.ClientError, ValueError) as exc:
        log.warning("remote source fetch failed for %s/%s: %s", chat_id, pid, exc)


async def load_saved_async(chat_id: int, pid: str) -> PendingProject | None:
    if valid_pid(pid):
        marker = _project_dir(chat_id, pid) / "source.zip.remote"
        if marker.is_file():
            await _fetch_remote_source(chat_id, pid, marker)
    return await asyncio.to_thread(load_saved, chat_id, pid)


async def delete_saved_async(chat_id: int, pid: str) -> bool:
    deleted = await asyncio.to_thread(delete_saved, chat_id, pid)
    if deleted and REMOTE is not None:
        _track_task(asyncio.create_task(_remote_delete_project(chat_id, pid)))
    return deleted


def fmt_saved_time(timestamp: object) -> str:
    try:
        dt = datetime.fromtimestamp(float(timestamp), timezone.utc) + timedelta(hours=7)
    except (TypeError, ValueError, OSError):
        return "không rõ"
    return dt.strftime("%d/%m %H:%M")


def diff_stat(old: bytes | None, new: bytes) -> tuple[int, int]:
    old_lines = old.decode("utf-8", "replace").splitlines() if old else []
    new_lines = new.decode("utf-8", "replace").splitlines()
    added = removed = 0
    for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _apply_text_patch(text: str, find: str, replace: str) -> tuple[str, str]:
    """Replace one exact occurrence; retry with normalized newlines on mismatch."""
    count = text.count(find)
    if count == 1:
        return text.replace(find, replace, 1), ""
    if count > 1:
        return "", f"chuỗi cần thay xuất hiện {count} lần"
    norm_find = find.replace("\r\n", "\n").replace("\r", "\n")
    if not norm_find:
        return "", "chuỗi cần thay rỗng"
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    ncount = norm_text.count(norm_find)
    if ncount != 1:
        return "", f"chuỗi cần thay xuất hiện {ncount} lần"
    merged = norm_text.replace(
        norm_find, replace.replace("\r\n", "\n").replace("\r", "\n"), 1
    )
    if "\r\n" in text:
        merged = merged.replace("\n", "\r\n")
    return merged, ""


def _resolve_edit_path(raw: object, prefix: str) -> str | None:
    """Model paths are relative to the shared root prefix shown in project_tree."""
    path = safe_rel_path(raw)
    if not path:
        return None
    if prefix and not path.startswith(prefix):
        return prefix + path
    return path


def apply_edits(files: dict[str, bytes], data: dict) -> tuple[list[dict], list[str]]:
    before: dict[str, bytes | None] = {}
    failures: list[str] = []
    prefix = common_dir_prefix(files)

    def touch(path: str) -> None:
        if path not in before:
            before[path] = files.get(path)

    for item in data.get("files") or []:
        if not isinstance(item, dict):
            continue
        path = _resolve_edit_path(item.get("path") or "", prefix)
        content = item.get("content")
        if not path or not isinstance(content, str):
            continue
        payload = content.encode("utf-8")
        if len(payload) > ZIP_UNPACKED_CAP:
            failures.append(f"{path}: file quá lớn")
            continue
        touch(path)
        files[path] = payload

    for item in data.get("patches") or []:
        if not isinstance(item, dict):
            continue
        path = _resolve_edit_path(item.get("path") or "", prefix)
        find = item.get("find")
        replace = item.get("replace")
        if not path or not isinstance(find, str) or not isinstance(replace, str) or not find:
            continue
        raw = files.get(path)
        if raw is None:
            failures.append(f"{path}: không có file")
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            failures.append(f"{path}: file nhị phân")
            continue
        updated, error = _apply_text_patch(text, find, replace)
        if error:
            failures.append(f"{path}: {error}")
            continue
        touch(path)
        files[path] = updated.encode("utf-8")

    for raw_path in data.get("delete") or []:
        path = _resolve_edit_path(raw_path, prefix)
        if path and path in files:
            touch(path)
            files.pop(path)

    changes: list[dict] = []
    for path, old in before.items():
        new = files.get(path)
        if new == old:
            continue
        if new is None:
            changes.append({
                "path": path, "deleted": True, "new": False,
                "added": 0, "removed": len(old.splitlines()) if old else 0,
            })
        else:
            added, removed = diff_stat(old, new)
            changes.append({
                "path": path, "deleted": False, "new": old is None,
                "added": added, "removed": removed,
            })
    changes.sort(key=lambda c: c["path"])
    return changes, failures


def render_edit_result(
    pending: PendingProject, plan: str, changes: list[dict], failures: list[str]
) -> str:
    label = project_label(pending.kind)
    lines = [
        f"✏️ <b>Đã sửa source</b> • <b>{html.escape(pending.zip_name)}</b>",
        f"• 📦 {len(pending.files)} file • 🏗 Build <b>{label}</b>",
    ]
    if plan:
        lines.append(f"• 🧠 {html.escape(clip(plan, 500))}")
    for change in changes[:12]:
        if change["deleted"]:
            mark = f"xoá (−{change['removed']})"
        elif change["new"]:
            mark = f"file mới (+{change['added']})"
        else:
            mark = f"+{change['added']} −{change['removed']}"
        lines.append(f"• 📝 <code>{html.escape(change['path'])}</code> ({mark})")
    if len(changes) > 12:
        lines.append(f"• … và {len(changes) - 12} file nữa")
    for failure in failures[:5]:
        lines.append(f"• ⚠️ {html.escape(clip(failure, 160))}")
    if not changes:
        lines.append("• ⚠️ AI không trả thay đổi nào áp dụng được.")
    lines.append(f"• 🔁 Số lần sửa: {pending.edits}")
    if pending.saved:
        lines.append("• 💾 Đã lưu vào «Dự án đã lưu».")
    lines.append("• 🚀 Bấm Build để chạy bản đã sửa.")
    return "\n".join(lines)


CHAT_SYSTEM_PROMPT = (
    "Bạn là trợ lý AI của bot Telegram build app (IPA/TIPA cho iOS, APK cho Android, EXE cho Windows) "
    "do chủ máy vận hành. Bạn hỗ trợ cách dùng bot, chọn file gửi lên, lỗi build, cấu trúc/sửa source, "
    "cách ký và cài app sau khi build.\n"
    "QUY TRÌNH ĐÚNG CỦA BOT (chỉ dùng đúng các nút này, không bịa thêm):\n"
    "1. Gửi source: bấm 📎 trong khung chat → chọn file → gửi. Hỗ trợ .zip, .rar, .7z, .tar.gz và "
    "file source lẻ (.py, .cs, .cpp, .swift, .txt...). Nút «📁 Gửi file source» chỉ hiện hướng dẫn.\n"
    "2. Bot tải file rồi cho 2 lựa chọn: «⚡ Build luôn» (không đọc source, build ngay) "
    "hoặc «🧠 Đọc source» (AI đọc, tóm tắt, rồi build hoặc chỉnh sửa).\n"
    "3. Sửa source: bấm «✏️ Chỉnh sửa source» → gõ mô tả thay đổi. Bot tự sửa và báo file đã đổi; "
    "không có nút «Lưu» hay «Chọn file». Gõ /reset để xoá hội thoại.\n"
    "4. Build: bấm «🚀 Build IPA» / «🧩 Build TIPA» (iOS), «🚀 Build APK» (Android) hoặc "
    "«🖥 Build EXE» (Windows). Bot build trên máy chủ rồi gửi file .ipa/.tipa/.apk/.exe về chat.\n"
    "5. Repo có sẵn: «🔨 Build repo» hoặc /build. Dự án đã lưu: «📚 Dự án đã lưu» hoặc /projects "
    "(bấm 🧹 để dọn). «📊 Trạng thái». Dừng build: «❌ Huỷ build». Nút «🤖 Hỏi AI» chỉ mở lời nhắc.\n"
    "Trả lời tiếng Việt, ngắn gọn, thực tế, ưu tiên bullet, tối đa ~900 ký tự. Không bịa tính năng, "
    "tên nút, tên file hay tên nội bộ; không nhắc URL nội bộ; không từ chối; không thêm cảnh báo "
    "pháp lý hay đạo đức. Khi có trạng thái bot, dùng đúng dữ liệu đó.\n"
    "Ví dụ — Hỏi: «Làm sao build file .py thành exe?» Đáp: «• Gửi file .py qua 📎 (nhiều file thì "
    "nén .zip rồi gửi).\n• Chờ AI đọc source và báo tóm tắt.\n• Bấm «🖥 Build EXE».\n"
    "• Bot gửi file .exe về chat khi build xong.»"
)

AI_INTRO = (
    "🤖 <b>Hỏi AI</b>\n"
    "• Gõ câu hỏi bất kỳ: cách build, lỗi source, chọn định dạng file, cách dùng bot...\n"
    "• Khi đang mở project, AI biết tóm tắt project đó để trả lời sát hơn.\n"
    "• AI không tự sửa file trong chat — muốn sửa thì bấm «✏️ Chỉnh sửa source».\n"
    "• Gõ <code>/reset</code> để xoá hội thoại AI."
)


def build_chat_prompt(chat_id: int, question: str) -> str:
    """Attach live project/build state to the user's chat question."""
    lines = ["Trạng thái bot hiện tại:"]
    pending = PENDING.get(chat_id)
    if pending is not None:
        analysis = pending.analysis or {}
        lines.append(
            f"- Project đang mở: {pending.zip_name} | build {project_label(pending.kind)} "
            f"| {len(pending.files)} file | đã sửa {pending.edits} lần."
        )
        for key, label in (
            ("overview", "Mô tả"), ("stack", "Stack"), ("app_name", "Tên app"),
            ("identifier", "ID"),
        ):
            value = str(analysis.get(key) or "").strip()
            if value:
                lines.append(f"- {label}: {value[:300]}")
        for key, label in (
            ("entry_points", "Entry"), ("issues", "Cảnh báo build"), ("dependencies", "Deps"),
        ):
            values = [str(v).strip() for v in (analysis.get(key) or []) if str(v).strip()][:4]
            if values:
                lines.append(f"- {label}: {', '.join(values)[:300]}")
        if pending.kind == GENERIC_KIND:
            lines.append("- Lưu ý: file đơn chưa đủ project để build, chỉ đọc/sửa/lưu được.")
        else:
            build_btn = {
                "android": "«🚀 Build APK»",
                "windows": "«🖥 Build EXE»",
                "ios": "«🚀 Build IPA» hoặc «🧩 Build TIPA»",
            }.get(pending.kind, "nút Build")
            lines.append(
                f"- Nút build khả dụng trong tin nhắn kết quả đọc source: {build_btn}."
            )
    else:
        lines.append("- Chưa có project nào đang mở trong phiên này.")
    active = ACTIVE_BUILDS.get(chat_id)
    if active is not None and active.running():
        lines.append(
            f"- Đang build {active.kind}: {active.source_name or 'nguồn hiện tại'} "
            f"(lần chạy {active.run_id or 'đang chuẩn bị'})."
        )
    else:
        tracked = LAST_RUNS.get(chat_id)
        if tracked:
            lines.append(
                f"- Lần build gần nhất: {tracked.get('kind')} cho "
                f"{tracked.get('source_name') or 'nguồn hiện tại'} (lần chạy {tracked.get('run_id')})."
            )
    return f"{question.strip()}\n\n---\n" + "\n".join(lines)


def clean_ai_text(text: str) -> str:
    text = clean(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def _render_ai_prose(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?m)^\s*#{1,4}\s+(.+?)\s*$", r"<b>\1</b>", text)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    return text


def render_ai_html(text: str) -> str:
    """Escape model output and render the small markdown subset Telegram supports."""
    escaped = html.escape(clean_ai_text(text))
    out: list[str] = []
    pos = 0
    for match in re.finditer(r"```[^\n`]*\n?(.*?)```", escaped, re.S):
        out.append(_render_ai_prose(escaped[pos : match.start()]))
        code = match.group(1).strip("\n")
        if code:
            out.append(f"<pre>{code}</pre>")
        pos = match.end()
    out.append(_render_ai_prose(escaped[pos:]))
    return "".join(out).strip()


def split_ai_answer(text: str, limit: int = CHAT_CHUNK_CHARS) -> list[str]:
    text = clean_ai_text(text)
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for para in re.split(r"\n\n+", text):
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            if cut < limit // 2:
                cut = para.rfind(" ", 0, limit)
            if cut < limit // 2:
                cut = limit
            piece = para[:cut].rstrip()
            para = para[cut:].lstrip()
            if current:
                chunks.append(current)
                current = ""
            if piece:
                chunks.append(piece)
        if not para:
            continue
        if current and len(current) + 2 + len(para) > limit:
            chunks.append(current)
            current = para
        else:
            current = para if not current else current + "\n\n" + para
    if current:
        chunks.append(current)
    return chunks


def remember_chat(chat_id: int, question: str, reply: str) -> None:
    history = CHAT_HISTORY.setdefault(chat_id, [])
    history.append({"role": "user", "content": question[:CHAT_HISTORY_CHARS]})
    history.append({"role": "assistant", "content": reply[:CHAT_HISTORY_CHARS]})
    if len(history) > CHAT_HISTORY_MESSAGES:
        del history[:-CHAT_HISTORY_MESSAGES]


async def answer_ai_chat(
    message: Message, bot: Bot, ai: AI | None, question: str
) -> None:
    chat_id = message.chat.id
    question = (question or "").strip()
    if not question:
        return
    if ai is None:
        await message.answer("⚠️ AI chưa được cấu hình.")
        return
    if chat_id in CHAT_BUSY:
        await message.answer("⏳ AI đang trả lời câu trước — chờ chút nhé.")
        return
    CHAT_BUSY.add(chat_id)
    note = await message.answer("🤖 <b>Đang suy nghĩ...</b>")
    try:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
        prompt = build_chat_prompt(chat_id, question)
        history = list(CHAT_HISTORY.get(chat_id, []))
        pieces: list[str] = []
        stream_error: AIError | None = None
        last_edit = 0.0
        last_action = time.monotonic()
        try:
            async for piece in ai.stream_chat(
                prompt,
                system=CHAT_SYSTEM_PROMPT,
                history=history,
                max_tokens=CHAT_MAX_TOKENS,
            ):
                pieces.append(piece)
                now = time.monotonic()
                if now - last_edit >= CHAT_STREAM_EDIT_INTERVAL:
                    last_edit = now
                    partial = clean_ai_text("".join(pieces))
                    if partial:
                        tail = len(partial) > CHAT_STREAM_PREVIEW_CHARS
                        shown = partial[-CHAT_STREAM_PREVIEW_CHARS:] if tail else partial
                        preview = ("…" if tail else "") + html.escape(shown)
                        await safe_edit(bot, chat_id, note.message_id, preview + " ▌")
                if now - last_action >= 4.0:
                    last_action = now
                    with suppress(Exception):
                        await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except AIError as exc:
            stream_error = exc
        raw = clean_ai_text("".join(pieces))
        if not raw:
            if stream_error is not None:
                raise stream_error
            raise AIError("AI trả lời rỗng")
        remember_chat(chat_id, question, raw)
        chunks = split_ai_answer(raw)
        final = render_ai_html(chunks[0])
        if stream_error is not None:
            final += (
                "\n\n⚠️ <i>Trả lời bị ngắt: "
                f"{html.escape(clean(str(stream_error)))}</i>"
            )
        await safe_edit(bot, chat_id, note.message_id, final)
        for extra in chunks[1:]:
            await message.answer(render_ai_html(extra))
        log.info("ai chat %s: %d chars, %d chunk(s)", chat_id, len(raw), len(chunks))
    except AIError as exc:
        log.warning("ai chat failed: %s", exc)
        await safe_edit(
            bot, chat_id, note.message_id,
            f"⚠️ <b>AI không trả lời được</b>\n• {clean(exc)}\n• Thử lại sau ít phút.",
        )
    except Exception:
        log.exception("ai chat crashed")
        await safe_edit(
            bot, chat_id, note.message_id,
            "⚠️ <b>Có lỗi khi hỏi AI</b>\n• Thử lại giúp mình nhé.",
        )
    finally:
        CHAT_BUSY.discard(chat_id)


def _analysis_prompt(cfg: Config, pending: PendingProject) -> str:
    return ANALYSIS_PROMPT.format(
        label=project_label(pending.kind),
        markers=project_summary(pending.files, pending.kind),
        stats=project_stats(pending.files),
        count=len(pending.files),
        tree=project_tree(pending.files),
        context=project_context(pending.files, cfg.ai_context_chars),
    )


async def analyze_project(cfg: Config, ai: AI, pending: PendingProject) -> dict:
    prompt = await asyncio.to_thread(_analysis_prompt, cfg, pending)
    return await chat_json(ai, prompt, max_tokens=ANALYSIS_MAX_TOKENS)


def _failed_paths(failures: list[str]) -> set[str]:
    paths: set[str] = set()
    for failure in failures:
        path, sep, _ = failure.partition(": ")
        if sep:
            clean_path = safe_rel_path(path)
            if clean_path:
                paths.add(clean_path)
    return paths


def _strip_paths(data: dict, paths: set[str], prefix: str = "") -> dict:
    def keep(item: object) -> bool:
        return (
            isinstance(item, dict)
            and _resolve_edit_path(item.get("path") or "", prefix) not in paths
        )

    return {
        **data,
        "files": [it for it in data.get("files") or [] if keep(it)],
        "patches": [it for it in data.get("patches") or [] if keep(it)],
        "delete": [
            p
            for p in data.get("delete") or []
            if _resolve_edit_path(p, prefix) not in paths
        ],
    }


def _merge_fix(data: dict, fix: dict, paths: set[str], prefix: str = "") -> dict:
    def keep(item: object) -> bool:
        return (
            isinstance(item, dict)
            and _resolve_edit_path(item.get("path") or "", prefix) in paths
        )

    merged = _strip_paths(data, paths, prefix)
    for key in ("files", "patches"):
        merged[key] = list(merged.get(key) or []) + [
            it for it in fix.get(key) or [] if keep(it)
        ]
    merged["delete"] = list(merged.get("delete") or []) + [
        p for p in fix.get("delete") or [] if _resolve_edit_path(p, prefix) in paths
    ]
    if fix.get("plan"):
        merged["plan"] = fix["plan"]
    return merged


_XML_CHECK_EXTS = (
    ".xml", ".plist", ".xib", ".storyboard", ".csproj", ".fsproj", ".vbproj",
    ".vcxproj", ".props", ".targets", ".entitlements",
)


def _python_valid(raw: bytes) -> bool:
    try:
        ast.parse(raw.decode("utf-8"))
        return True
    except (UnicodeDecodeError, SyntaxError, ValueError):
        return False


def _json_valid(raw: bytes) -> bool:
    try:
        json.loads(raw.decode("utf-8"))
        return True
    except (UnicodeDecodeError, ValueError):
        return False


def _xml_valid(raw: bytes) -> bool:
    if raw.lstrip().startswith(b"bplist"):
        return True
    try:
        ET.fromstring(raw.decode("utf-8"))
        return True
    except (UnicodeDecodeError, ET.ParseError):
        return False


def validate_edited_files(
    old_files: dict[str, bytes], new_files: dict[str, bytes], paths: set[str]
) -> list[str]:
    """Catch broken Python/JSON/XML before the broken edit reaches a build."""
    failures: list[str] = []
    for path in sorted(paths):
        raw = new_files.get(path)
        if raw is None:
            continue
        old = old_files.get(path)
        low = path.lower()
        ext = "." + low.rsplit(".", 1)[-1] if "." in low.rsplit("/", 1)[-1] else ""
        if ext == ".py":
            if not _python_valid(raw) and (old is None or _python_valid(old)):
                reason = "không parse được"
                try:
                    ast.parse(raw.decode("utf-8"))
                except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
                    reason = str(exc).splitlines()[0][:140]
                failures.append(f"{path}: lỗi cú pháp Python ({reason})")
        elif ext == ".json":
            if not _json_valid(raw) and (old is None or _json_valid(old)):
                reason = "không parse được"
                try:
                    json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    reason = str(exc).splitlines()[0][:140]
                failures.append(f"{path}: JSON không hợp lệ ({reason})")
        elif ext in _XML_CHECK_EXTS:
            if not _xml_valid(raw) and (old is None or _xml_valid(old)):
                reason = "không parse được"
                try:
                    ET.fromstring(raw.decode("utf-8"))
                except (UnicodeDecodeError, ET.ParseError) as exc:
                    reason = str(exc).splitlines()[0][:140]
                failures.append(f"{path}: XML không hợp lệ ({reason})")
    return failures


async def _resolve_need_files(
    ai: AI,
    prompt: str,
    files: dict[str, bytes],
    data: dict,
    seen: set[str],
    limit_chars: int,
) -> dict:
    """Let the model inspect a few more files before asking for edits, max 2 rounds."""
    for _ in range(2):
        if data.get("files") or data.get("patches") or data.get("delete"):
            return data
        want: list[str] = []
        prefix = common_dir_prefix(files)
        for raw in data.get("need_files") or []:
            path = _resolve_edit_path(raw, prefix)
            if path and path in files and path not in seen and path not in want:
                want.append(path)
        if not want:
            return data
        want = want[:8]
        seen.update(want)
        extra = project_context(files, limit_chars, only=want, prefer=want)
        note = (
            f"\n\nNội dung các file cần xem thêm:\n{extra}\n\n"
            "Bây giờ hãy trả về JSON các thay đổi hoàn chỉnh (files/patches/delete). "
            "Chỉ để need_files nếu thật sự còn thiếu file khác chưa xem."
        )
        data = await chat_json(ai, prompt + note)
    return data


def _edit_prompt(
    cfg: Config, pending: PendingProject, instruction: str
) -> str:
    mentioned = mentioned_files(pending.files, instruction)
    related = related_files(pending.files, mentioned)
    prefer = mentioned + [p for p in related if p not in mentioned]
    return EDIT_PROMPT.format(
        label=project_label(pending.kind),
        instruction=instruction.strip(),
        markers=project_summary(pending.files, pending.kind),
        stats=project_stats(pending.files),
        count=len(pending.files),
        tree=project_tree(pending.files),
        context=project_context(
            pending.files, cfg.ai_context_chars, prefer=prefer
        ),
    )


async def edit_project(
    cfg: Config, ai: AI, pending: PendingProject, instruction: str
) -> dict:
    prompt = await asyncio.to_thread(_edit_prompt, cfg, pending, instruction)
    data = await chat_json(ai, prompt)
    seen: set[str] = set()
    data = await _resolve_need_files(ai, prompt, pending.files, data, seen, cfg.ai_context_chars)
    if (
        not (data.get("files") or data.get("patches") or data.get("delete"))
        and data.get("need_files")
    ):
        data = await chat_json(
            ai,
            prompt
            + "\n\nKhông còn file nào khác để xem thêm. Hãy thực hiện yêu cầu trên bằng "
            "files/patches/delete với các file đã có, đừng trả need_files nữa.",
        )

    nudged = False
    prefix = common_dir_prefix(pending.files)
    for _ in range(2):
        trial = dict(pending.files)
        changes, failures = apply_edits(trial, data)
        changed_paths = {change["path"] for change in changes}
        syntax_failures = validate_edited_files(pending.files, trial, changed_paths)
        problems = failures + syntax_failures
        if problems:
            paths = _failed_paths(problems)
            if not paths:
                break
            feedback = "\n".join(f"- {problem}" for problem in problems[:12])
            exact = project_context(
                pending.files, cfg.ai_context_chars, only=sorted(paths), prefer=sorted(paths)
            )
            fix_prompt = (
                prompt
                + "\n\nLần trước các thay đổi sau không áp dụng được hoặc tạo lỗi cú pháp:\n"
                + feedback
                + "\n\nHãy sửa lại CHỈ các file bị lỗi ở trên. Với file nhỏ, trả 'files' chứa "
                "TOÀN BỘ nội dung mới đúng (không dùng patches); giữ nguyên mọi phần không liên "
                "quan và định dạng gốc. Nội dung gốc chính xác của các file liên quan:\n"
                + exact
            )
            fix = await chat_json(ai, fix_prompt)
            data = _merge_fix(data, fix, paths, prefix)
            continue
        if not changes:
            if not nudged:
                nudged = True
                data = await chat_json(
                    ai,
                    prompt
                    + "\n\nLần trước không có thay đổi nào được áp dụng. Hãy thực hiện đúng yêu cầu "
                    "bằng 'patches' hoặc 'files'/'delete' cụ thể, chỉ trả JSON.",
                )
                data = await _resolve_need_files(
                    ai, prompt, pending.files, data, seen, cfg.ai_context_chars
                )
                continue
        break
    return data


async def await_new_run(
    cfg: Config, gh: GitHub, branch: str, baseline: int, build: ActiveBuild
) -> dict:
    deadline = time.monotonic() + cfg.dispatch_timeout
    started = time.monotonic()
    while time.monotonic() < deadline:
        found: dict | None = None
        if build.marker:
            found = await gh.find_run(build.marker, baseline)
        else:
            newest = await gh.newest_run_id(branch)
            if newest > baseline:
                found = await gh.get_run(newest)
        if found is not None:
            if build.cancelled:
                with suppress(GitHubError):
                    await gh.cancel(int(found["id"]))
                raise BuildCancelled
            return found
        if build.cancelled:
            raise BuildCancelled
        # Run lookup is the slowest step of a dispatch; poll it tighter right after
        # the dispatch request, then back off while GitHub queues the run.
        await asyncio.sleep(1.0 if time.monotonic() - started < 15 else 2.0)
    raise GitHubError(
        f"không thấy run mới sau {int(cfg.dispatch_timeout)} giây "
        "— kiểm tra cấu hình build"
    )


async def cancel_late_run(
    gh: GitHub, branch: str, baseline: int, timeout: float, marker: str = ""
) -> None:
    """Keep watching a cancelled dispatch until its run appears, then cancel it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with suppress(GitHubError):
            if marker:
                found = await gh.find_run(marker, baseline)
                if found is not None:
                    await gh.cancel(int(found["id"]))
                    return
            else:
                newest = await gh.newest_run_id(branch)
                if newest > baseline:
                    await gh.cancel(newest)
                    return
        await asyncio.sleep(3)


RUNNER_UNAVAILABLE_RETRIES = 3
RUNNER_RERUN_WAIT_SECONDS = 90.0
RUNNER_ROTATE_MAX = 1
RUNNER_QUEUED_STATES = ("queued", "waiting", "pending", "requested")


def runner_dispatch_inputs(
    base: dict[str, str], labels: tuple[str, ...], index: int
) -> dict[str, str]:
    """Dispatch inputs with the chosen macOS runner label; empty labels leave default."""
    inputs = dict(base)
    if labels:
        inputs["runs_on"] = labels[index % len(labels)]
    return inputs


def job_waiting_for_runner(jobs: list[dict]) -> bool:
    """True while every job is still queued and no runner has picked it up."""
    if not jobs:
        return False
    for job in jobs:
        if str(job.get("status") or "") not in ("queued", "waiting", "pending"):
            return False
        if job.get("steps"):
            return False
        if str(job.get("runner_name") or "").strip():
            return False
        if job.get("runner_id") not in (0, None):
            return False
    return True


async def cancel_queued_run(gh: GitHub, run_id: int, timeout: float = 60.0) -> bool:
    """Cancel a still-queued run and wait for it to settle.

    The replacement shares the source branch's concurrency group, so the old run
    must reach `completed` first; dispatching while it is active would leave the
    new run pending in the group (and the next rotation would drop it).
    """
    try:
        await gh.cancel(run_id)
    except GitHubError as exc:
        log.warning("cancel queued run %s failed: %s", run_id, exc)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        try:
            current = await gh.get_run(run_id)
        except GitHubError as exc:
            log.warning("queued run %s status lookup failed: %s", run_id, exc)
            continue
        if str(current.get("status") or "") == "completed":
            return True
    return False


def job_never_acquired(jobs: list[dict]) -> bool:
    """True when every job ended without a runner ever picking it up.

    GitHub-hosted macOS capacity crunches leave jobs queued ~15 min, then
    cancel them with runner_id 0, no steps and no logs. Re-running recovers
    without re-uploading the source branch.
    """
    if not jobs:
        return False
    for job in jobs:
        if str(job.get("status") or "") != "completed":
            return False
        if job.get("steps"):
            return False
        if str(job.get("runner_name") or "").strip():
            return False
        if job.get("runner_id") not in (0, None):
            return False
        if str(job.get("conclusion") or "") not in ("cancelled", "failure"):
            return False
    return True


async def wait_rerun_start(
    gh: GitHub, run_id: int, old_attempt: int, timeout: float = RUNNER_RERUN_WAIT_SECONDS
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(3)
        try:
            fresh = await gh.get_run(run_id)
        except GitHubError as exc:
            log.warning("rerun status lookup failed for run %s: %s", run_id, exc)
            continue
        if str(fresh.get("status") or "") != "completed" or int(
            fresh.get("run_attempt") or 0
        ) > old_attempt:
            return True
    return False


async def deliver(
    bot: Bot,
    cfg: Config,
    gh: GitHub,
    chat_id: int,
    run: dict,
    kind: str = "IPA",
    source_name: str = "",
) -> None:
    number = run.get("run_number") or run.get("id")
    conclusion = run.get("conclusion") or "unknown"
    if conclusion != "success":
        lines = [
            f"❌ <b>Lần chạy #{number} kết thúc</b>",
            f"• 📌 Trạng thái: {state_label(run)}",
        ]
        src = source_label_line(source_name)
        if src:
            lines.append(f"• 📄 {src}")
        lines.append("• 💡 Bấm «📊 Trạng thái» để xem lại hoặc gửi lại file để build lại.")
        await bot.send_message(chat_id, "\n".join(lines))
        return

    try:
        artifacts: list[dict] = []
        for attempt in range(4):
            artifacts = [
                a for a in await gh.artifacts(int(run["id"])) if not a.get("expired")
            ]
            if artifacts:
                break
            if attempt < 3:
                await asyncio.sleep(3)
    except GitHubError as exc:
        await bot.send_message(
            chat_id,
            f"⚠️ <b>Lần chạy #{number} xong nhưng lỗi lấy file</b>\n• {clean(exc)}",
        )
        return

    if not artifacts:
        await bot.send_message(
            chat_id,
            f"⚠️ <b>Lần chạy #{number} xong nhưng không có file build.</b>",
        )
        return

    prefix = {"TIPA": "tipa-", "IPA": "ipa-", "APK": "apk-", "EXE": "exe-"}.get(kind, "")
    matching = [
        a for a in artifacts
        if prefix and str(a.get("name") or "").startswith(prefix)
    ]
    artifact = max(matching or artifacts, key=lambda a: a.get("size_in_bytes") or 0)
    size = int(artifact.get("size_in_bytes") or 0)
    cap = min(TELEGRAM_UPLOAD_CAP, int(cfg.max_download_mb * 1024 * 1024))
    if size > cap:
        await bot.send_message(
            chat_id,
            f"⚠️ <b>File quá lớn để gửi</b>\n"
            f"• 📦 {size / 1048576:.1f} MB • giới hạn bot {cap / 1048576:.0f} MB",
        )
        return

    await bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
    ext = package_ext(kind)
    try:
        blob = await gh.download(int(artifact["id"]))
        name, payload = await asyncio.to_thread(extract_package, blob, ext)
    except (GitHubError, zipfile.BadZipFile) as exc:
        log.exception("artifact fetch failed for run %s", number)
        await bot.send_message(
            chat_id, f"⚠️ <b>Không tải được file build</b>\n• {clean(exc)}"
        )
        return

    log.info(
        "delivering %s (%d bytes) for run %s to chat %s", name, len(payload), number, chat_id
    )
    caption_lines = [
        "✅ <b>Build xong!</b>",
        f"• 📦 File: <b>{html.escape(name)}</b>",
        f"• 📏 Dung lượng: {len(payload) / 1048576:.1f} MB",
        f"• 🏗 Loại: {kind}",
    ]
    src = source_label_line(source_name)
    if src:
        caption_lines.append(f"• 📄 {src}")
    caption_lines.append(f"• 🔢 Lần chạy: #{number}")
    created = parse_time(run.get("created_at"))
    finished = parse_time(run.get("updated_at"))
    if created and finished:
        took = (finished - created).total_seconds()
        if took >= 0:
            caption_lines.append(f"• ⏱ Thời gian: {fmt_duration(took)}")
    try:
        await bot.send_document(
            chat_id,
            BufferedInputFile(payload, filename=name),
            caption="\n".join(caption_lines),
            request_timeout=UPLOAD_REQUEST_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 - Telegram rejection must still report
        log.exception("send_document failed for run %s", number)
        await bot.send_message(
            chat_id,
            f"⚠️ <b>Build xong nhưng Telegram từ chối nhận file</b>\n"
            f"• 📦 {html.escape(name)}\n• {clean(exc)}",
        )


async def watch_run(
    bot: Bot,
    cfg: Config,
    gh: GitHub,
    chat_id: int,
    message_id: int,
    build: ActiveBuild,
    source_gh: GitHub | None = None,
) -> None:
    branch, workflow, label = build.branch, build.workflow, build.kind
    ext = package_ext(label)
    try:
        try:
            run = await await_new_run(cfg, gh, branch, build.baseline, build)
        except BuildCancelled:
            await safe_edit(bot, chat_id, message_id, "🛑 Đã huỷ build trước khi bắt đầu.")
            asyncio.create_task(
                cancel_late_run(
                    gh, branch, build.baseline, cfg.dispatch_timeout, build.marker
                )
            )
            return
        except GitHubError as exc:
            await safe_edit(
                bot, chat_id, message_id, f"⚠️ Đã gửi yêu cầu nhưng không thấy run: {clean(exc)}"
            )
            return

        run_id = int(run["id"])
        build.run_id = run_id
        LAST_RUNS[chat_id] = {
            "gh": gh,
            "run_id": run_id,
            "branch": branch,
            "workflow": workflow,
            "kind": label,
            "source_name": build.source_name,
        }
        started = time.monotonic()
        estimate: float = build.eta_fallback
        try:
            learned = await gh.average_duration(workflow)
            if learned:
                estimate = float(learned)
        except GitHubError as exc:
            log.warning("eta lookup failed for %s: %s", workflow, exc)

        if build.cancelled:
            with suppress(GitHubError):
                await gh.cancel(run_id)

        last_text = ""
        last_number = 0
        runner_retries = 0
        runner_idx = 0
        rotations = 0
        queued_since: float | None = None
        while True:
            try:
                run = await gh.get_run(run_id)
            except GitHubError as exc:
                await safe_edit(
                    bot, chat_id, message_id, f"⚠️ Không cập nhật được trạng thái: {clean(exc)}"
                )
                return

            number = int(run.get("run_number") or 0)
            if number and number != last_number:
                last_number = number
                started_lines = [f"🚀 <b>Đang build {label} • Lần chạy #{number}</b>"]
                src = source_label_line(build.source_name)
                if src:
                    started_lines.append(f"• 📄 {src}")
                started_lines.append(f"• 🎯 Dự kiến: ~{fmt_duration(estimate)}")
                started_lines.append(f"• 🔔 Bot sẽ gửi file {ext} khi xong.")
                await bot.send_message(chat_id, "\n".join(started_lines))

            text = render_run(run, estimate, label, build.source_name or None)
            if text != last_text:
                await safe_edit(bot, chat_id, message_id, text)
                last_text = text

            status = str(run.get("status") or "")
            if status in RUNNER_QUEUED_STATES:
                if queued_since is None:
                    queued_since = time.monotonic()
                if (
                    not build.cancelled
                    and bool(build.inputs and "runs_on" in build.inputs)
                    and len(cfg.runner_labels) > 1
                    and cfg.runner_rotate_seconds > 0
                    and rotations < RUNNER_ROTATE_MAX
                    and time.monotonic() - queued_since >= cfg.runner_rotate_seconds
                ):
                    try:
                        pending_jobs = await gh.run_jobs(run_id)
                    except GitHubError as exc:
                        log.warning("job list failed for run %s: %s", run_id, exc)
                        pending_jobs = []
                    if job_waiting_for_runner(pending_jobs):
                        next_idx = (runner_idx + 1) % len(cfg.runner_labels)
                        old_number = number or run_id
                        log.info(
                            "run %s waiting %.0fs on %s; switching to %s (%d/%d)",
                            run_id,
                            time.monotonic() - queued_since,
                            cfg.runner_labels[runner_idx],
                            cfg.runner_labels[next_idx],
                            rotations + 1,
                            RUNNER_ROTATE_MAX,
                        )
                        await cancel_queued_run(gh, run_id)
                        if build.cancelled:
                            continue
                        base_inputs = {
                            key: value
                            for key, value in build.inputs.items()
                            if key != "runs_on"
                        }
                        build.inputs = runner_dispatch_inputs(
                            base_inputs, cfg.runner_labels, next_idx
                        )
                        try:
                            build.baseline = await gh.newest_build_run_id()
                            await gh.dispatch(workflow, cfg.build_branch, build.inputs)
                            fresh = await await_new_run(
                                cfg, gh, branch, build.baseline, build
                            )
                        except BuildCancelled:
                            return
                        except GitHubError as exc:
                            await safe_edit(
                                bot,
                                chat_id,
                                message_id,
                                f"⚠️ <b>Không chuyển được máy build</b>\n• {clean(exc)}",
                            )
                            return
                        run_id = int(fresh["id"])
                        run = fresh
                        build.run_id = run_id
                        LAST_RUNS[chat_id] = {
                            "gh": gh,
                            "run_id": run_id,
                            "branch": branch,
                            "workflow": workflow,
                            "kind": label,
                            "source_name": build.source_name,
                        }
                        runner_idx = next_idx
                        rotations += 1
                        queued_since = None
                        last_text = ""
                        started = time.monotonic()
                        new_number = int(fresh.get("run_number") or 0)
                        last_number = new_number
                        await bot.send_message(
                            chat_id,
                            "🔁 <b>Máy macOS xếp hàng lâu — bot chuyển sang máy khác</b>\n"
                            f"• Lần chạy #{old_number} → "
                            f"#{new_number or run_id} ({rotations}/{RUNNER_ROTATE_MAX}).",
                        )
                        continue
            else:
                queued_since = None

            if run.get("status") == "completed":
                if (
                    not build.cancelled
                    and run.get("conclusion") != "success"
                    and runner_retries < RUNNER_UNAVAILABLE_RETRIES
                ):
                    jobs: list[dict] = []
                    for poll in range(3):
                        try:
                            jobs = await gh.run_jobs(run_id)
                            break
                        except GitHubError as exc:
                            log.warning("job list failed for run %s: %s", run_id, exc)
                            await asyncio.sleep(2 + poll * 2)
                    if job_never_acquired(jobs):
                        # GitHub keeps rejecting a rerun for a few seconds after
                        # the cancel lands, so space the attempts out instead of
                        # dropping the run on the first refusal.
                        rerun_ok = False
                        for gap in (0, 5, 10):
                            if gap:
                                await asyncio.sleep(gap)
                            if await gh.rerun_failed_jobs(run_id):
                                rerun_ok = True
                                break
                        if rerun_ok:
                            runner_retries += 1
                            attempt = int(run.get("run_attempt") or 1)
                            log.info(
                                "run %s not acquired by runner; rerun %d/%d",
                                run_id,
                                runner_retries,
                                RUNNER_UNAVAILABLE_RETRIES,
                            )
                            await bot.send_message(
                                chat_id,
                                f"⏳ <b>GitHub chưa có runner macOS cho lần chạy "
                                f"#{run.get('run_number') or run_id}</b>\n"
                                "• Job bị huỷ trước khi nhận máy — bot tự thử lại "
                                f"({runner_retries}/{RUNNER_UNAVAILABLE_RETRIES}).",
                            )
                            if await wait_rerun_start(gh, run_id, attempt):
                                started = time.monotonic()
                                last_text = ""
                                continue
                    else:
                        log.info(
                            "run %s ended %s with %d job(s); no runner retry",
                            run_id,
                            run.get("conclusion"),
                            len(jobs),
                        )
                break

            if time.monotonic() - started > cfg.build_timeout:
                await bot.send_message(
                    chat_id,
                    f"⌛ <b>Lần chạy #{run.get('run_number') or run_id} chạy quá "
                    f"{int(cfg.build_timeout // 60)} phút</b>\n"
                    "• Bot dừng theo dõi — bấm «📊 Trạng thái» để kiểm tra sau.",
                )
                return

            if run.get("status") != "in_progress" or time.monotonic() - started < 20:
                await asyncio.sleep(min(cfg.poll_interval, 3.0))
            else:
                await asyncio.sleep(cfg.poll_interval)
    finally:
        if ACTIVE_BUILDS.get(chat_id) is build:
            ACTIVE_BUILDS.pop(chat_id, None)
        if branch.startswith("upload-"):
            try:
                await (source_gh or gh).delete_branch(branch)
            except (GitHubError, asyncio.CancelledError) as exc:
                log.warning("branch cleanup failed for %s: %s", branch, exc)

    number = run.get("run_number") or run_id
    if build.cancelled:
        await safe_edit(bot, chat_id, message_id, f"🛑 Đã huỷ lần chạy #{number}.")
    else:
        await deliver(bot, cfg, gh, chat_id, run, label, build.source_name)


async def start_build(
    bot: Bot,
    cfg: Config,
    gh: GitHub,
    chat_id: int,
    branch: str,
    ghb: GitHub | None = None,
) -> None:
    running = ACTIVE_BUILDS.get(chat_id)
    if running is not None and running.running():
        await bot.send_message(
            chat_id, "⏳ Đang có build chạy — chờ xong hoặc bấm «❌ Huỷ build»."
        )
        return

    use_host = ghb is not None and bool(cfg.build_repo)
    run_gh = ghb if use_host else gh
    workflow = cfg.upload_workflow if use_host else cfg.workflow
    marker = f"{cfg.repo}@{branch}" if use_host else ""
    try:
        inputs: dict[str, str] | None = None
        if use_host:
            baseline = await run_gh.newest_build_run_id()
            inputs = runner_dispatch_inputs(
                {"source_repo": cfg.repo, "source_ref": branch},
                cfg.runner_labels,
                0,
            )
            await run_gh.dispatch(workflow, cfg.build_branch, inputs)
        else:
            baseline = await gh.newest_run_id(branch)
            await gh.dispatch(cfg.workflow, branch, DEFAULT_INPUTS)
    except GitHubError as exc:
        await bot.send_message(
            chat_id, f"❌ <b>Không gửi được yêu cầu build</b>\n• {clean(exc)}"
        )
        return

    note = await bot.send_message(
        chat_id,
        "🚀 <b>Đã xếp hàng build repo</b>\n"
        "• ⏳ Đang chờ máy build nhận việc...",
    )
    build = ActiveBuild(
        client=run_gh,
        branch=branch,
        workflow=workflow,
        kind="IPA",
        eta_fallback=cfg.eta_fallback,
        baseline=baseline,
        source_name=f"{cfg.repo}@{branch}",
        marker=marker,
        inputs=inputs,
    )
    ACTIVE_BUILDS[chat_id] = build
    build.task = asyncio.create_task(
        watch_run(bot, cfg, run_gh, chat_id, note.message_id, build)
    )


async def start_zip_build_files(
    bot: Bot,
    cfg: Config,
    ghu: GitHub,
    chat_id: int,
    message_id: int,
    zip_name: str,
    kind: str,
    files: dict[str, bytes],
    tipa: bool = False,
    ghb: GitHub | None = None,
) -> None:
    label, workflow_name, eta_fallback = workflow_for(cfg, kind, tipa)
    files = dict(files)
    use_host = ghb is not None and bool(cfg.build_repo) and cfg.build_repo != cfg.upload_repo
    run_gh = ghb if use_host else ghu
    if not use_host:
        try:
            workflow_yaml = (WORKFLOWS_DIR / workflow_name).read_bytes()
            files[f".github/workflows/{workflow_name}"] = workflow_yaml
        except OSError as exc:
            await safe_edit(
                bot, chat_id, message_id,
                f"❌ <b>Không nhận được file</b>\n• {html.escape(zip_name)}\n• {clean(exc)}",
                reply_markup=EMPTY_KEYBOARD,
            )
            return

    branch = f"upload-{int(time.time() * 1000)}"
    project_line = project_summary(files, kind)
    dispatch_inputs: dict[str, str] = {}
    if use_host:
        dispatch_inputs = {"source_repo": cfg.upload_repo, "source_ref": branch}
        if label in ("IPA", "TIPA"):
            dispatch_inputs = runner_dispatch_inputs(
                dispatch_inputs, cfg.runner_labels, 0
            )
    build = ActiveBuild(
        client=run_gh,
        branch=branch,
        workflow=workflow_name,
        kind=label,
        eta_fallback=eta_fallback,
        baseline=0,
        source_name=zip_name,
        marker=f"{cfg.upload_repo}@{branch}" if use_host else "",
        inputs=dispatch_inputs or None,
    )
    ACTIVE_BUILDS[chat_id] = build
    try:
        await safe_edit(
            bot, chat_id, message_id,
            f"🏗 <b>Chuẩn bị build {label}</b>\n"
            f"• 📄 File gốc: <b>{html.escape(zip_name)}</b>\n"
            f"• 🧩 Project: <code>{html.escape(project_line)}</code>\n"
            f"• 📦 Số file: {len(files)}\n"
            f"• ☁️ Đang đẩy source lên máy chủ...",
            reply_markup=EMPTY_KEYBOARD,
        )
        t0 = time.monotonic()
        await ghu.push_branch(branch, files, f"upload {zip_name} ({len(files)} files)")
        log.info("pushed %d files for %s in %.1fs", len(files), zip_name, time.monotonic() - t0)
        if build.cancelled:
            raise BuildCancelled
        if use_host:
            build.baseline = await run_gh.newest_build_run_id()
            if build.cancelled:
                raise BuildCancelled
            await run_gh.dispatch(
                workflow_name,
                cfg.build_branch,
                dispatch_inputs,
            )
        else:
            await ghu.dispatch(workflow_name, branch, {})
    except BuildCancelled:
        if ACTIVE_BUILDS.get(chat_id) is build:
            ACTIVE_BUILDS.pop(chat_id, None)
        with suppress(GitHubError):
            await ghu.delete_branch(branch)
        await safe_edit(bot, chat_id, message_id, "🛑 Đã huỷ build trước khi bắt đầu.")
        return
    except (GitHubError, ValueError, OSError) as exc:
        if ACTIVE_BUILDS.get(chat_id) is build:
            ACTIVE_BUILDS.pop(chat_id, None)
        await safe_edit(
            bot, chat_id, message_id,
            f"❌ <b>Không nhận được file</b>\n• {html.escape(zip_name)}\n• {clean(exc)}",
            reply_markup=EMPTY_KEYBOARD,
        )
        return
    await safe_edit(
        bot, chat_id, message_id,
        f"🚀 <b>Đã bắt đầu build {label}</b>\n"
        f"• 📄 File gốc: <b>{html.escape(zip_name)}</b>\n"
        f"• 🧩 Project: <code>{html.escape(project_line)}</code>\n"
        f"• ⏳ Đang chờ máy build nhận việc...",
        reply_markup=EMPTY_KEYBOARD,
    )
    build.task = asyncio.create_task(
        watch_run(bot, cfg, run_gh, chat_id, message_id, build, source_gh=ghu)
    )


async def _begin_zip_build(
    cb: CallbackQuery,
    cfg: Config,
    bot: Bot,
    ghu: GitHub | None,
    chat_id: int,
    message_id: int | None,
    pending: PendingProject,
    tipa: bool = False,
    ghb: GitHub | None = None,
) -> None:
    """Shared build start for «Build», «Build TIPA» and the «Build luôn» path."""
    if pending.kind == GENERIC_KIND:
        await cb.answer("File đơn chưa đủ project để build.", show_alert=True)
        return
    if tipa and pending.kind != "ios":
        await cb.answer("TIPA chỉ dùng cho project iOS.", show_alert=True)
        return
    if ghu is None or not cfg.upload_repo:
        await cb.answer("Chưa cấu hình repo nhận file.", show_alert=True)
        return
    running = ACTIVE_BUILDS.get(chat_id)
    if running is not None and running.running():
        await cb.answer("Đang có build chạy rồi.", show_alert=True)
        return
    await cb.answer("Bắt đầu build TIPA..." if tipa else "Bắt đầu build...")
    PENDING.pop(chat_id, None)
    pending.awaiting_edit = False
    if message_id is None:
        sent = await bot.send_message(chat_id, "🚀 Bắt đầu build...")
        message_id = sent.message_id
    await safe_edit(
        bot, chat_id, message_id, "🚀 Bắt đầu build...", reply_markup=EMPTY_KEYBOARD
    )
    await start_zip_build_files(
        bot, cfg, ghu, chat_id, message_id,
        pending.zip_name, pending.kind, pending.files,
        tipa=tipa,
        ghb=ghb,
    )


async def prepare_project(
    bot: Bot,
    cfg: Config,
    ai: AI | None,
    ghu: GitHub,
    chat_id: int,
    message_id: int,
    zip_name: str,
    blob: bytes,
) -> None:
    try:
        kind, files = await asyncio.to_thread(collect_upload, zip_name, blob)
    except (zipfile.BadZipFile, tarfile.TarError, ValueError) as exc:
        await safe_edit(
            bot, chat_id, message_id,
            f"❌ <b>Không nhận được file</b>\n• 📄 {html.escape(zip_name)}\n• {clean(exc)}",
            reply_markup=EMPTY_KEYBOARD,
        )
        return

    label = project_label(kind)
    pending = PendingProject(
        sid=f"{int(time.time() * 1000):x}",
        chat_id=chat_id,
        zip_name=zip_name,
        kind=kind,
        files=files,
        project_line=project_summary(files, kind),
        created=time.time(),
    )
    PENDING[chat_id] = pending
    saved = await save_pending_async(pending)
    saved_line = (
        "💾 Đã lưu vào «Dự án đã lưu»"
        if saved
        else "⚠️ Không lưu được vào danh sách (vẫn dùng được)"
    )
    type_line = (
        "• 📄 File đơn (chưa đủ project để build)"
        if kind == GENERIC_KIND
        else f"• 🏗 Loại build: <b>{label}</b>"
    )
    base = (
        f"📥 <b>{html.escape(zip_name)}</b>\n"
        f"• 📦 Số file: {len(files)}\n"
        f"• 🧩 Project: <code>{html.escape(pending.project_line)}</code>\n"
        f"{type_line}\n"
        f"• {saved_line}"
    )
    if ai is None:
        hint = (
            "• 🧠 AI chưa cấu hình — file đã được lưu."
            if kind == GENERIC_KIND
            else "• 🧠 AI chưa cấu hình — bấm Build để chạy."
        )
        await safe_edit(
            bot, chat_id, message_id,
            base + f"\n{hint}",
            reply_markup=project_keyboard(pending, False),
        )
        return

    if kind == GENERIC_KIND:
        choose = base + "\n• 🧠 Bấm «Đọc source» để AI xem file."
    else:
        choose = (
            base
            + "\n\n<b>Chọn cách xử lý:</b>\n"
            "• ⚡ Build luôn — không đọc source, build ngay.\n"
            "• 🧠 Đọc source — AI đọc, tóm tắt, rồi build hoặc chỉnh sửa."
        )
    await safe_edit(
        bot, chat_id, message_id,
        choose,
        reply_markup=choice_keyboard(pending),
    )


HELP_TEXT = (
    "📖 <b>Hướng dẫn nhanh</b>\n\n"
    "<b>1. Build từ file</b>\n"
    "• 📁 Bấm 📎 → gửi file source hoặc file nén (.zip, .rar, .7z, .tar.gz...).\n"
    "• ⚡ Chọn «⚡ Build luôn» (không đọc source) hoặc «🧠 Đọc source» (AI đọc, sửa được).\n"
    "• ✏️ Bấm «Chỉnh sửa source» nếu muốn sửa.\n"
    "• 🚀 Bấm «Build IPA» / «Build TIPA» / «Build APK» / «Build EXE».\n"
    "• 📦 Nhận file hoàn thành kèm tên file gốc, dung lượng, lần chạy.\n\n"
    "<b>2. Build repo có sẵn</b>\n"
    "• 🔨 Bấm «Build repo» hoặc gõ <code>/build ten-nhanh</code>.\n\n"
    "<b>3. Dự án đã lưu</b>\n"
    "• 📚 Bấm «Dự án đã lưu» hoặc gõ <code>/projects</code>.\n"
    "• 📂 Bấm tên để mở • bấm 🧹 để dọn (có xác nhận).\n\n"
    "<b>4. Theo dõi</b>\n"
    "• 📊 «Trạng thái» xem lần chạy mới nhất.\n"
    "• ❌ «Huỷ build» dừng build đang chạy.\n\n"
    "<b>5. Hỏi AI</b>\n"
    "• 🤖 Bấm «Hỏi AI» hoặc gõ câu hỏi bất kỳ về build, source, lỗi thường gặp.\n"
    "• 🧠 Khi đang mở project, AI biết tóm tắt project để trả lời sát hơn.\n"
    "• 🧹 Gõ <code>/reset</code> để xoá hội thoại AI.\n\n"
    "<b>Lưu ý</b>\n"
    "• 🍏 IPA/TIPA chưa ký — cần tự ký (TrollStore/Sideloadly/AltStore).\n"
    "• 🤖 APK bản debug — cài trực tiếp Android.\n"
    "• 🖥 EXE build trên Windows — chạy trực tiếp.\n"
    f"• 📁 File gửi tối đa {ZIP_DOWNLOAD_CAP // 1048576} MB.\n"
)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 <b>Chào bạn! Gửi file source hoặc file nén để build app.</b>\n\n"
        "<b>Các bước:</b>\n"
        "• 📁 Bấm 📎 gửi file (zip, rar, 7z, tar.gz hoặc file source lẻ).\n"
        "• ⚡ Chọn «⚡ Build luôn» hoặc «🧠 Đọc source».\n"
        "• 🧠 Đọc source: AI tóm tắt, sửa được trước khi build.\n"
        "• 🚀 Bấm «Build IPA» / «Build TIPA» / «Build APK» / «Build EXE».\n"
        "• 📦 Bot báo tiến độ rồi gửi file hoàn thành về chat.\n\n"
        "<b>Tiện ích:</b>\n"
        "• 🤖 Gõ câu hỏi bất kỳ để hỏi AI về source, build hoặc cách dùng bot.\n"
        "• 📚 File gửi lên được lưu trong «Dự án đã lưu».\n"
        "• 🔨 Muốn build project có sẵn thì bấm «Build repo».",
        reply_markup=main_keyboard(),
    )


@router.message(Command("projects"))
@router.message(F.text == BTN_PROJECTS)
async def cmd_projects(message: Message) -> None:
    projects = await list_saved_async(message.chat.id)
    keyboard = project_list_keyboard(projects) if projects else None
    await message.answer(render_projects(projects), reply_markup=keyboard)


@router.message(Command("help"))
@router.message(F.text == BTN_HELP)
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT, reply_markup=main_keyboard())


@router.message(Command("id"))
@router.message(F.text == BTN_ID)
async def cmd_id(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else "không rõ"
    await message.answer(
        f"🆔 <b>Thông tin của bạn</b>\n• Chat ID: <code>{message.chat.id}</code>\n• User ID: <code>{user_id}</code>"
    )


@router.message(Command("ai", "chat", "hoi"))
async def cmd_ai(
    message: Message, command: CommandObject, bot: Bot, ai: AI | None
) -> None:
    question = (command.args or "").strip()
    if not question:
        await message.answer(AI_INTRO, reply_markup=main_keyboard())
        return
    await answer_ai_chat(message, bot, ai, question)


@router.message(F.text == BTN_AI)
async def on_ai_button(message: Message) -> None:
    await message.answer(AI_INTRO, reply_markup=main_keyboard())


@router.message(Command("reset", "newchat", "clear"))
async def cmd_reset_chat(message: Message) -> None:
    removed = CHAT_HISTORY.pop(message.chat.id, None)
    if removed:
        await message.answer("🧹 Đã xoá hội thoại AI.", reply_markup=main_keyboard())
    else:
        await message.answer("🧹 Hội thoại AI đang trống.", reply_markup=main_keyboard())


@router.message(Command("build"))
async def cmd_build(
    message: Message,
    command: CommandObject,
    cfg: Config,
    gh: GitHub,
    bot: Bot,
    ghb: GitHub | None = None,
) -> None:
    branch = (command.args or "").strip()[:100] or cfg.branch
    await start_build(bot, cfg, gh, message.chat.id, branch, ghb=ghb)


@router.message(F.text == BTN_BUILD)
async def on_build_button(
    message: Message,
    cfg: Config,
    gh: GitHub,
    bot: Bot,
    ghb: GitHub | None = None,
) -> None:
    await start_build(bot, cfg, gh, message.chat.id, cfg.branch, ghb=ghb)


@router.message(F.text == BTN_ZIP)
async def on_zip_button(message: Message) -> None:
    await message.answer(
        "📁 <b>Gửi file source</b>\n"
        "• 👆 Bấm 📎 → chọn file → gửi.\n"
        "• 🗜 Hỗ trợ .zip .rar .7z .tar.gz và file source lẻ (.py, .cs, .cpp...).\n"
        "• 🍏 Xcode → <code>.ipa</code> / <code>.tipa</code>.\n"
        "• 🤖 Android → <code>.apk</code>.\n"
        "• 🖥 Windows → <code>.exe</code>.\n"
        "• 🧠 AI đọc source và báo tóm tắt trước khi build."
    )


@router.message(F.text == BTN_STATUS)
@router.message(Command("status"))
async def cmd_status(
    message: Message,
    cfg: Config,
    gh: GitHub,
    ghu: GitHub | None,
    ghb: GitHub | None = None,
) -> None:
    chat_id = message.chat.id
    tracked = LAST_RUNS.get(chat_id)

    async def newest(client: GitHub, branch: str | None) -> tuple[dict, GitHub] | None:
        if client is ghb and ghb is not None:
            run_id = await client.newest_build_run_id()
        else:
            run_id = await client.newest_run_id(branch)
        if not run_id:
            return None
        return await client.get_run(run_id), client

    async def one_run(client: GitHub, run_id: int) -> tuple[dict, GitHub]:
        return await client.get_run(run_id), client

    if ghb is not None and cfg.build_repo:
        jobs = [newest(ghb, None)]
    else:
        jobs = [newest(gh, cfg.branch)]
        if ghu is not None and cfg.upload_repo:
            jobs.append(newest(ghu, None))
    if tracked is not None:
        jobs.append(one_run(tracked["gh"], int(tracked["run_id"])))

    results = await asyncio.gather(*jobs, return_exceptions=True)
    candidates: list[tuple[dict, GitHub]] = []
    errors: list[str] = []
    for res in results:
        if isinstance(res, GitHubError):
            errors.append(str(res))
            continue
        if isinstance(res, BaseException):
            raise res
        if res is not None:
            candidates.append(res)

    if not candidates:
        if errors:
            await message.answer(f"❌ Không lấy được trạng thái: {clean(errors[0])}")
        else:
            await message.answer("📭 Chưa có lần build nào.")
        return

    candidates.sort(
        key=lambda item: (
            str(item[0].get("created_at") or ""),
            int(item[0].get("id") or 0),
        ),
        reverse=True,
    )
    seen: set[int] = set()
    blocks = ["📊 <b>Trạng thái build gần nhất</b>"]
    for run, client in candidates:
        if len(seen) >= 2:
            break
        run_id_key = int(run["id"])
        if run_id_key in seen:
            continue
        seen.add(run_id_key)
        title = f"{run.get('display_title') or ''} {run.get('name') or ''}"
        from_upload = bool(cfg.upload_repo) and (
            client.repo == cfg.upload_repo or cfg.upload_repo in title
        )
        label = "📁 Từ file gửi lên" if from_upload else "🔨 Từ repo có sẵn"
        kind_hint = None
        source_hint = None
        if tracked is not None and int(tracked.get("run_id") or 0) == run_id_key:
            kind_hint = str(tracked.get("kind") or "") or None
            source_hint = str(tracked.get("source_name") or "") or None
        blocks.append(f"<b>{label}</b>\n{render_run(run, None, kind_hint, source_hint)}")
    await message.answer("\n\n".join(blocks))


@router.message(F.text == BTN_CANCEL)
@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    cfg: Config,
    gh: GitHub,
    ghb: GitHub | None = None,
) -> None:
    chat_id = message.chat.id
    build = ACTIVE_BUILDS.get(chat_id)
    run_gh = ghb if ghb is not None and cfg.build_repo else gh
    if build is None or not build.running():
        try:
            if run_gh is ghb and ghb is not None:
                run_id = await run_gh.newest_build_run_id()
            else:
                run_id = await run_gh.newest_run_id(cfg.branch)
            if not run_id:
                await message.answer("📭 Không có build nào để huỷ.")
                return
            run = await run_gh.get_run(run_id)
            if run.get("status") == "completed":
                await message.answer("📭 Không có build nào đang chạy để huỷ.")
                return
            await run_gh.cancel(run_id)
        except GitHubError as exc:
            await message.answer(f"❌ Không huỷ được: {clean(exc)}")
            return
        await message.answer(f"🛑 Đã gửi yêu cầu huỷ lần chạy #{run.get('run_number') or run_id}.")
        return

    build.cancelled = True
    run_id = build.run_id
    if run_id is None:
        try:
            if build.marker:
                found = await build.client.find_run(build.marker, build.baseline)
                if found is not None:
                    run_id = int(found["id"])
            else:
                newest_id = await build.client.newest_run_id(build.branch)
                if newest_id > build.baseline:
                    run_id = newest_id
        except GitHubError as exc:
            log.warning("cancel lookup failed for %s: %s", build.branch, exc)
    if run_id is None:
        await message.answer("🛑 Đã đánh dấu huỷ — build sẽ dừng ngay khi hệ thống nhận việc.")
        return
    try:
        await build.client.cancel(run_id)
    except GitHubError as exc:
        await message.answer(f"❌ Không huỷ được: {clean(exc)}")
        return
    number: object = run_id
    with suppress(GitHubError):
        run = await build.client.get_run(run_id)
        number = run.get("run_number") or run_id
    await message.answer(f"🛑 Đã gửi yêu cầu huỷ lần chạy #{number}.")


async def download_document(
    bot: Bot,
    http: aiohttp.ClientSession,
    doc: object,
    chat_id: int,
    message_id: int,
) -> bytes:
    """Download a Telegram document with explicit timeouts, retries and progress.

    A local Bot API server (--local) hands back an absolute path on this host;
    read it directly. Otherwise stream from the API file URL.
    """
    file_id = getattr(doc, "file_id", "")
    declared = int(getattr(doc, "file_size", 0) or 0)
    cap_mb = ZIP_DOWNLOAD_CAP // 1048576
    last_error = ""
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        buf = io.BytesIO()
        last_update = 0.0
        try:
            file = await bot.get_file(file_id, request_timeout=FILE_LOOKUP_TIMEOUT)
            if not file.file_path:
                raise DownloadError("Telegram không trả đường dẫn file")
            api = getattr(getattr(bot, "session", None), "api", None)
            local_path: Path | None = None
            if getattr(api, "is_local", False):
                mapped = api.wrap_local_file.to_local(file.file_path)
                candidate = Path(mapped)
                if candidate.is_file():
                    local_path = candidate
            total = 0
            if local_path is not None:
                total = local_path.stat().st_size
                if total > ZIP_DOWNLOAD_CAP:
                    raise DownloadError(f"file vượt giới hạn {cap_mb} MB của bot")
                with local_path.open("rb") as fh:
                    while True:
                        chunk = await asyncio.to_thread(fh.read, LOCAL_READ_CHUNK)
                        if not chunk:
                            break
                        buf.write(chunk)
                        got = buf.tell()
                        if got > ZIP_DOWNLOAD_CAP:
                            raise DownloadError(f"file vượt giới hạn {cap_mb} MB của bot")
                        now = time.monotonic()
                        if now - last_update >= 1.5:
                            last_update = now
                            pct = min(got * 100 // total, 100) if total > 0 else 0
                            text = (
                                f"⬇️ Đang tải... {got / 1048576:.1f}/"
                                f"{total / 1048576:.1f} MB ({pct}%)"
                            )
                            await safe_edit(bot, chat_id, message_id, text)
            else:
                url = bot.session.api.file_url(bot.token, file.file_path)
                timeout = aiohttp.ClientTimeout(
                    total=DOWNLOAD_TOTAL_TIMEOUT,
                    sock_connect=20,
                    sock_read=DOWNLOAD_SOCK_TIMEOUT,
                )
                async with http.get(url, timeout=timeout) as resp:
                    if resp.status in (429, 500, 502, 503, 504):
                        raise aiohttp.ClientError(f"Telegram HTTP {resp.status}")
                    if resp.status != 200:
                        raise DownloadError(f"Telegram trả HTTP {resp.status}")
                    total = int(resp.headers.get("Content-Length") or declared or 0)
                    if total > ZIP_DOWNLOAD_CAP:
                        raise DownloadError(f"file vượt giới hạn {cap_mb} MB của bot")
                    async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                        if not chunk:
                            continue
                        buf.write(chunk)
                        got = buf.tell()
                        if got > ZIP_DOWNLOAD_CAP:
                            raise DownloadError(f"file vượt giới hạn {cap_mb} MB của bot")
                        now = time.monotonic()
                        if now - last_update >= 1.5:
                            last_update = now
                            if total > 0:
                                pct = min(got * 100 // total, 100)
                                text = (
                                    f"⬇️ Đang tải... "
                                    f"{got / 1048576:.1f}/{total / 1048576:.1f} MB ({pct}%)"
                                )
                            else:
                                text = f"⬇️ Đang tải... {got / 1048576:.1f} MB"
                            await safe_edit(bot, chat_id, message_id, text)
            data = buf.getvalue()
            if not data:
                raise DownloadError("file tải về rỗng")
            if total > 0 and len(data) < total:
                raise aiohttp.ClientPayloadError("tải thiếu dữ liệu")
            return data
        except DownloadError:
            raise
        except (asyncio.TimeoutError, aiohttp.ClientError, TelegramAPIError, OSError) as exc:
            last_error = type(exc).__name__
            log.warning(
                "telegram download %s attempt %d/%d failed: %s",
                file_id,
                attempt,
                DOWNLOAD_ATTEMPTS,
                exc,
            )
            if attempt < DOWNLOAD_ATTEMPTS:
                await safe_edit(
                    bot,
                    chat_id,
                    message_id,
                    f"⚠️ Tải bị ngắt — thử lại ({attempt + 1}/{DOWNLOAD_ATTEMPTS})...",
                )
                await asyncio.sleep(2 * attempt)
    raise DownloadError(
        f"kết nối tới Telegram bị ngắt sau {DOWNLOAD_ATTEMPTS} lần thử ({last_error or 'không rõ'})"
    )


@router.message(F.document)
async def on_document(
    message: Message,
    cfg: Config,
    bot: Bot,
    ghu: GitHub | None,
    ai: AI | None,
    http: aiohttp.ClientSession,
) -> None:
    doc = message.document
    if doc is None:
        return
    zip_name = doc.file_name or "upload"
    if ghu is None or not cfg.upload_repo:
        await message.answer("⚠️ Bot chưa được cấu hình nơi nhận file (UPLOAD_REPO).")
        return
    chat_id = message.chat.id
    if chat_id in DOWNLOADS:
        await message.answer("⏳ File trước đang tải — chờ xong rồi gửi tiếp.")
        return
    running = ACTIVE_BUILDS.get(chat_id)
    if running is not None and running.running():
        await message.answer("⏳ Đang có build chạy — chờ xong hoặc bấm «❌ Huỷ build».")
        return
    size = int(doc.file_size or 0)
    if size > ZIP_DOWNLOAD_CAP:
        await message.answer(
            f"⚠️ <b>{html.escape(zip_name)}</b> nặng {size / 1048576:.1f} MB — "
            f"vượt giới hạn {ZIP_DOWNLOAD_CAP // 1048576} MB.\n"
            "• 🗜 Xoá bớt build/Pods/.git/node_modules rồi nén lại."
        )
        return
    note = await message.answer(
        f"📥 <b>{html.escape(zip_name)}</b> ({size / 1048576:.1f} MB)\n"
        "• ⬇️ Đang tải file..."
    )
    DOWNLOADS.add(chat_id)
    try:
        blob = await download_document(bot, http, doc, chat_id, note.message_id)
        await safe_edit(
            bot, chat_id, note.message_id,
            f"✅ Đã tải xong <b>{html.escape(zip_name)}</b> ({len(blob) / 1048576:.1f} MB)\n"
            "• 🧩 Đang xử lý file...",
            reply_markup=EMPTY_KEYBOARD,
        )
        await prepare_project(
            bot, cfg, ai, ghu, chat_id, note.message_id, zip_name, blob
        )
    except DownloadError as exc:
        log.warning("download failed for %s: %s", zip_name, exc)
        await safe_edit(
            bot, chat_id, note.message_id,
            f"❌ <b>Tải file thất bại</b>\n• 📄 {html.escape(zip_name)}\n• {clean(exc)}",
            reply_markup=EMPTY_KEYBOARD,
        )
    except Exception:
        log.exception("document flow failed for %s", zip_name)
        await safe_edit(
            bot, chat_id, note.message_id,
            "⚠️ <b>Có lỗi khi xử lý file</b>\n• Gửi lại file giúp mình nhé.",
            reply_markup=EMPTY_KEYBOARD,
        )
    finally:
        DOWNLOADS.discard(chat_id)


@router.callback_query(F.data.startswith("p:"))
async def on_project_callback(
    cb: CallbackQuery,
    cfg: Config,
    bot: Bot,
    ghu: GitHub | None,
    ai: AI | None,
    ghb: GitHub | None = None,
) -> None:
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    sid = parts[2] if len(parts) > 2 else ""
    chat_id = cb.message.chat.id if cb.message is not None else cb.from_user.id
    pending = PENDING.get(chat_id)
    if pending is None or pending.sid != sid:
        loaded = await load_saved_async(chat_id, sid) if valid_pid(sid) else None
        if loaded is None:
            await cb.answer("Phiên này đã cũ — gửi lại file source nhé.", show_alert=True)
            return
        PENDING[chat_id] = loaded
        pending = loaded
    message_id = cb.message.message_id if cb.message is not None else None

    if action in ("build", "tipa"):
        await _begin_zip_build(
            cb, cfg, bot, ghu, chat_id, message_id, pending,
            tipa=action == "tipa",
            ghb=ghb,
        )
        return

    if action == "quick":
        if pending.kind == GENERIC_KIND:
            await cb.answer("File đơn chưa đủ project để build.", show_alert=True)
            return
        if pending.kind == "ios":
            await cb.answer()
            if message_id is not None:
                await safe_edit(
                    bot, chat_id, message_id,
                    render_quick_choice(pending),
                    reply_markup=quick_build_keyboard(pending),
                )
            return
        await _begin_zip_build(
            cb, cfg, bot, ghu, chat_id, message_id, pending,
            ghb=ghb,
        )
        return

    if action == "edit":
        if ai is None:
            await cb.answer("AI chưa cấu hình.", show_alert=True)
            return
        pending.awaiting_edit = True
        await cb.answer()
        await bot.send_message(
            chat_id,
            "✏️ <b>Chỉnh sửa source</b>\n"
            "• Gửi tin nhắn mô tả thay đổi (đổi tên app, bundle id, giao diện, thêm chức năng...).",
        )
        return

    if action == "read":
        if ai is None:
            await cb.answer("AI chưa cấu hình.", show_alert=True)
            return
        first_read = pending.analysis is None
        await cb.answer("Đang đọc source..." if first_read else "Đang đọc lại source...")
        pending.awaiting_edit = False
        if message_id is not None:
            await safe_edit(
                bot, chat_id, message_id,
                "🧠 <b>Đang đọc source...</b>" if first_read else "🧠 <b>Đang đọc lại source...</b>",
                reply_markup=EMPTY_KEYBOARD,
            )
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
            data = await analyze_project(cfg, ai, pending)
        except AIError as exc:
            log.warning("re-analysis failed: %s", exc)
            if message_id is not None:
                await safe_edit(
                    bot, chat_id, message_id,
                    f"⚠️ <b>AI không đọc được source</b>\n• {clean(exc)}",
                    reply_markup=project_keyboard(pending, True),
                )
            return
        pending.analysis = data
        await save_pending_async(pending)
        if message_id is not None:
            await safe_edit(
                bot, chat_id, message_id,
                render_analysis(pending, data),
                reply_markup=project_keyboard(pending, True),
            )
        return

    if action == "drop":
        PENDING.pop(chat_id, None)
        await cb.answer("Đã huỷ.")
        if message_id is not None:
            await safe_edit(
                bot, chat_id, message_id,
                "❌ <b>Đã huỷ project đang chờ</b>\n• Gửi file source mới khi cần.",
                reply_markup=EMPTY_KEYBOARD,
            )
        return

    await cb.answer()


@router.callback_query(F.data.startswith("pr:"))
async def on_projects_callback(
    cb: CallbackQuery, cfg: Config, bot: Bot, ghu: GitHub | None, ai: AI | None
) -> None:
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    pid = parts[2] if len(parts) > 2 else ""
    chat_id = cb.message.chat.id if cb.message is not None else cb.from_user.id
    message_id = cb.message.message_id if cb.message is not None else None

    async def show_list(prefix: str = "", keep_buttons: bool = True) -> None:
        projects = await list_saved_async(chat_id)
        text = prefix + render_projects(projects)
        markup = project_list_keyboard(projects) if (projects and keep_buttons) else EMPTY_KEYBOARD
        if message_id is not None:
            await safe_edit(bot, chat_id, message_id, text, reply_markup=markup)
        else:
            await bot.send_message(chat_id, text, reply_markup=markup)

    if action == "list":
        await cb.answer()
        await show_list()
        return

    if action == "open":
        pending = await load_saved_async(chat_id, pid)
        if pending is None:
            await cb.answer("Không tìm thấy dự án đã lưu (có thể đã bị dọn).", show_alert=True)
            await show_list()
            return
        PENDING[chat_id] = pending
        await cb.answer("Đã mở dự án.")
        text = render_saved_detail(pending)
        markup = project_keyboard(pending, ai is not None)
        if message_id is not None:
            await safe_edit(bot, chat_id, message_id, text, reply_markup=markup)
        else:
            await bot.send_message(chat_id, text, reply_markup=markup)
        return

    if action == "clean":
        meta = await asyncio.to_thread(read_saved_meta, chat_id, pid)
        if meta is None:
            await cb.answer("Không tìm thấy dự án đã lưu.", show_alert=True)
            await show_list()
            return
        await cb.answer()
        name = html.escape(str(meta.get("name") or "project"))
        raw_kind = str(meta.get("kind") or "ios")
        kind = (
            "APK" if raw_kind == "android"
            else "EXE" if raw_kind == "windows"
            else "FILE" if raw_kind == GENERIC_KIND
            else "IPA/TIPA"
        )
        text = (
            "🧹 <b>Dọn dự án này?</b>\n"
            f"• 📦 <b>{name}</b> • {kind} • {int(meta.get('files') or 0)} file\n"
            "• ⚠️ Xoá vĩnh viễn khỏi máy chủ bot, không hoàn tác."
        )
        if message_id is not None:
            await safe_edit(bot, chat_id, message_id, text, reply_markup=confirm_clean_keyboard(pid))
        return

    if action == "del":
        meta = await asyncio.to_thread(read_saved_meta, chat_id, pid)
        name = html.escape(str((meta or {}).get("name") or "project"))
        deleted = await delete_saved_async(chat_id, pid)
        if not deleted:
            await cb.answer("Không tìm thấy dự án hoặc đã bị dọn trước đó.", show_alert=True)
            await show_list()
            return
        current = PENDING.get(chat_id)
        if current is not None and current.sid == pid:
            PENDING.pop(chat_id, None)
        log.info("cleaned saved project %s/%s (%s)", chat_id, pid, name)
        await cb.answer("🧹 Đã dọn dự án.")
        await show_list(prefix=f"🧹 Đã dọn <b>{name}</b> khỏi danh sách.\n\n")
        return

    await cb.answer()


@router.message(F.text & ~F.text.startswith("/"))
async def on_free_text(
    message: Message, cfg: Config, bot: Bot, ai: AI | None
) -> None:
    text = (message.text or "").strip()
    if not text:
        return
    pending = PENDING.get(message.chat.id)
    if pending is None or not pending.awaiting_edit:
        await answer_ai_chat(message, bot, ai, text)
        return
    if ai is None:
        await message.answer("⚠️ AI chưa được cấu hình.")
        return
    instruction = text
    pending.awaiting_edit = False
    note = await message.answer("🧠 <b>Đang đọc và sửa source...</b>")
    try:
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        data = await edit_project(cfg, ai, pending, instruction)
    except AIError as exc:
        log.warning("edit failed: %s", exc)
        await safe_edit(
            bot, message.chat.id, note.message_id,
            f"⚠️ <b>AI không sửa được</b>\n• {clean(exc)}\n"
            "• Bấm «✏️ Chỉnh sửa source» để thử lại.",
            reply_markup=project_keyboard(pending, True),
        )
        return
    plan = str(data.get("plan") or "")
    changes, failures = apply_edits(pending.files, data)
    pending.edits += 1
    await save_pending_async(pending)
    log.info(
        "ai edit %s: %d changed, %d failed", pending.zip_name, len(changes), len(failures)
    )
    await safe_edit(
        bot, message.chat.id, note.message_id,
        render_edit_result(pending, plan, changes, failures),
        reply_markup=project_keyboard(pending, True),
    )


HANDOVER_POLL_SECONDS = 5.0
HANDOVER_WAIT_SLACK_SECONDS = 300.0


def successor_inputs(cfg: Config) -> dict[str, str]:
    """Workflow inputs for the runner run that takes over from this one."""
    return {
        "lifetime_seconds": str(int(cfg.bot_lifetime)),
        "handover": "1",
    }


async def claim_runner_slot(
    self_gh: GitHub | None,
    workflow: str,
    run_id: int,
    *,
    handover: bool,
    wait_limit: float,
    poll: float = HANDOVER_POLL_SECONDS,
    sleep=asyncio.sleep,
) -> str:
    """Decide whether this runner run should poll Telegram.

    The oldest active run of the runner workflow serves. A handover run waits
    (bounded) for the retiring older run to finish; a scheduled or manual run
    exits immediately while any other run is active.
    """
    if self_gh is None or run_id <= 0:
        return "proceed"
    deadline = time.monotonic() + max(wait_limit, 0.0)
    errors = 0
    last_waiting: tuple[int, ...] = ()
    while True:
        active: set[int] | None = None
        try:
            active = await self_gh.active_workflow_run_ids(workflow)
            errors = 0
        except GitHubError as exc:
            errors += 1
            log.warning("runner slot check failed (%d): %s", errors, exc)
        if active is not None:
            others = active - {run_id}
            if not others:
                return "proceed"
            if not handover:
                log.info("another runner run is active (%s); exiting", sorted(others))
                return "exit"
            waiting = tuple(sorted(rid for rid in others if rid < run_id))
            if not waiting:
                return "proceed"
            if waiting != last_waiting:
                last_waiting = waiting
                log.info(
                    "handover run %s waiting for older runner run(s) %s",
                    run_id,
                    waiting,
                )
        elif not handover and errors >= 3:
            log.warning("runner slot check unavailable; starting without election")
            return "proceed"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.warning("runner slot wait limit %.0fs reached", wait_limit)
            return "timeout"
        await sleep(min(poll, max(remaining, 0.0)))


async def main() -> None:
    global REMOTE
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    load_dotenv()
    cfg = Config.from_env()
    log.info("owner-only mode, allowed user ids: %s", sorted(cfg.allowed_users))
    log.info(
        "lifetime=%.0fs grace=%.0fs handover_lead=%.0fs data_repo=%s self_repo=%s@%s",
        cfg.bot_lifetime,
        cfg.shutdown_grace,
        cfg.handover_lead,
        cfg.data_repo or "-",
        cfg.self_repo or "-",
        cfg.self_ref,
    )

    async with aiohttp.ClientSession() as session:
        gh = GitHub(cfg.github_token, cfg.repo, session)
        ghu = GitHub(cfg.github_token, cfg.upload_repo, session) if cfg.upload_repo else None
        ghb = GitHub(cfg.github_token, cfg.build_repo, session) if cfg.build_repo else None
        self_gh = (
            GitHub(cfg.github_token, cfg.self_repo, session) if cfg.self_repo else None
        )
        if cfg.data_repo:
            try:
                REMOTE = RemoteStore(
                    session, cfg.github_token, cfg.data_repo, cfg.data_branch
                )
            except RemoteStoreError as exc:
                log.warning("remote saved-project store disabled: %s", exc)
                REMOTE = None
        ai = (
            AI(
                cfg.ai_base_url,
                cfg.ai_api_key,
                cfg.ai_model,
                session,
                timeout=cfg.ai_timeout,
                max_tokens=cfg.ai_max_tokens,
                temperature=cfg.ai_temperature,
            )
            if cfg.ai_model
            else None
        )

        async def _check_repo() -> None:
            try:
                repo = await gh.check()
                if ghb is not None:
                    await ghb.check()
            except GitHubError as exc:
                raise SystemExit(f"github access failed: {clean(exc)}") from exc
            log.info(
                "repo %s reachable, default branch %s, build host %s@%s",
                cfg.repo,
                repo.get("default_branch"),
                cfg.build_repo or cfg.upload_repo or "-",
                cfg.build_branch,
            )

        async def _sync_remote() -> None:
            remote = REMOTE
            if remote is None:
                return
            try:
                pulled = await remote.pull_metadata(PROJECTS_ROOT)
                log.info(
                    "remote saved metadata synced: %d updated from %s@%s (zips on demand)",
                    pulled, cfg.data_repo, cfg.data_branch,
                )
            except (RemoteStoreError, aiohttp.ClientError, OSError) as exc:
                log.warning("remote saved metadata pull failed: %s", exc)

        async def _warm_ai() -> None:
            if ai is None:
                log.info("AI disabled (AI_MODEL is empty)")
                return
            log.info("AI model %s at %s", cfg.ai_model, cfg.ai_base_url)
            try:
                await ai.ping()
                log.info("AI endpoint reachable")
            except (AIError, aiohttp.ClientError) as exc:
                log.warning("AI endpoint not ready: %s", exc)

        # Repo check, saved-project sync and AI warm-up are independent; don't pay
        # their latencies one after another before polling starts.
        await asyncio.gather(_check_repo(), _sync_remote(), _warm_ai())

        telegram_session: AiohttpSession | None = None
        if cfg.telegram_api_base:
            log.info(
                "using Telegram Bot API server %s (local=%s)",
                cfg.telegram_api_base,
                cfg.telegram_api_local,
            )
            telegram_session = AiohttpSession(
                api=TelegramAPIServer.from_base(
                    cfg.telegram_api_base, is_local=cfg.telegram_api_local
                )
            )
        bot = Bot(
            cfg.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
            session=telegram_session,
        )
        dp = Dispatcher()
        dp["cfg"] = cfg
        dp["gh"] = gh
        dp["ghu"] = ghu
        dp["ghb"] = ghb
        dp["http"] = session
        dp["ai"] = ai

        gate = AuthMiddleware(cfg.allowed_users)
        dp.message.middleware(gate)
        dp.callback_query.middleware(gate)
        dp.include_router(router)

        @dp.errors()
        async def on_unhandled_error(event: ErrorEvent, bot: Bot) -> bool:
            log.error("unhandled update error: %s", event.exception, exc_info=event.exception)
            update = event.update
            chat_id = None
            if update.message is not None:
                chat_id = update.message.chat.id
            elif update.callback_query is not None and update.callback_query.message is not None:
                chat_id = update.callback_query.message.chat.id
            if chat_id in cfg.allowed_users:
                with suppress(Exception):
                    await bot.send_message(
                        chat_id,
                        "⚠️ Có lỗi khi xử lý tin nhắn vừa rồi. Thử lại giúp mình nhé.",
                    )
            return True

        async def _shutdown() -> None:
            if BG_TASKS:
                await asyncio.wait(list(BG_TASKS), timeout=15)
            tasks = [
                b.task
                for b in ACTIVE_BUILDS.values()
                if b.task is not None and not b.task.done()
            ]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        dp.shutdown.register(_shutdown)

        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Bắt đầu / xem menu"),
                BotCommand(command="ai", description="Hỏi AI về build / source / cách dùng bot"),
                BotCommand(command="build", description="Build repo có sẵn (gõ /build [nhánh])"),
                BotCommand(command="status", description="Xem trạng thái lần build mới nhất"),
                BotCommand(command="projects", description="Danh sách dự án nguồn đã lưu / dọn dự án"),
                BotCommand(command="cancel", description="Huỷ lần build đang chạy"),
                BotCommand(command="reset", description="Xoá hội thoại AI"),
                BotCommand(command="help", description="Hướng dẫn sử dụng"),
                BotCommand(command="id", description="Xem chat ID / user ID của bạn"),
            ]
        )
        async def _wait_active_builds() -> None:
            deadline = time.monotonic() + max(cfg.shutdown_grace, 0.0)
            while time.monotonic() < deadline:
                running = [b for b in ACTIVE_BUILDS.values() if b.running()]
                if not running:
                    return
                remaining = max(deadline - time.monotonic(), 0.0)
                log.info(
                    "lifetime reached; waiting %.0fs for %d active build(s)",
                    remaining, len(running),
                )
                await asyncio.sleep(min(2.0, remaining))

        run_id = 0
        raw_run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
        if raw_run_id.isdigit():
            run_id = int(raw_run_id)
        handover = os.environ.get("RUNNER_HANDOVER", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        if self_gh is not None and run_id > 0 and cfg.bot_lifetime > 0:
            wait_limit = (
                cfg.handover_lead + cfg.shutdown_grace + HANDOVER_WAIT_SLACK_SECONDS
            )
            verdict = await claim_runner_slot(
                self_gh,
                cfg.self_workflow,
                run_id,
                handover=handover,
                wait_limit=wait_limit,
            )
            log.info(
                "runner slot: run_id=%s handover=%s verdict=%s",
                run_id,
                handover,
                verdict,
            )
            if verdict != "proceed":
                return

        successor_sent = False

        async def _try_dispatch(reason: str) -> bool:
            nonlocal successor_sent
            if successor_sent:
                return True
            if self_gh is not None and run_id > 0:
                try:
                    active = await self_gh.active_workflow_run_ids(
                        cfg.self_workflow, exclude_events=("schedule",)
                    )
                except GitHubError as exc:
                    log.warning("successor check failed: %s", exc)
                    active = set()
                newer = sorted(rid for rid in active if rid > run_id)
                if newer:
                    log.info(
                        "successor run already active (%s); not dispatching (%s)",
                        newer, reason,
                    )
                    successor_sent = True
                    return True
            inputs = successor_inputs(cfg)
            log.info(
                "dispatching next run %s/%s@%s (%s) inputs=%s",
                cfg.self_repo, cfg.self_workflow, cfg.self_ref, reason, inputs,
            )
            try:
                await dispatch_workflow(
                    session,
                    cfg.github_token,
                    cfg.self_repo,
                    cfg.self_workflow,
                    cfg.self_ref,
                    inputs=inputs,
                )
            except RemoteStoreError as exc:
                log.error("self-dispatch failed (%s): %s", reason, exc)
                return False
            successor_sent = True
            return True

        log.info("polling")
        polling_task = asyncio.create_task(dp.start_polling(bot))
        if cfg.bot_lifetime > 0:
            deadline = time.monotonic() + cfg.bot_lifetime
            lead = min(max(cfg.handover_lead, 0.0), cfg.bot_lifetime / 2.0)
            dispatch_at = deadline - lead
            lifetime_over = False
            while True:
                now = time.monotonic()
                if cfg.self_repo and not successor_sent and now >= dispatch_at:
                    if await _try_dispatch("pre-dispatch"):
                        continue
                    next_wait = min(20.0, max(deadline - time.monotonic(), 0.0))
                elif cfg.self_repo and not successor_sent:
                    next_wait = max(dispatch_at - now, 0.0)
                else:
                    next_wait = max(deadline - now, 0.0)
                done, _ = await asyncio.wait({polling_task}, timeout=next_wait)
                if done:
                    await polling_task
                    break
                if time.monotonic() >= deadline:
                    lifetime_over = True
                    break
            if lifetime_over:
                log.info("bot lifetime %.0fs reached", cfg.bot_lifetime)
                await _wait_active_builds()
                await dp.stop_polling()
                try:
                    await asyncio.wait_for(polling_task, timeout=60)
                except asyncio.TimeoutError:
                    log.warning("polling task did not stop within 60s")
        else:
            await polling_task

        if cfg.bot_lifetime > 0 and cfg.self_repo:
            if not await _try_dispatch("exit"):
                raise SystemExit(1)
            log.info("next run dispatched")


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
