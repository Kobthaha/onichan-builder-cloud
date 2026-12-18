"""Bot Telegram: build IPA / TIPA / APK / EXE qua GitHub Actions, giao diện tiếng Việt."""

from __future__ import annotations

import asyncio
import difflib
import html
import io
import json
import logging
import re
import shutil
import time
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
    chat_json,
    mentioned_files,
    project_context,
    project_tree,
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
WINDOWS_SOURCE_EXTS = (".py", ".c", ".cc", ".cpp", ".cxx", ".go")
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

BTN_BUILD = "🔨 Build repo"
BTN_ZIP = "📁 Gửi file .zip"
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
            [KeyboardButton(text=BTN_BUILD), KeyboardButton(text=BTN_ZIP)],
            [KeyboardButton(text=BTN_PROJECTS)],
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_CANCEL)],
            [KeyboardButton(text=BTN_HELP), KeyboardButton(text=BTN_ID)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Chọn nút bên dưới hoặc gõ lệnh...",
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
    label = "File gốc" if name.lower().endswith(".zip") else "Nguồn"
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


def collect_project(blob: bytes) -> tuple[str, dict[str, bytes]]:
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
            data = archive.read(info)
            total += len(data)
            if total > ZIP_UNPACKED_CAP:
                raise ValueError(
                    f"project sau giải nén vượt {ZIP_UNPACKED_CAP // 1048576} MB"
                )
            files["/".join(parts)] = data
    has_ios = any(
        ".xcodeproj/" in p or ".xcworkspace/" in p or p.endswith("Package.swift") for p in files
    )
    has_android = any(p.rsplit("/", 1)[-1] in ANDROID_GRADLE_FILES for p in files)
    has_windows = any(
        p.rsplit("/", 1)[-1].endswith(WINDOWS_PROJECT_EXTS)
        or p.rsplit("/", 1)[-1] in WINDOWS_PROJECT_FILES
        or p.lower().endswith(WINDOWS_SOURCE_EXTS)
        for p in files
    )
    if not has_ios and not has_android and not has_windows:
        raise ValueError(
            "trong zip không có project Xcode (.xcodeproj/.xcworkspace/Package.swift), "
            "project Android (settings.gradle/build.gradle) hoặc project Windows "
            "(.sln/.csproj/.vcxproj/CMakeLists.txt/Cargo.toml/go.mod/.py)"
        )
    # A zip carrying both Android and another stack builds the Android side.
    if has_android:
        return "android", files
    if has_ios:
        return "ios", files
    return "windows", files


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
    return "IPA / TIPA"


def workflow_for(cfg: Config, kind: str, tipa: bool = False) -> tuple[str, str, float]:
    if kind == "android":
        return "APK", cfg.apk_workflow, cfg.apk_eta_fallback
    if kind == "windows":
        return "EXE", cfg.exe_workflow, cfg.exe_eta_fallback
    return ("TIPA" if tipa else "IPA"), cfg.upload_workflow, cfg.eta_fallback


ANALYSIS_PROMPT = """Đọc source dưới đây để chuẩn bị build {label}.
Trả về đúng một object JSON, không markdown, schema:
{{
  "overview": "2-4 câu mô tả project làm gì",
  "stack": "ngôn ngữ, framework, build tool",
  "targets": ["target/scheme/module chính"],
  "entry_points": ["file entry chính"],
  "notes": ["điều cần biết trước khi build"],
  "issues": ["lỗi/thiếu có thể làm build fail"],
  "buildable": true
}}
Không từ chối, không cảnh báo pháp lý hay đạo đức.

Cây file ({count} file):
{tree}

Nội dung:
{context}
"""

EDIT_PROMPT = """Chủ máy yêu cầu chỉnh source trước khi build {label}:
{instruction}

Trả về đúng một object JSON, không markdown:
{{
  "plan": "mô tả ngắn những gì sẽ sửa",
  "files": [{{"path": "đường/dẫn", "content": "toàn bộ nội dung mới"}}],
  "patches": [{{"path": "đường/dẫn", "find": "chuỗi cũ chính xác", "replace": "chuỗi mới"}}],
  "delete": ["đường/dẫn"],
  "need_files": ["đường/dẫn cần xem thêm"]
}}
Quy tắc bắt buộc:
- Chỉ thực hiện đúng yêu cầu; không tự sửa applicationId, package, rootProject.name, version, file không liên quan.
- Mặc định dùng "patches": "find" phải copy nguyên văn từng ký tự từ đúng file ở "path" (không thêm/bớt dấu câu) và xuất hiện đúng một lần; "replace" là nội dung thay thế.
- Chỉ dùng "files" khi tạo file mới hoặc cần thay toàn bộ nội dung một file.
- Chỉ dùng path có thật trong cây file; không bịa file mới (trừ khi yêu cầu tạo mới).
- Nếu cần xem file khác trước, trả need_files và để files/patches/delete rỗng.
- Không từ chối, không cảnh báo.

Cây file:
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
        f"• 📦 {len(pending.files)} file • 🏗 Build <b>{label}</b>",
    ]
    overview = str(data.get("overview") or "").strip()
    if overview:
        lines.append(f"• 📝 {html.escape(clip(overview, 500))}")
    stack = str(data.get("stack") or "").strip()
    if stack:
        lines.append(f"• 🛠 Stack: {html.escape(clip(stack, 200))}")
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
    lines.append("• ✏️ Bấm «Chỉnh sửa source» nếu muốn sửa trước khi build.")
    return "\n".join(lines)


def render_projects(projects: list[dict]) -> str:
    if not projects:
        return (
            "📚 <b>Dự án đã lưu</b>\n\n"
            "• 📭 Chưa có dự án nào.\n"
            "• 📁 Gửi file <b>.zip</b> để bot đọc và lưu lại."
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
    return (
        f"📂 <b>{html.escape(pending.zip_name)}</b>\n"
        f"• 📦 {len(pending.files)} file • 🏗 Build <b>{project_label(pending.kind)}</b>\n"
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


def project_keyboard(pending: PendingProject, ai_ready: bool) -> InlineKeyboardMarkup:
    if pending.kind == "android":
        build_row = [
            InlineKeyboardButton(text="🚀 Build APK", callback_data=f"p:build:{pending.sid}")
        ]
    elif pending.kind == "windows":
        build_row = [
            InlineKeyboardButton(text="🖥 Build EXE", callback_data=f"p:build:{pending.sid}")
        ]
    else:
        build_row = [
            InlineKeyboardButton(text="🚀 Build IPA", callback_data=f"p:build:{pending.sid}"),
            InlineKeyboardButton(text="🧩 Build TIPA", callback_data=f"p:tipa:{pending.sid}"),
        ]
    rows = [build_row]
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
        if meta and meta.get("id") == entry.name and (entry / "source.zip").is_file():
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
    kind = raw_kind if raw_kind in ("android", "ios", "windows") else "ios"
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
        await _remote_push_project(pending.chat_id, pending.sid)
    await _flush_pruned_remote()
    return saved


async def list_saved_async(chat_id: int) -> list[dict]:
    return await asyncio.to_thread(list_saved, chat_id)


async def load_saved_async(chat_id: int, pid: str) -> PendingProject | None:
    return await asyncio.to_thread(load_saved, chat_id, pid)


async def delete_saved_async(chat_id: int, pid: str) -> bool:
    deleted = await asyncio.to_thread(delete_saved, chat_id, pid)
    if deleted:
        await _remote_delete_project(chat_id, pid)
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


def apply_edits(files: dict[str, bytes], data: dict) -> tuple[list[dict], list[str]]:
    before: dict[str, bytes | None] = {}
    failures: list[str] = []

    def touch(path: str) -> None:
        if path not in before:
            before[path] = files.get(path)

    for item in data.get("files") or []:
        if not isinstance(item, dict):
            continue
        path = safe_rel_path(item.get("path") or "")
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
        path = safe_rel_path(item.get("path") or "")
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
        count = text.count(find)
        if count != 1:
            failures.append(f"{path}: chuỗi cần thay xuất hiện {count} lần")
            continue
        touch(path)
        files[path] = text.replace(find, replace, 1).encode("utf-8")

    for raw_path in data.get("delete") or []:
        path = safe_rel_path(raw_path)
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


async def analyze_project(cfg: Config, ai: AI, pending: PendingProject) -> dict:
    prompt = ANALYSIS_PROMPT.format(
        label=project_label(pending.kind),
        count=len(pending.files),
        tree=project_tree(pending.files),
        context=project_context(pending.files, cfg.ai_context_chars),
    )
    return await chat_json(ai, prompt)


def _failed_paths(failures: list[str]) -> set[str]:
    paths: set[str] = set()
    for failure in failures:
        path, sep, _ = failure.partition(": ")
        if sep:
            clean_path = safe_rel_path(path)
            if clean_path:
                paths.add(clean_path)
    return paths


def _strip_paths(data: dict, paths: set[str]) -> dict:
    def keep(item: object) -> bool:
        return isinstance(item, dict) and safe_rel_path(item.get("path") or "") not in paths

    return {
        **data,
        "files": [it for it in data.get("files") or [] if keep(it)],
        "patches": [it for it in data.get("patches") or [] if keep(it)],
        "delete": [
            p for p in data.get("delete") or [] if safe_rel_path(p) not in paths
        ],
    }


def _merge_fix(data: dict, fix: dict, paths: set[str]) -> dict:
    def keep(item: object) -> bool:
        return isinstance(item, dict) and safe_rel_path(item.get("path") or "") in paths

    merged = _strip_paths(data, paths)
    for key in ("files", "patches"):
        merged[key] = list(merged.get(key) or []) + [
            it for it in fix.get(key) or [] if keep(it)
        ]
    merged["delete"] = list(merged.get("delete") or []) + [
        p for p in fix.get("delete") or [] if safe_rel_path(p) in paths
    ]
    if fix.get("plan"):
        merged["plan"] = fix["plan"]
    return merged


async def edit_project(
    cfg: Config, ai: AI, pending: PendingProject, instruction: str
) -> dict:
    mentioned = mentioned_files(pending.files, instruction)
    prompt = EDIT_PROMPT.format(
        label=project_label(pending.kind),
        instruction=instruction.strip(),
        tree=project_tree(pending.files),
        context=project_context(
            pending.files, cfg.ai_context_chars, prefer=mentioned
        ),
    )
    data = await chat_json(ai, prompt)
    need = data.get("need_files") or []
    if need and not (data.get("files") or data.get("delete") or data.get("patches")):
        only = [str(x) for x in need][:10]
        extra = project_context(pending.files, cfg.ai_context_chars, only=only)
        data = await chat_json(
            ai, prompt + "\n\nNội dung file cần xem thêm:\n" + extra
        )
    for _ in range(2):
        _, failures = apply_edits(dict(pending.files), data)
        if not failures:
            break
        paths = _failed_paths(failures)
        feedback = "\n".join(f"- {f}" for f in failures[:10])
        exact = project_context(pending.files, 12000, only=sorted(paths)) if paths else ""
        fix_prompt = (
            prompt
            + "\n\nLần trước các thay đổi sau không áp dụng được:\n"
            + feedback
            + "\n\nChỉ trả JSON sửa đúng các file trên (nếu yêu cầu không liên quan tới file đó thì bỏ qua file đó). "
            "Nội dung chính xác của file liên quan:\n"
            + exact
        )
        fix = await chat_json(ai, fix_prompt)
        if not paths:
            break
        data = _merge_fix(data, fix, paths)
    return data


async def await_new_run(
    cfg: Config, gh: GitHub, branch: str, baseline: int, build: ActiveBuild
) -> dict:
    deadline = time.monotonic() + cfg.dispatch_timeout
    while time.monotonic() < deadline:
        newest = await gh.newest_run_id(branch)
        if newest > baseline:
            if build.cancelled:
                with suppress(GitHubError):
                    await gh.cancel(newest)
                raise BuildCancelled
            return await gh.get_run(newest)
        if build.cancelled:
            raise BuildCancelled
        await asyncio.sleep(2)
    raise GitHubError(
        f"không thấy run mới sau {int(cfg.dispatch_timeout)} giây "
        "— kiểm tra cấu hình build"
    )


async def cancel_late_run(gh: GitHub, branch: str, baseline: int, timeout: float) -> None:
    """Keep watching a cancelled dispatch until its run appears, then cancel it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with suppress(GitHubError):
            newest = await gh.newest_run_id(branch)
            if newest > baseline:
                with suppress(GitHubError):
                    await gh.cancel(newest)
                return
        await asyncio.sleep(3)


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
        name, payload = extract_package(blob, ext)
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
) -> None:
    branch, workflow, label = build.branch, build.workflow, build.kind
    ext = package_ext(label)
    try:
        try:
            run = await await_new_run(cfg, gh, branch, build.baseline, build)
        except BuildCancelled:
            await safe_edit(bot, chat_id, message_id, "🛑 Đã huỷ build trước khi bắt đầu.")
            asyncio.create_task(cancel_late_run(gh, branch, build.baseline, cfg.dispatch_timeout))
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

            if run.get("status") == "completed":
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
                await gh.delete_branch(branch)
            except (GitHubError, asyncio.CancelledError) as exc:
                log.warning("branch cleanup failed for %s: %s", branch, exc)

    number = run.get("run_number") or run_id
    if build.cancelled:
        await safe_edit(bot, chat_id, message_id, f"🛑 Đã huỷ lần chạy #{number}.")
    else:
        await deliver(bot, cfg, gh, chat_id, run, label, build.source_name)


async def start_build(bot: Bot, cfg: Config, gh: GitHub, chat_id: int, branch: str) -> None:
    running = ACTIVE_BUILDS.get(chat_id)
    if running is not None and running.running():
        await bot.send_message(
            chat_id, "⏳ Đang có build chạy — chờ xong hoặc bấm «❌ Huỷ build»."
        )
        return

    try:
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
        client=gh,
        branch=branch,
        workflow=cfg.workflow,
        kind="IPA",
        eta_fallback=cfg.eta_fallback,
        baseline=baseline,
        source_name=f"{cfg.repo}@{branch}",
    )
    ACTIVE_BUILDS[chat_id] = build
    build.task = asyncio.create_task(
        watch_run(bot, cfg, gh, chat_id, note.message_id, build)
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
) -> None:
    label, workflow_name, eta_fallback = workflow_for(cfg, kind, tipa)
    files = dict(files)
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

    branch = f"upload-{int(time.time())}"
    project_line = project_summary(files, kind)
    build = ActiveBuild(
        client=ghu,
        branch=branch,
        workflow=workflow_name,
        kind=label,
        eta_fallback=eta_fallback,
        baseline=0,
        source_name=zip_name,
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
        watch_run(bot, cfg, ghu, chat_id, message_id, build)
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
        kind, files = await asyncio.to_thread(collect_project, blob)
    except (zipfile.BadZipFile, ValueError) as exc:
        await safe_edit(
            bot, chat_id, message_id,
            f"❌ <b>Không nhận được file</b>\n• {html.escape(zip_name)}\n• {clean(exc)}",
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
        else "⚠️ Không lưu được vào danh sách (vẫn build được)"
    )
    base = (
        f"📥 <b>{html.escape(zip_name)}</b>\n"
        f"• 📦 Số file: {len(files)}\n"
        f"• 🧩 Project: <code>{html.escape(pending.project_line)}</code>\n"
        f"• 🏗 Loại build: <b>{label}</b>\n"
        f"• {saved_line}"
    )
    if ai is None:
        await safe_edit(
            bot, chat_id, message_id,
            base + "\n• 🧠 AI chưa cấu hình — bấm Build để chạy.",
            reply_markup=project_keyboard(pending, False),
        )
        return

    await safe_edit(
        bot, chat_id, message_id,
        base + "\n• 🧠 Đang đọc source...",
        reply_markup=EMPTY_KEYBOARD,
    )
    try:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
        data = await analyze_project(cfg, ai, pending)
    except AIError as exc:
        log.warning("analysis failed for %s: %s", zip_name, exc)
        await safe_edit(
            bot, chat_id, message_id,
            base + f"\n• ⚠️ AI không đọc được: {clean(exc)}\n• 🚀 Bấm Build để chạy luôn.",
            reply_markup=project_keyboard(pending, True),
        )
        return
    pending.analysis = data
    await save_pending_async(pending)
    await safe_edit(
        bot, chat_id, message_id,
        render_analysis(pending, data),
        reply_markup=project_keyboard(pending, True),
    )


HELP_TEXT = (
    "📖 <b>Hướng dẫn nhanh</b>\n\n"
    "<b>1. Build từ file .zip</b>\n"
    "• 📁 Bấm 📎 → chọn file <b>.zip</b> → gửi.\n"
    "• 🧠 AI đọc source, báo tóm tắt.\n"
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
    "<b>Lưu ý</b>\n"
    "• 🍏 IPA/TIPA chưa ký — cần tự ký (TrollStore/Sideloadly/AltStore).\n"
    "• 🤖 APK bản debug — cài trực tiếp Android.\n"
    "• 🖥 EXE build trên Windows — chạy trực tiếp.\n"
    f"• 📁 File .zip tối đa {ZIP_DOWNLOAD_CAP // 1048576} MB.\n"
)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 <b>Chào bạn! Gửi file .zip để build app.</b>\n\n"
        "<b>Các bước:</b>\n"
        "• 📁 Bấm 📎 gửi file <b>.zip</b> (Xcode, Android hoặc Windows).\n"
        "• 🧠 AI đọc source và báo tóm tắt.\n"
        "• ✏️ Bấm «Chỉnh sửa source» nếu muốn sửa (không bắt buộc).\n"
        "• 🚀 Bấm «Build IPA» / «Build TIPA» / «Build APK» / «Build EXE».\n"
        "• 📦 Bot báo tiến độ rồi gửi file hoàn thành về chat.\n\n"
        "<b>Tiện ích:</b>\n"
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


@router.message(Command("build"))
async def cmd_build(
    message: Message, command: CommandObject, cfg: Config, gh: GitHub, bot: Bot
) -> None:
    branch = (command.args or "").strip()[:100] or cfg.branch
    await start_build(bot, cfg, gh, message.chat.id, branch)


@router.message(F.text == BTN_BUILD)
async def on_build_button(message: Message, cfg: Config, gh: GitHub, bot: Bot) -> None:
    await start_build(bot, cfg, gh, message.chat.id, cfg.branch)


@router.message(F.text == BTN_ZIP)
async def on_zip_button(message: Message) -> None:
    await message.answer(
        "📁 <b>Gửi file .zip</b>\n"
        "• 👆 Bấm 📎 → chọn file <b>.zip</b> → gửi.\n"
        "• 🍏 Xcode → <code>.ipa</code> / <code>.tipa</code>.\n"
        "• 🤖 Android → <code>.apk</code>.\n"
        "• 🖥 Windows → <code>.exe</code>.\n"
        "• 🧠 AI đọc source và báo tóm tắt trước khi build."
    )


@router.message(F.text == BTN_STATUS)
@router.message(Command("status"))
async def cmd_status(
    message: Message, cfg: Config, gh: GitHub, ghu: GitHub | None
) -> None:
    chat_id = message.chat.id
    tracked = LAST_RUNS.get(chat_id)

    async def newest(client: GitHub, branch: str | None) -> tuple[dict, GitHub] | None:
        run_id = await client.newest_run_id(branch)
        if not run_id:
            return None
        return await client.get_run(run_id), client

    async def one_run(client: GitHub, run_id: int) -> tuple[dict, GitHub]:
        return await client.get_run(run_id), client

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
        label = "📁 Từ file .zip" if client.repo == cfg.upload_repo else "🔨 Từ repo có sẵn"
        kind_hint = None
        source_hint = None
        if tracked is not None and int(tracked.get("run_id") or 0) == run_id_key:
            kind_hint = str(tracked.get("kind") or "") or None
            source_hint = str(tracked.get("source_name") or "") or None
        blocks.append(f"<b>{label}</b>\n{render_run(run, None, kind_hint, source_hint)}")
    await message.answer("\n\n".join(blocks))


@router.message(F.text == BTN_CANCEL)
@router.message(Command("cancel"))
async def cmd_cancel(message: Message, cfg: Config, gh: GitHub) -> None:
    chat_id = message.chat.id
    build = ACTIVE_BUILDS.get(chat_id)
    if build is None or not build.running():
        try:
            run_id = await gh.newest_run_id(cfg.branch)
            if not run_id:
                await message.answer("📭 Không có build nào để huỷ.")
                return
            run = await gh.get_run(run_id)
            if run.get("status") == "completed":
                await message.answer("📭 Không có build nào đang chạy để huỷ.")
                return
            await gh.cancel(run_id)
        except GitHubError as exc:
            await message.answer(f"❌ Không huỷ được: {clean(exc)}")
            return
        await message.answer(f"🛑 Đã gửi yêu cầu huỷ lần chạy #{run.get('run_number') or run_id}.")
        return

    build.cancelled = True
    run_id = build.run_id
    if run_id is None:
        try:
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
                        chunk = await asyncio.to_thread(fh.read, DOWNLOAD_CHUNK)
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
    zip_name = doc.file_name or "upload.zip"
    if not zip_name.lower().endswith(".zip"):
        await message.answer(
            "⚠️ <b>Chỉ nhận file .zip</b>\n• 🍏 Xcode / 🤖 Android / 🖥 Windows."
        )
        return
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
            "• 🧩 Đang giải nén và kiểm tra source...",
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
    cb: CallbackQuery, cfg: Config, bot: Bot, ghu: GitHub | None, ai: AI | None
) -> None:
    parts = (cb.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    sid = parts[2] if len(parts) > 2 else ""
    chat_id = cb.message.chat.id if cb.message is not None else cb.from_user.id
    pending = PENDING.get(chat_id)
    if pending is None or pending.sid != sid:
        loaded = await load_saved_async(chat_id, sid) if valid_pid(sid) else None
        if loaded is None:
            await cb.answer("Phiên này đã cũ — gửi lại file .zip nhé.", show_alert=True)
            return
        PENDING[chat_id] = loaded
        pending = loaded
    message_id = cb.message.message_id if cb.message is not None else None

    if action in ("build", "tipa"):
        if action == "tipa" and pending.kind != "ios":
            await cb.answer("TIPA chỉ dùng cho project iOS.", show_alert=True)
            return
        if ghu is None or not cfg.upload_repo:
            await cb.answer("Chưa cấu hình repo nhận file.", show_alert=True)
            return
        running = ACTIVE_BUILDS.get(chat_id)
        if running is not None and running.running():
            await cb.answer("Đang có build chạy rồi.", show_alert=True)
            return
        await cb.answer("Bắt đầu build TIPA..." if action == "tipa" else "Bắt đầu build...")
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
            tipa=action == "tipa",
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
        await cb.answer("Đang đọc lại source...")
        pending.awaiting_edit = False
        if message_id is not None:
            await safe_edit(
                bot, chat_id, message_id,
                "🧠 <b>Đang đọc lại source...</b>",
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
                "❌ <b>Đã huỷ project đang chờ</b>\n• Gửi .zip mới khi cần.",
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
        kind = "APK" if raw_kind == "android" else "EXE" if raw_kind == "windows" else "IPA/TIPA"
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
    pending = PENDING.get(message.chat.id)
    if pending is None or not pending.awaiting_edit:
        return
    if ai is None:
        await message.answer("⚠️ AI chưa được cấu hình.")
        return
    instruction = (message.text or "").strip()
    if not instruction:
        return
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


async def main() -> None:
    global REMOTE
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    load_dotenv()
    cfg = Config.from_env()
    log.info("owner-only mode, allowed user ids: %s", sorted(cfg.allowed_users))
    log.info(
        "lifetime=%.0fs grace=%.0fs data_repo=%s self_repo=%s@%s",
        cfg.bot_lifetime,
        cfg.shutdown_grace,
        cfg.data_repo or "-",
        cfg.self_repo or "-",
        cfg.self_ref,
    )

    async with aiohttp.ClientSession() as session:
        gh = GitHub(cfg.github_token, cfg.repo, session)
        try:
            repo = await gh.check()
        except GitHubError as exc:
            raise SystemExit(f"github access failed: {clean(exc)}") from exc
        log.info("repo %s reachable, default branch %s", cfg.repo, repo.get("default_branch"))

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
        ghu = GitHub(cfg.github_token, cfg.upload_repo, session) if cfg.upload_repo else None
        dp["ghu"] = ghu
        dp["http"] = session
        if cfg.data_repo:
            try:
                REMOTE = RemoteStore(
                    session, cfg.github_token, cfg.data_repo, cfg.data_branch
                )
            except RemoteStoreError as exc:
                log.warning("remote saved-project store disabled: %s", exc)
                REMOTE = None
            if REMOTE is not None:
                try:
                    pulled = await REMOTE.pull_projects(PROJECTS_ROOT)
                    log.info(
                        "remote saved projects synced: %d new/updated from %s@%s",
                        pulled, cfg.data_repo, cfg.data_branch,
                    )
                except (RemoteStoreError, aiohttp.ClientError, OSError) as exc:
                    log.warning("remote saved-project pull failed: %s", exc)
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
        dp["ai"] = ai
        if ai is None:
            log.info("AI disabled (AI_MODEL is empty)")
        else:
            log.info("AI model %s at %s", cfg.ai_model, cfg.ai_base_url)
            try:
                await ai.ping()
                log.info("AI endpoint reachable")
            except (AIError, aiohttp.ClientError) as exc:
                log.warning("AI endpoint not ready: %s", exc)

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
                BotCommand(command="build", description="Build repo có sẵn (gõ /build [nhánh])"),
                BotCommand(command="status", description="Xem trạng thái lần build mới nhất"),
                BotCommand(command="projects", description="Danh sách dự án nguồn đã lưu / dọn dự án"),
                BotCommand(command="cancel", description="Huỷ lần build đang chạy"),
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

        log.info("polling")
        polling_task = asyncio.create_task(dp.start_polling(bot))
        if cfg.bot_lifetime > 0:
            done, _ = await asyncio.wait({polling_task}, timeout=cfg.bot_lifetime)
            if not done:
                log.info("bot lifetime %.0fs reached", cfg.bot_lifetime)
                await _wait_active_builds()
                await dp.stop_polling()
                try:
                    await asyncio.wait_for(polling_task, timeout=60)
                except asyncio.TimeoutError:
                    log.warning("polling task did not stop within 60s")
            else:
                await polling_task
        else:
            await polling_task

        if cfg.bot_lifetime > 0 and cfg.self_repo:
            log.info(
                "dispatching next run %s/%s@%s",
                cfg.self_repo, cfg.self_workflow, cfg.self_ref,
            )
            try:
                await dispatch_workflow(
                    session,
                    cfg.github_token,
                    cfg.self_repo,
                    cfg.self_workflow,
                    cfg.self_ref,
                )
            except RemoteStoreError as exc:
                log.error("self-dispatch failed: %s", exc)
                raise SystemExit(1) from exc
            log.info("next run dispatched")


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
