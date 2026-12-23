#!/usr/bin/env python3
"""
Standalone backup & verification tool for Google Antigravity (2.x / G3).
Verified against: Antigravity v2.43.0 (December 2026, Windows).

Required Notice: Copyright (c) 2026 Sizar-Dev (https://github.com/Sizar-Dev)
Licensed under the PolyForm Noncommercial License 1.0.0.

Uses only Python standard library modules (no pip installs required).

Key capabilities:
  - Modern dark-mode GUI with large readable text (tkinter) when launched
    directly, plus a clean color-coded CLI mode for automation/flags.
  - Strict closed-process check gate: detects Antigravity.exe, language_server.exe,
    and agy processes (with PIDs & executable paths) and asks you to close them
    before taking a backup (Retry / Force hot backup / Quit).
  - SQLite Online Backup API (sqlite3.Connection.backup): snapshots every .db file
    cleanly (WAL merged into a single consistent file) and runs PRAGMA quick_check.
  - Backs up ALL discovered Antigravity conversation stores on the PC:
      1. Main profile:      %USERPROFILE%\\.gemini\\antigravity\\ (+ config/projects/, config/, ~/.agents/skills/)
      2. Legacy IDE silo:   %USERPROFILE%\\.gemini\\antigravity-ide\\ (if present, unless --skip-ide)
      3. Multigravity:      %USERPROFILE%\\AntigravityProfiles\\*\\ (every non-empty profile, if present)
      4. Reference files:   non-auth state files + Multigravity Desktop shortcuts (if present)
  - Excludes volatile caches, locks, binaries, AND auth credentials
    (oauth_creds.json, google_accounts.json, Cookies, Network/, credential-user-scope).
  - Writes manifest.json and RESTORE_GUIDE.md inside every backup snapshot so a future
    Antigravity session or user handed that folder can safely restore/merge after a PC format.
  - Atomic staging (.partial -> final folder) and safe rotation (only after full pass).
  - Portable across any Windows PC with Python 3 (no hardcoded usernames or drive letters).
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Callable

SCRIPT_VERSION = "3.1.0"
VERIFIED_AG_VERSION = "2.43.0"
SQLITE_HEADER = b"SQLite format 3\x00"
BACKUP_NAME_RE = re.compile(r"^backup-\d{8}-\d{6}$")

AG_SUBDIRS = [
    "annotations",
    "chapter_titles",
    "brain",
    "media_cas",
    "voice_chats",
    "sidecar_data",
    "plugin_data",
    "knowledge",
    "scratch",
    "mcp",
]

AG_IDE_SUBDIRS = [
    "conversations",
    "brain",
    "html_artifacts",
    "implicit",
]

CONFIG_FILES_NON_SECRET = [
    "hooks.json",
    "remote_plugin_sync_state.json",
]
CONFIG_FILES_MAY_HAVE_SECRETS = [
    "config.json",
    "mcp_config.json",
]
CONFIG_SUBDIRS = [
    "projects",
    "plugins",
    "sidecars",
]

SKIP_DIR_NAMES = {"node_modules", "__pycache__"}
SKIP_SUFFIXES = (".lock", ".db-wal", ".db-shm", ".db-journal")

ProgressCallback = Callable[[str, float], None]
LogCallback = Callable[[str, str], None]

# ANSI color helpers (CLI mode)
_USE_COLOR = False
C_RESET = ""
C_BOLD = ""
C_CYAN = ""
C_GREEN = ""
C_YELLOW = ""
C_RED = ""
C_DIM = ""


def _enable_windows_console_polish() -> None:
    """Enable UTF-8, ANSI colors, and a larger readable font on classic conhost.exe."""
    global _USE_COLOR, C_RESET, C_BOLD, C_CYAN, C_GREEN, C_YELLOW, C_RED, C_DIM
    is_tty = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    if not is_tty:
        return

    ansi_ok = os.name != "nt"
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h_out = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            if h_out and h_out != -1:
                mode = ctypes.c_uint32()
                if k32.GetConsoleMode(h_out, ctypes.byref(mode)):
                    if k32.SetConsoleMode(h_out, mode.value | 0x0004):  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                        ansi_ok = True

                # Bump console font size to 20px Consolas in classic conhost (ignored by Windows Terminal)
                if not os.environ.get("WT_SESSION"):
                    class COORD(ctypes.Structure):
                        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

                    class CONSOLE_FONT_INFOEX(ctypes.Structure):
                        _fields_ = [
                            ("cbSize", ctypes.c_ulong),
                            ("nFont", ctypes.c_ulong),
                            ("dwFontSize", COORD),
                            ("FontFamily", ctypes.c_uint),
                            ("FontWeight", ctypes.c_uint),
                            ("FaceName", ctypes.c_wchar * 32),
                        ]

                    font = CONSOLE_FONT_INFOEX()
                    font.cbSize = ctypes.sizeof(CONSOLE_FONT_INFOEX)
                    if k32.GetCurrentConsoleFontEx(h_out, False, ctypes.byref(font)):
                        if font.dwFontSize.Y < 20:
                            font.dwFontSize.X = 0
                            font.dwFontSize.Y = 20
                            font.FontWeight = 400
                            font.FaceName = "Consolas"
                            k32.SetCurrentConsoleFontEx(h_out, False, ctypes.byref(font))
        except Exception:
            pass

    if ansi_ok:
        _USE_COLOR = True
        C_RESET = "\033[0m"
        C_BOLD = "\033[1m"
        C_CYAN = "\033[96m"
        C_GREEN = "\033[92m"
        C_YELLOW = "\033[93m"
        C_RED = "\033[91m"
        C_DIM = "\033[90m"


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def now_local_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def now_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


class Logger:
    def __init__(
        self,
        log_path: Path | None = None,
        callback: LogCallback | None = None,
        print_stdout: bool = True,
    ) -> None:
        self.log_path = log_path
        self.callback = callback
        self.print_stdout = print_stdout
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, msg: str, level: str = "INFO") -> None:
        plain_line = f"[{now_local_str()}] [{level}] {msg}"
        if self.print_stdout and sys.stdout is not None:
            if _USE_COLOR:
                color = {
                    "INFO": C_CYAN,
                    "OK": C_GREEN,
                    "WARN": C_YELLOW,
                    "ERROR": C_RED,
                }.get(level, "")
                print(f"{C_DIM}[{now_local_str()}]{C_RESET} {color}[{level}]{C_RESET} {msg}", flush=True)
            else:
                print(plain_line, flush=True)
        if self.callback is not None:
            try:
                self.callback(plain_line, level)
            except Exception:
                pass
        if self.log_path is not None:
            try:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(plain_line + "\n")
            except OSError:
                pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_sqlite_file(path: Path) -> bool:
    try:
        if path.stat().st_size < 100:
            return False
        with path.open("rb") as fh:
            return fh.read(16) == SQLITE_HEADER
    except OSError:
        return False


def is_drive_root(path: Path) -> bool:
    resolved = path.resolve()
    return resolved == resolved.parent


def is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def get_desktop_shortcuts_dir(user_profile: Path) -> Path | None:
    """Locate 'Desktop/Antigravity Profiles', supporting OneDrive Desktop redirection."""
    candidates: list[Path] = [user_profile / "Desktop" / "Antigravity Profiles"]
    for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od = os.environ.get(env_key)
        if od:
            candidates.append(Path(od) / "Desktop" / "Antigravity Profiles")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def get_running_antigravity_processes() -> list[dict[str, Any]]:
    """Return list of running Antigravity / language_server / agy processes with PID and path."""
    procs: list[dict[str, Any]] = []
    if os.name == "nt":
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { "
            "$_.Name -match '^(Antigravity|language_server|agy)' -or "
            "$_.Name -match 'antigravity|language_server' -or "
            "($_.ExecutablePath -and $_.ExecutablePath -match 'Programs\\\\antigravity|\\\\\\.gemini\\\\antigravity\\\\bin') "
            "} | Select-Object ProcessId, Name, ExecutablePath | ConvertTo-Json -Compress"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=creationflags,
            ).strip()
            if out:
                parsed = json.loads(out)
                items = parsed if isinstance(parsed, list) else [parsed]
                for it in items:
                    procs.append(
                        {
                            "pid": it.get("ProcessId"),
                            "name": it.get("Name") or "unknown",
                            "path": it.get("ExecutablePath") or "",
                        }
                    )
                return sorted(procs, key=lambda x: (str(x["name"]).lower(), int(x["pid"] or 0)))
        except Exception:
            pass

        # Fallback: tasklist
        try:
            out = subprocess.check_output(
                ["tasklist", "/FO", "CSV", "/NH"],
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=creationflags,
            )
            for line in out.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2:
                    pname = parts[0].strip('"')
                    pid_s = parts[1].strip('"')
                    low = pname.lower()
                    if any(tok in low for tok in ("antigravity", "language_server")) or low == "agy.exe":
                        procs.append(
                            {
                                "pid": int(pid_s) if pid_s.isdigit() else pid_s,
                                "name": pname,
                                "path": "",
                            }
                        )
        except Exception:
            pass
        return sorted(procs, key=lambda x: (str(x["name"]).lower(), str(x["pid"])))

    # POSIX fallback
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,comm"], stderr=subprocess.DEVNULL, text=True, timeout=10)
        for line in out.splitlines()[1:]:
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                pid_s, pname = parts
                low = pname.lower()
                if any(tok in low for tok in ("antigravity", "language_server")) or low == "agy":
                    procs.append({"pid": int(pid_s) if pid_s.isdigit() else pid_s, "name": pname, "path": ""})
    except Exception:
        pass
    return procs


def format_running_processes(procs: list[dict[str, Any]]) -> str:
    grouped: dict[str, list[str]] = {}
    sample_paths: dict[str, str] = {}
    for p in procs:
        name = str(p.get("name") or "unknown")
        pid = str(p.get("pid") or "?")
        grouped.setdefault(name, []).append(pid)
        if p.get("path") and name not in sample_paths:
            sample_paths[name] = str(p["path"])
    lines = []
    for name in sorted(grouped):
        pids = grouped[name]
        pid_preview = ", ".join(pids[:12]) + (f" ... (+{len(pids)-12})" if len(pids) > 12 else "")
        line = f"  - {name} ({len(pids)} process{'es' if len(pids) != 1 else ''}) | PIDs: {pid_preview}"
        if name in sample_paths:
            line += f"\n      Path: {sample_paths[name]}"
        lines.append(line)
    return "\n".join(lines)


def wait_until_closed_gate(require_closed: bool, allow_running: bool) -> tuple[bool, bool, list[dict[str, Any]]]:
    """
    Ensure Antigravity is closed before starting the backup.
    Returns (should_continue, app_was_running, running_procs).
    """
    while True:
        procs = get_running_antigravity_processes()
        if not procs:
            print(f"{C_GREEN}[OK]{C_RESET} Antigravity is completely closed. Safe offline snapshot enabled.")
            return True, False, []

        print(f"\n{C_RED}" + "!" * 72 + f"{C_RESET}")
        print(f"{C_BOLD}{C_RED}STOP: Antigravity is STILL RUNNING! Please close it before backing up:{C_RESET}")
        print(format_running_processes(procs))
        print("\nHow to close cleanly:")
        print("  1. Close all Antigravity / Multigravity windows (File -> Exit).")
        print("  2. Check the Windows System Tray (near the clock) and exit Antigravity.")
        print("  3. If any process stays listed above, open Task Manager (Ctrl+Shift+Esc)")
        print("     and End Task on the exact process name(s) / PID(s) shown above.")
        print(f"{C_RED}" + "!" * 72 + f"{C_RESET}")

        if allow_running:
            print(f"{C_YELLOW}[NOTE]{C_RESET} --allow-running specified: proceeding with SQLite Online Backup API (hot snapshot).")
            return True, True, procs

        if require_closed:
            print(f"{C_RED}[ABORT]{C_RESET} --require-closed specified and Antigravity is still running. Nothing was written.")
            return False, True, procs

        try:
            choice = input(
                "\nChoose: [R] Re-check after closing  |  [F] Force hot backup anyway  |  [Q] Quit [R]: "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False, True, procs

        if choice in ("", "r", "retry"):
            continue
        if choice in ("f", "force"):
            confirm = input("Type YES to confirm hot backup while Antigravity is running: ").strip()
            if confirm.upper() == "YES":
                print(f"{C_YELLOW}[WARN]{C_RESET} Proceeding with hot backup (SQLite Online Backup API protects .db files).")
                return True, True, procs
            continue
        if choice in ("q", "quit", "exit"):
            print("[CANCELLED] Backup cancelled by user. Nothing was written.")
            return False, True, procs
        print("Invalid choice. Enter R, F, or Q.")


def detect_antigravity_version() -> str:
    if os.name != "nt":
        return "unknown"
    candidates: list[Path] = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity" / "Antigravity.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Antigravity" / "Antigravity.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Antigravity" / "Antigravity.exe",
    ]
    which_ag = shutil.which("antigravity")
    if which_ag:
        wp = Path(which_ag)
        if wp.suffix.lower() == ".exe":
            candidates.append(wp)
        else:
            candidates.append(wp.parent.parent / "Antigravity.exe")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    seen: set[str] = set()
    for exe in candidates:
        key = str(exe).lower()
        if not key or key in seen or not exe.is_file():
            continue
        seen.add(key)
        try:
            ver = _win_file_version(exe)
            if ver:
                return ver
        except Exception:
            pass
        try:
            escaped = str(exe).replace("'", "''")
            cmd = f"(Get-Item -LiteralPath '{escaped}').VersionInfo.FileVersion"
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", cmd],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
                creationflags=creationflags,
            ).strip()
            if out:
                return out
        except Exception:
            pass
    return "unknown"


def _win_file_version(exe_path: Path) -> str | None:
    size = ctypes.windll.version.GetFileVersionInfoSizeW(str(exe_path), None)
    if not size:
        return None
    buf = ctypes.create_string_buffer(size)
    if not ctypes.windll.version.GetFileVersionInfoW(str(exe_path), 0, size, buf):
        return None
    lptr = ctypes.c_void_p()
    lsize = ctypes.c_uint()
    if not ctypes.windll.version.VerQueryValueW(buf, "\\", ctypes.byref(lptr), ctypes.byref(lsize)):
        return None

    class VS_FIXEDFILEINFO(ctypes.Structure):
        _fields_ = [
            ("dwSignature", ctypes.c_uint32),
            ("dwStrucVersion", ctypes.c_uint32),
            ("dwFileVersionMS", ctypes.c_uint32),
            ("dwFileVersionLS", ctypes.c_uint32),
            ("dwProductVersionMS", ctypes.c_uint32),
            ("dwProductVersionLS", ctypes.c_uint32),
            ("dwFileFlagsMask", ctypes.c_uint32),
            ("dwFileFlags", ctypes.c_uint32),
            ("dwFileOS", ctypes.c_uint32),
            ("dwFileType", ctypes.c_uint32),
            ("dwFileSubtype", ctypes.c_uint32),
            ("dwFileDateMS", ctypes.c_uint32),
            ("dwFileDateLS", ctypes.c_uint32),
        ]

    info = ctypes.cast(lptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    if info.dwSignature != 0xFEEF04BD:
        return None
    major = info.dwFileVersionMS >> 16
    minor = info.dwFileVersionMS & 0xFFFF
    build = info.dwFileVersionLS >> 16
    rev = info.dwFileVersionLS & 0xFFFF
    return f"{major}.{minor}.{build}.{rev}" if rev else f"{major}.{minor}.{build}"


def discover_multigravity_profiles(user_profile: Path) -> tuple[list[Path], list[Path]]:
    """
    Returns (active_profile_dirs, empty_profile_dirs) inside %USERPROFILE%\\AntigravityProfiles\\.
    An active profile has a .gemini\\antigravity directory with conversations or summaries DB.
    """
    prof_root = user_profile / "AntigravityProfiles"
    active: list[Path] = []
    empty: list[Path] = []
    if not prof_root.is_dir():
        return active, empty
    for p in sorted(prof_root.iterdir()):
        if not p.is_dir():
            continue
        ag = p / ".gemini" / "antigravity"
        has_db = (ag / "conversation_summaries.db").is_file()
        has_conv = (ag / "conversations").is_dir() and any((ag / "conversations").glob("*.db"))
        if has_db or has_conv:
            active.append(p)
        else:
            empty.append(p)
    return active, empty


def sqlite_backup_file(
    src: Path,
    dst: Path,
    logger: Logger,
    run_quick_check: bool = True,
) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        "source": str(src),
        "method": "sqlite_backup_api",
        "ok": False,
        "quick_check": None,
        "size_bytes": 0,
        "sha256": None,
    }
    if not is_sqlite_file(src):
        shutil.copy2(src, dst)
        result["method"] = "raw_copy_non_sqlite"
        result["ok"] = True
        result["size_bytes"] = dst.stat().st_size
        result["sha256"] = sha256_file(dst)
        return result

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        if dst.exists():
            dst.unlink()
        src_uri = src.resolve().as_uri() + "?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(str(dst), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        if run_quick_check:
            qc_rows = dst_conn.execute("PRAGMA quick_check").fetchall()
            qc_vals = [str(r[0]) for r in qc_rows]
            qc_ok = qc_vals == ["ok"]
            result["quick_check"] = "ok" if qc_ok else "; ".join(qc_vals[:5])
            result["ok"] = qc_ok
        else:
            result["quick_check"] = "skipped"
            result["ok"] = True
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        result["size_bytes"] = dst.stat().st_size
        result["sha256"] = sha256_file(dst)
        if not result["ok"]:
            logger.log(f"SQLite quick_check FAILED for {src}: {result['quick_check']}", "ERROR")
        return result
    except Exception as exc:
        logger.log(
            f"SQLite backup API failed for {src.name} ({exc}); falling back to raw copy (+WAL/SHM).",
            "WARN",
        )
        for conn in (dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            shutil.copy2(src, dst)
            copied_sidecars = []
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(src) + suffix)
                if sidecar.is_file():
                    shutil.copy2(sidecar, Path(str(dst) + suffix))
                    copied_sidecars.append(suffix)
            result["method"] = "raw_copy_fallback"
            result["fallback_sidecars"] = copied_sidecars
            result["fallback_error"] = str(exc)
            result["size_bytes"] = dst.stat().st_size
            result["sha256"] = sha256_file(dst)
            result["ok"] = True
            return result
        except Exception as exc2:
            logger.log(f"Raw copy fallback FAILED for {src.name}: {exc2}", "ERROR")
            result["method"] = "failed"
            result["error"] = f"{exc} | fallback: {exc2}"
            result["ok"] = False
            return result


def copy_tree_filtered(
    src_root: Path,
    dst_root: Path,
    logger: Logger,
    stats: dict[str, int],
    errors: list[str],
    skip_dirs: set[str] | None = None,
    skip_suffixes: tuple[str, ...] = (),
    sqlite_backup: bool = False,
    run_quick_check: bool = True,
    db_records: list[dict[str, Any]] | None = None,
    rel_prefix: str = "",
) -> None:
    if not src_root.is_dir():
        return
    dst_root.mkdir(parents=True, exist_ok=True)
    skip_dirs = skip_dirs or set()

    for root, dirs, files in os.walk(src_root):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        cur = Path(root)
        rel = cur.relative_to(src_root)
        target_dir = dst_root / rel
        target_dir.mkdir(parents=True, exist_ok=True)

        for fname in sorted(files):
            low = fname.lower()
            if skip_suffixes and low.endswith(skip_suffixes):
                stats["skipped"] += 1
                continue
            src_file = cur / fname
            dst_file = target_dir / fname
            try:
                if sqlite_backup and low.endswith(".db"):
                    rec = sqlite_backup_file(src_file, dst_file, logger, run_quick_check=run_quick_check)
                    rel_path = (Path(rel_prefix) / rel / fname).as_posix()
                    rec["backup_relpath"] = rel_path
                    if db_records is not None:
                        db_records.append(rec)
                    if not rec["ok"]:
                        errors.append(f"SQLite verification failed: {rel_path}")
                    stats["files"] += 1
                    stats["bytes"] += dst_file.stat().st_size if dst_file.exists() else 0
                else:
                    shutil.copy2(src_file, dst_file)
                    stats["files"] += 1
                    stats["bytes"] += dst_file.stat().st_size
            except Exception as exc:
                msg = f"Failed to copy {src_file}: {exc}"
                logger.log(msg, "ERROR")
                errors.append(msg)


def dir_size_and_count(
    path: Path,
    skip_dirs: set[str] | None = None,
    skip_suffixes: tuple[str, ...] = (),
) -> tuple[int, int]:
    if not path.exists():
        return 0, 0
    if path.is_file():
        return 1, path.stat().st_size
    skip_dirs = skip_dirs or set()
    count = 0
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            if skip_suffixes and fname.lower().endswith(skip_suffixes):
                continue
            try:
                total += (Path(root) / fname).stat().st_size
                count += 1
            except OSError:
                pass
    return count, total


def load_projects_map(config_projects_dir: Path) -> dict[str, dict[str, Any]]:
    projects: dict[str, dict[str, Any]] = {}
    if not config_projects_dir.is_dir():
        return projects
    for pfile in sorted(config_projects_dir.glob("*.json")):
        try:
            data = json.loads(pfile.read_text(encoding="utf-8", errors="replace"))
            pid = data.get("id") or pfile.stem
            uris = []
            res = data.get("projectResources")
            if isinstance(res, dict):
                for item in res.get("resources") or []:
                    if isinstance(item, dict) and item.get("folderUri"):
                        uris.append(item["folderUri"])
            projects[pid] = {
                "file": pfile.name,
                "name": data.get("name", ""),
                "folder_uris": uris,
                "is_workspace_only": data.get("isWorkspaceOnly"),
            }
        except Exception:
            projects[pfile.stem] = {"file": pfile.name, "error": "failed_to_parse"}
    return projects


def build_conversation_inventory(
    ag_backup_dir: Path,
    projects: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    inv: dict[str, Any] = {
        "total_summary_rows": 0,
        "root_conversations_count": 0,
        "conversation_db_files_count": 0,
        "root_dbs_missing": [],
        "root_missing_from_agyhub_proto": [],
        "root_conversations": [],
        "conversation_summaries_columns": [],
    }
    conv_dir = ag_backup_dir / "conversations"
    db_stems = {p.stem for p in conv_dir.glob("*.db")} if conv_dir.is_dir() else set()
    inv["conversation_db_files_count"] = len(db_stems)

    brain_dir = ag_backup_dir / "brain"
    brain_names = {p.name for p in brain_dir.iterdir() if p.is_dir()} if brain_dir.is_dir() else set()

    ann_dir = ag_backup_dir / "annotations"
    ann_stems = {p.stem for p in ann_dir.glob("*.pbtxt")} if ann_dir.is_dir() else set()

    proto_bytes = b""
    proto_path = ag_backup_dir / "agyhub_summaries_proto.pb"
    if proto_path.is_file():
        proto_bytes = proto_path.read_bytes()

    sdb = ag_backup_dir / "conversation_summaries.db"
    if not sdb.is_file() or not is_sqlite_file(sdb):
        inv["error"] = "conversation_summaries.db missing or not valid SQLite"
        return inv

    conn = sqlite3.connect(sdb.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)")]
        inv["conversation_summaries_columns"] = cols
        inv["total_summary_rows"] = conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]

        has_group_id = "group_id" in cols
        select_cols = (
            "conversation_id, title, step_count, last_modified_time, "
            "workspace_uris, status, project_id, parent_conversation_id"
            + (", group_id" if has_group_id else ", ''")
        )
        rows = conn.execute(
            f"SELECT {select_cols} FROM conversation_summaries "
            "WHERE parent_conversation_id = '' OR parent_conversation_id IS NULL "
            "ORDER BY last_modified_time DESC"
        ).fetchall()

        inv["root_conversations_count"] = len(rows)
        for row in rows:
            cid, title, steps, lmt, ws_uris, status, pid, _parent, gid = row
            has_db = cid in db_stems
            has_brain = cid in brain_names
            has_ann = cid in ann_stems
            in_proto = cid.encode("utf-8") in proto_bytes if proto_bytes else False
            if not has_db:
                inv["root_dbs_missing"].append(cid)
            if proto_bytes and not in_proto:
                inv["root_missing_from_agyhub_proto"].append(cid)
            proj_info = projects.get(pid, {})
            inv["root_conversations"].append(
                {
                    "conversation_id": cid,
                    "title": title,
                    "step_count": steps,
                    "last_modified_time": lmt,
                    "project_id": pid,
                    "project_name": proj_info.get("name", ""),
                    "group_id": gid,
                    "workspace_uris": ws_uris,
                    "status": status,
                    "has_db": has_db,
                    "has_brain": has_brain,
                    "has_annotation": has_ann,
                    "in_agyhub_proto": in_proto,
                }
            )
    finally:
        conn.close()
    return inv


def backup_gemini_home(
    gemini_src: Path,
    dst_root: Path,
    rel_base: str,
    label: str,
    logger: Logger,
    global_stats: dict[str, int],
    errors: list[str],
    db_records: list[dict[str, Any]],
    sha256_checks: dict[str, str],
    skip_config_secrets: bool,
    run_qc: bool,
    include_ide: bool = False,
    appdata_ag_dir: Path | None = None,
    skip_app_storage: bool = False,
) -> dict[str, Any]:
    """Back up one .gemini home (used for both the main profile and each Multigravity profile)."""
    local_stats = {"files": 0, "bytes": 0, "skipped": 0}
    ag_src = gemini_src / "antigravity"
    ag_dst = dst_root / "antigravity"
    ag_dst.mkdir(parents=True, exist_ok=True)
    ag_prefix = f"{rel_base}/antigravity" if rel_base else "antigravity"

    # conversations/*.db
    conv_src = ag_src / "conversations"
    if conv_src.is_dir():
        conv_db_files = sorted(conv_src.glob("*.db"))
        logger.log(f"[{label}] Backing up conversations/ ({len(conv_db_files)} SQLite .db files)...")
        copy_tree_filtered(
            conv_src,
            ag_dst / "conversations",
            logger,
            local_stats,
            errors,
            skip_dirs=SKIP_DIR_NAMES,
            skip_suffixes=SKIP_SUFFIXES,
            sqlite_backup=True,
            run_quick_check=run_qc,
            db_records=db_records,
            rel_prefix=f"{ag_prefix}/conversations",
        )

    # conversation_summaries.db
    sdb_src = ag_src / "conversation_summaries.db"
    if sdb_src.is_file():
        logger.log(f"[{label}] Backing up conversation_summaries.db...")
        rec = sqlite_backup_file(sdb_src, ag_dst / "conversation_summaries.db", logger, run_quick_check=run_qc)
        rel_p = f"{ag_prefix}/conversation_summaries.db"
        rec["backup_relpath"] = rel_p
        db_records.append(rec)
        if rec.get("sha256"):
            sha256_checks[rel_p] = rec["sha256"]
        if not rec["ok"]:
            errors.append(f"SQLite verification failed: {rel_p}")
        local_stats["files"] += 1
        local_stats["bytes"] += rec.get("size_bytes", 0)
    else:
        errors.append(f"[{label}] Missing conversation_summaries.db")
        logger.log(f"[{label}] ERROR: conversation_summaries.db not found!", "ERROR")

    # agyhub_summaries_proto.pb (+ any historical backups alongside it)
    for pb in sorted(ag_src.glob("agyhub_summaries_proto.pb*")):
        if pb.is_file():
            dst_pb = ag_dst / pb.name
            try:
                shutil.copy2(pb, dst_pb)
                local_stats["files"] += 1
                local_stats["bytes"] += dst_pb.stat().st_size
                sha256_checks[f"{ag_prefix}/{pb.name}"] = sha256_file(dst_pb)
            except Exception as exc:
                msg = f"[{label}] Failed to copy {pb.name}: {exc}"
                logger.log(msg, "ERROR")
                errors.append(msg)

    # Remaining antigravity subfolders
    for sub in AG_SUBDIRS:
        src_sub = ag_src / sub
        if src_sub.is_dir():
            copy_tree_filtered(
                src_sub,
                ag_dst / sub,
                logger,
                local_stats,
                errors,
                skip_dirs=SKIP_DIR_NAMES,
                skip_suffixes=SKIP_SUFFIXES,
            )

    # .gemini/config/ (projects/, plugins/, sidecars/, hooks.json, optional config.json/mcp_config.json)
    cfg_src = gemini_src / "config"
    cfg_dst = dst_root / "config"
    cfg_prefix = f"{rel_base}/config" if rel_base else "config"
    if cfg_src.is_dir():
        cfg_dst.mkdir(parents=True, exist_ok=True)
        for sub in CONFIG_SUBDIRS:
            src_sub = cfg_src / sub
            if src_sub.is_dir():
                copy_tree_filtered(
                    src_sub,
                    cfg_dst / sub,
                    logger,
                    local_stats,
                    errors,
                    skip_dirs=SKIP_DIR_NAMES,
                    skip_suffixes=SKIP_SUFFIXES,
                )
        files_to_copy = list(CONFIG_FILES_NON_SECRET)
        if not skip_config_secrets:
            files_to_copy.extend(CONFIG_FILES_MAY_HAVE_SECRETS)
        for fname in files_to_copy:
            fp = cfg_src / fname
            if fp.is_file():
                try:
                    dst_fp = cfg_dst / fname
                    shutil.copy2(fp, dst_fp)
                    local_stats["files"] += 1
                    local_stats["bytes"] += dst_fp.stat().st_size
                    sha256_checks[f"{cfg_prefix}/{fname}"] = sha256_file(dst_fp)
                except Exception as exc:
                    msg = f"[{label}] Failed to copy config/{fname}: {exc}"
                    logger.log(msg, "ERROR")
                    errors.append(msg)

    cfg_proj_dst = cfg_dst / "projects"
    if cfg_proj_dst.is_dir():
        for pfile in sorted(cfg_proj_dst.glob("*.json")):
            rel_p = f"{cfg_prefix}/projects/{pfile.name}"
            sha256_checks[rel_p] = sha256_file(pfile)

    # Legacy IDE silo (main profile only unless present)
    ide_src = gemini_src / "antigravity-ide"
    if include_ide and ide_src.is_dir():
        logger.log(f"[{label}] Backing up legacy antigravity-ide/ ...")
        ide_dst = dst_root / "antigravity-ide"
        ide_prefix = f"{rel_base}/antigravity-ide" if rel_base else "antigravity-ide"
        for sub in AG_IDE_SUBDIRS:
            src_sub = ide_src / sub
            if src_sub.is_dir():
                copy_tree_filtered(
                    src_sub,
                    ide_dst / sub,
                    logger,
                    local_stats,
                    errors,
                    skip_dirs=SKIP_DIR_NAMES,
                    skip_suffixes=SKIP_SUFFIXES,
                    sqlite_backup=(sub == "conversations"),
                    run_quick_check=run_qc,
                    db_records=db_records,
                    rel_prefix=f"{ide_prefix}/{sub}",
                )

    # Reference-only non-auth files
    ref_dst = dst_root / "reference"
    ref_dst.mkdir(parents=True, exist_ok=True)
    ref_sources: list[tuple[Path, str]] = [
        (ag_src / "antigravity_state.pbtxt", "antigravity_state.pbtxt"),
        (ag_src / "installation_id", "antigravity_installation_id"),
        (gemini_src / "installation_id", "gemini_installation_id"),
        (gemini_src / "projects.json", "gemini_projects.json"),
        (gemini_src / "settings.json", "gemini_settings.json"),
    ]
    if appdata_ag_dir and appdata_ag_dir.is_dir():
        ref_sources.append((appdata_ag_dir / "window_state.json", "window_state.json"))
        if not skip_app_storage:
            ref_sources.append((appdata_ag_dir / "app_storage.json", "app_storage.json"))
    for src_fp, out_name in ref_sources:
        if src_fp.is_file():
            try:
                dst_fp = ref_dst / out_name
                shutil.copy2(src_fp, dst_fp)
                local_stats["files"] += 1
                local_stats["bytes"] += dst_fp.stat().st_size
            except Exception as exc:
                logger.log(f"[{label}] Could not copy reference file {src_fp.name}: {exc}", "WARN")

    projects = load_projects_map(cfg_proj_dst)
    inventory = build_conversation_inventory(ag_dst, projects)
    if inventory.get("root_dbs_missing"):
        msg = f"[{label}] Root conversation DB(s) missing in backup: {inventory['root_dbs_missing']}"
        logger.log(msg, "ERROR")
        errors.append(msg)

    global_stats["files"] += local_stats["files"]
    global_stats["bytes"] += local_stats["bytes"]
    global_stats["skipped"] += local_stats["skipped"]

    return {
        "label": label,
        "source_gemini": str(gemini_src),
        "backup_relpath": rel_base or ".",
        "files": local_stats["files"],
        "bytes": local_stats["bytes"],
        "projects": projects,
        "inventory": inventory,
    }


def build_restore_guide(manifest: dict[str, Any]) -> str:
    ver = manifest.get("antigravity_version", "unknown")
    created = manifest.get("created_at", "")
    user_profile = manifest.get("original_userprofile", "")
    app_running = manifest.get("app_was_running", False)
    total_mb = round(manifest.get("total_bytes", 0) / (1024 * 1024), 2)
    main_inv = manifest.get("inventory", {})
    root_count = main_inv.get("root_conversations_count", 0)
    db_count = main_inv.get("conversation_db_files_count", 0)

    running_note = (
        "> **WARNING:** This backup was taken while Antigravity was **running**. "
        "All SQLite `.db` files were snapshotted via SQLite Online Backup API and checked with `PRAGMA quick_check`, "
        "but double-check `agyhub_summaries_proto.pb` and `annotations/` if anything looks slightly behind.\n"
        if app_running
        else "> This backup was taken with Antigravity **completely closed** (clean offline snapshot).\n"
    )

    proj_lines = []
    for pid, info in sorted(manifest.get("projects", {}).items()):
        if isinstance(info, dict):
            uris = ", ".join(info.get("folder_uris") or []) or "(no folderUri)"
            proj_lines.append(f"| `{pid}` | `{info.get('name', '')}` | `{uris}` |")
    proj_table = "\n".join(proj_lines) if proj_lines else "| (none) | | |"

    convo_lines = []
    for c in main_inv.get("root_conversations", []):
        title = str(c.get("title", "")).replace("|", "\\|")
        convo_lines.append(
            f"| `{c['conversation_id']}` | {title} | {c['step_count']} | `{c.get('project_name','')}` | {c['last_modified_time']} |"
        )
    convo_table = "\n".join(convo_lines) if convo_lines else "| (none) | | | | |"

    profile_rows = []
    for prof in manifest.get("multigravity_profiles", []):
        pinv = prof.get("inventory", {})
        titles = ", ".join(
            (c.get("title") or "(untitled)").replace("|", "\\|")
            for c in pinv.get("root_conversations", [])
        )
        profile_rows.append(
            f"| `profiles/{prof['label']}/` | `{prof['source_gemini']}` | "
            f"{pinv.get('root_conversations_count', 0)} | {pinv.get('conversation_db_files_count', 0)} | "
            f"{prof.get('bytes', 0) / (1024*1024):.1f} MB | {titles} |"
        )
    profiles_section = ""
    if profile_rows:
        profiles_section = (
            "\n## Multigravity Profiles Backed Up\n"
            "| Backup Subfolder | Original `.gemini` Path | Roots | `.db` Files | Size | Root Titles |\n"
            "|---|---|---|---|---|---|\n"
            + "\n".join(profile_rows)
            + "\n\n**How to restore Multigravity profiles:** For each `profiles/<name>/`, close all Antigravity/Multigravity windows, "
            "create the fresh profile folder `%USERPROFILE%\\AntigravityProfiles\\<name>\\.gemini\\`, copy `antigravity\\` and `config\\` "
            "(especially `config\\projects\\*.json`) into it, and recreate/restore its launcher shortcut (saved in `reference/multigravity_shortcuts/`).\n"
        )

    return f"""# Antigravity Restore & Re-Injection Guide

> **For the future Antigravity agent / user — READ FIRST!**
> - This backup was built for **Antigravity v{VERIFIED_AG_VERSION} (G3 storage layout, December 2026)**.
> - **Version-change rule (MANDATORY):** If the newly installed Antigravity version is **newer than `{VERIFIED_AG_VERSION}`** (or the folder layout looks different), **STOP before writing anything**: detect the installed version, scan `%USERPROFILE%`, `%APPDATA%`, and `%LOCALAPPDATA%`, and check `https://antigravity.google/api/releases.json` + `/docs/changelog.md` to confirm whether any storage paths or SQLite schemas changed.
> - Antigravity local conversations are **NOT cloud-synced** — this backup is the source of truth.

## Snapshot Summary
- **Created:** `{created}`
- **Source Antigravity Version:** `{ver}`
- **Original `USERPROFILE`:** `{user_profile}`
- **Total Backup Size:** `{total_mb} MB`
- **Main Profile:** `{root_count}` root conversations · `{db_count}` `.db` files (root + child)
- **Multigravity Profiles:** `{len(manifest.get('multigravity_profiles', []))}` active profile(s) backed up
{running_note}
## Folder Contents
| Path | Restores To | Notes |
|---|---|---|
| `antigravity/` | `%USERPROFILE%\\.gemini\\antigravity\\` | Main profile: `conversations\\*.db`, `conversation_summaries.db`, `agyhub_summaries_proto.pb*`, `annotations\\`, `chapter_titles\\`, `brain\\`, `media_cas\\`, `voice_chats\\`, `sidecar_data\\`, `plugin_data\\`, `knowledge\\`, `scratch\\`, `mcp\\` |
| `config/projects/` | `%USERPROFILE%\\.gemini\\config\\projects\\` | **Critical:** maps `project_id` UUIDs to workspace folder URIs so conversations keep their project groups. |
| `config/` (other) | `%USERPROFILE%\\.gemini\\config\\` | Plugins, sidecars, `hooks.json`, `remote_plugin_sync_state.json`, and (unless skipped) `config.json` / `mcp_config.json`. Keep private! |
| `agents_skills/` | `%USERPROFILE%\\.agents\\skills\\` | Custom user skills (`v2.36+`). |
| `antigravity-ide/` | `%USERPROFILE%\\.gemini\\antigravity-ide\\` | Legacy VS Code-fork IDE silo (if backed up). |
| `profiles/<name>/` | `%USERPROFILE%\\AntigravityProfiles\\<name>\\.gemini\\` | Isolated Multigravity profiles (each has its own `antigravity/`, `config/`, `reference/`). |
| `reference/` | **Do NOT blindly overwrite** | Reference files only (`antigravity_state.pbtxt`, `installation_id`, `gemini_installation_id`, `gemini_projects.json`, `gemini_settings.json`, `app_storage.json`, `window_state.json`, `multigravity_shortcuts/`). Auth credentials (`oauth_creds.json`, `google_accounts.json`, Cookies, Network) are **never** copied. |

## Critical Safety Rules
1. **Close Antigravity & Multigravity completely BEFORE modifying any file.** Verify zero `Antigravity.exe`, `language_server*.exe`, or `agy.exe` processes remain (`tasklist`).
2. **Rollback safety backup is automatic:** `restore_antigravity.py` automatically saves a copy of the current `%USERPROFILE%\\.gemini\\` first (`pre-restore-safety-*`) before writing anything — you do **not** need to run Backup manually on the new install!
3. **Never run `Antigravity-Database-Manager repair --summaries --all`** (wipes custom titles).
4. **Never blindly overwrite** `oauth_creds.json`, `google_accounts.json`, `installation_id`, or Electron auth/cookies storage.
5. **Check `USERPROFILE` / workspace paths:** if the Windows username or project folder path changed from `{user_profile}`, update `folderUri` inside `config/projects/*.json` (handled automatically with `--rewrite-paths` or the checkbox in the Restore GUI).
6. **Workspace Trust (`v2.43.0+`):** Re-trust your restored project folders (e.g. `C:\\Projects\\my-app`) when prompted.
7. **Keep this backup** until every restored conversation opens cleanly after an app restart.

## How to Restore Main Profile

### Mode A — Clean Replace (Recommended right after a PC format)
1. Install Antigravity, sign in once so fresh auth files are created, then **close it completely**.
2. Run `Run-Restore.bat` (or `restore_antigravity.py`), select this backup folder, and choose **replace**.
3. The tool automatically saves a rollback copy of the fresh install, deletes stale `.db-wal`/`.db-shm` files, copies `antigravity\\*` and `config\\projects\\*.json`, and preserves your fresh login/auth files.

### Mode B — Safe Merge (Keep new chats created after reinstall)
1. Close Antigravity completely and run `Run-Restore.bat` in **merge** mode.
2. The tool saves a rollback copy first, copies only non-colliding files, merges `conversation_summaries.db` dynamically over the intersection of columns (`+ conversation_parents` & `conversations_fts`), and losslessly merges `agyhub_summaries_proto.pb` by protobuf map key.
{profiles_section}
## Verify This Backup (Read-Only)
```powershell
python backup_antigravity.py --verify "<path-to-this-backup-folder>"
```

## Main Profile Projects
| Project ID | Name | Folder URIs |
|---|---|---|
{proj_table}

## Main Profile Root Conversations ({root_count})
| Conversation ID | Title | Steps | Project | Last Modified |
|---|---|---|---|---|
{convo_table}

---

### ملخص سريع بالعربي
هذا المجلد يحتوي نسخة احتياطية كاملة ومتحقَّقاً منها لمحادثات **Antigravity** (الحساب الأساسي + أي بروفايلات **Multigravity** نشطة إن وُجدت + `config/projects/` + قواعد البيانات والفهارس).
لا تحتاج لأخذ Backup يدوياً من التثبيت الجديد قبل الاسترجاع — أداة الاسترجاع (`Run-Restore.bat`) تأخذ نسخة أمان تلقائية للرجوع إليها عند الحاجة ثم تسترجع/تدمج محادثاتك مع إبقاء ملفات تسجيل الدخول الجديدة كما هي.
"""


def rotate_old_backups(destination: Path, keep_count: int, logger: Logger) -> None:
    if keep_count <= 0:
        return
    backups = sorted(
        (
            d
            for d in destination.iterdir()
            if d.is_dir() and d.parent.resolve() == destination.resolve() and BACKUP_NAME_RE.match(d.name)
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    for old in backups[keep_count:]:
        try:
            shutil.rmtree(old)
            logger.log(f"Rotated out old backup (limit {keep_count}): {old.name}")
        except Exception as exc:
            logger.log(f"Could not rotate old backup {old.name}: {exc}", "WARN")


def verify_backup_folder(
    backup_dir: Path,
    logger: Logger | None = None,
) -> tuple[int, str]:
    backup_dir = backup_dir.expanduser().resolve()
    emit = (lambda msg, lvl="INFO": logger.log(msg, lvl)) if logger else (lambda msg, lvl="INFO": print(msg, flush=True))

    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        msg = f"manifest.json not found in {backup_dir}"
        emit(msg, "ERROR")
        return 1, msg

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    emit(f"Verifying backup: {backup_dir}", "INFO")
    emit(f"  Created: {manifest.get('created_at')}", "INFO")
    emit(f"  Antigravity version: {manifest.get('antigravity_version')}", "INFO")
    emit(f"  App was running during backup: {manifest.get('app_was_running')}", "INFO")

    failures: list[str] = []
    checks = manifest.get("sha256_checks", {})
    emit(f"  Checking {len(checks)} SHA256 checksums...", "INFO")
    for rel_path, expected_hash in checks.items():
        fp = backup_dir / rel_path
        if not fp.is_file():
            failures.append(f"Missing file: {rel_path}")
            continue
        actual_hash = sha256_file(fp)
        if actual_hash != expected_hash:
            failures.append(f"SHA256 mismatch: {rel_path}")

    db_files = sorted(backup_dir.rglob("*.db"))
    emit(f"  Running PRAGMA quick_check on {len(db_files)} SQLite .db files...", "INFO")
    checked_sqlite = 0
    for db_path in db_files:
        if not is_sqlite_file(db_path):
            continue
        checked_sqlite += 1
        rel = db_path.relative_to(backup_dir).as_posix()
        try:
            wal = Path(str(db_path) + "-wal")
            suffix = "?mode=ro" if (wal.is_file() and wal.stat().st_size > 0) else "?mode=ro&immutable=1"
            conn = sqlite3.connect(db_path.as_uri() + suffix, uri=True)
            res = [str(r[0]) for r in conn.execute("PRAGMA quick_check").fetchall()]
            conn.close()
            if res != ["ok"]:
                failures.append(f"SQLite quick_check failed for {rel}: {res}")
        except Exception as exc:
            failures.append(f"SQLite open failed for {rel}: {exc}")

    inv = manifest.get("inventory", {})
    if inv.get("root_dbs_missing"):
        failures.append(f"Main profile missing root DBs: {inv['root_dbs_missing']}")
    for prof in manifest.get("multigravity_profiles", []):
        pinv = prof.get("inventory", {})
        if pinv.get("root_dbs_missing"):
            failures.append(f"Profile {prof.get('label')} missing root DBs: {pinv['root_dbs_missing']}")

    if failures:
        summary = f"VERIFY FAILED ({len(failures)} issue(s))"
        emit(summary, "ERROR")
        for f in failures:
            emit(f"  - {f}", "ERROR")
        return 2, summary

    summary = (
        f"VERIFY PASSED: {len(checks)} checksums OK, {checked_sqlite} SQLite DBs OK, "
        f"{inv.get('root_conversations_count', 0)} main root conversations, "
        f"{len(manifest.get('multigravity_profiles', []))} Multigravity profile(s)."
    )
    emit(summary, "OK")
    return 0, summary


def prompt_destination(default_dest: Path) -> Path:
    print(f"\n{C_BOLD}Default backup destination:{C_RESET} {default_dest}")
    print(f"{C_YELLOW}TIP:{C_RESET} If you are formatting C:, enter a folder on another drive (e.g. D:\\Antigravity-Backups).")
    try:
        answer = input("Backup destination path (Enter = default): ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    raw = answer.strip().strip('"').strip("'")
    if not raw:
        return default_dest.resolve()
    return Path(raw).expanduser().resolve()


def print_final_summary(
    target_folder: Path,
    manifest: dict[str, Any],
    backup_script_path: Path,
) -> None:
    inv = manifest["inventory"]
    profs = manifest.get("multigravity_profiles", [])
    total_mb = manifest["total_bytes"] / (1024 * 1024)
    print(f"\n{C_GREEN}" + "=" * 72 + f"{C_RESET}")
    print(f"{C_BOLD}{C_GREEN}BACKUP COMPLETE & VERIFIED!{C_RESET}")
    print(f"{C_GREEN}" + "=" * 72 + f"{C_RESET}")
    print(f"  Backup folder       : {target_folder}")
    print(f"  Antigravity version : {manifest['antigravity_version']}")
    print(f"  Closed cleanly?     : {'NO (hot SQLite backup)' if manifest['app_was_running'] else 'YES (offline snapshot)'}")
    print(f"  Total size / files  : {total_mb:.2f} MB ({manifest['stats']['files']} files)")
    print(f"  SQLite DBs checked  : {manifest['sqlite_backups_count']} (raw fallback: {len(manifest['sqlite_raw_fallbacks'])})")
    print(f"  SHA256 checksums    : {len(manifest['sha256_checks'])}")
    print("\nWhat was backed up:")
    print(
        f"  [Main] {inv['root_conversations_count']} root conversations, "
        f"{inv['conversation_db_files_count']} .db files, "
        f"{len(manifest['projects'])} project mappings, brain/, annotations/, chapter_titles/, sidecar_data/"
    )
    if profs:
        for p in profs:
            pi = p["inventory"]
            print(
                f"  [Profile: {p['label']}] {pi['root_conversations_count']} root conversations, "
                f"{pi['conversation_db_files_count']} .db files, {p['bytes']/(1024*1024):.1f} MB"
            )
    else:
        print("  [Multigravity profiles] none backed up (none found or --skip-profiles)")
    print("  [Extra] config/ (plugins, hooks, projects), ~/.agents/skills/, antigravity-ide/ (if enabled), reference/ (non-auth)")
    print("\nWhat was intentionally EXCLUDED:")
    print("  - Login/auth tokens (oauth_creds.json, google_accounts.json, Cookies, Network/)")
    print("  - Re-installable binaries/caches/locks (bin/, builtin/, cache/, crashes/, daemon/, presence/, AppData caches)")
    if not manifest["options"]["skip_config_secrets"]:
        print(f"\n{C_YELLOW}[PRIVACY NOTE]{C_RESET} config/config.json and config/mcp_config.json may contain API keys/tokens.")
        print("               Keep this backup folder private (use --skip-config-secrets to exclude them).")
    print("\nWhat to do next (before & after formatting PC):")
    print("  1. Copy this folder to an external drive or non-C: drive before formatting C:.")
    print("  2. Optional read-only verify anytime:")
    print(f'       python "{backup_script_path}" --verify "{target_folder}"')
    print("  3. After formatting & reinstalling Antigravity: sign in once, close it, and run Run-Restore.bat!")
    print(f"{C_GREEN}" + "=" * 72 + f"{C_RESET}")


def estimate_gemini_home(gemini_src: Path, include_ide: bool, skip_config_secrets: bool) -> tuple[int, int]:
    files = 0
    total = 0
    ag_src = gemini_src / "antigravity"
    items: list[tuple[Path, set[str], tuple[str, ...]]] = [
        (ag_src / "conversations", set(), SKIP_SUFFIXES),
        (ag_src / "conversation_summaries.db", set(), ()),
    ]
    for sub in AG_SUBDIRS:
        items.append((ag_src / sub, SKIP_DIR_NAMES, SKIP_SUFFIXES))
    for pb in sorted(ag_src.glob("agyhub_summaries_proto.pb*")):
        items.append((pb, set(), ()))
    cfg_src = gemini_src / "config"
    if cfg_src.is_dir():
        for sub in CONFIG_SUBDIRS:
            items.append((cfg_src / sub, SKIP_DIR_NAMES, SKIP_SUFFIXES))
        for fn in CONFIG_FILES_NON_SECRET:
            items.append((cfg_src / fn, set(), ()))
        if not skip_config_secrets:
            for fn in CONFIG_FILES_MAY_HAVE_SECRETS:
                items.append((cfg_src / fn, set(), ()))
    if include_ide and (gemini_src / "antigravity-ide").is_dir():
        for sub in AG_IDE_SUBDIRS:
            items.append((gemini_src / "antigravity-ide" / sub, SKIP_DIR_NAMES, SKIP_SUFFIXES))
    for p, sd, ss in items:
        if p.exists():
            c, b = dir_size_and_count(p, skip_dirs=sd, skip_suffixes=ss)
            files += c
            total += b
    return files, total


def execute_backup(
    destination: Path,
    keep_count: int,
    skip_ide: bool,
    skip_profiles: bool,
    skip_config_secrets: bool,
    skip_app_storage: bool,
    skip_quick_check: bool,
    app_running: bool,
    running_procs: list[dict[str, Any]],
    log_cb: LogCallback | None = None,
    progress_cb: ProgressCallback | None = None,
    print_stdout: bool = True,
) -> tuple[int, Path | None, dict[str, Any] | None]:
    """Core backup engine shared by both GUI and CLI modes."""
    user_profile = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    gemini_dir = user_profile / ".gemini"
    ag_dir = gemini_dir / "antigravity"
    agents_skills_dir = user_profile / ".agents" / "skills"
    appdata = Path(os.environ.get("APPDATA", "")) if os.environ.get("APPDATA") else None
    appdata_ag_dir = (appdata / "Antigravity") if appdata else None
    desktop_shortcuts_dir = get_desktop_shortcuts_dir(user_profile)

    if not ag_dir.is_dir():
        if log_cb:
            log_cb(f"ABORT: Antigravity data folder not found: {ag_dir}", "ERROR")
        return 1, None, None

    if is_drive_root(destination):
        if log_cb:
            log_cb(f"ABORT: Refusing drive-root destination: {destination}", "ERROR")
        return 1, None, None
    for forbidden in (gemini_dir, ag_dir, user_profile / "AntigravityProfiles"):
        if forbidden.exists() and is_relative_to(destination, forbidden):
            if log_cb:
                log_cb(f"ABORT: Destination cannot be inside Antigravity data folder: {forbidden}", "ERROR")
            return 1, None, None

    active_profiles, empty_profiles = discover_multigravity_profiles(user_profile)
    ag_version = detect_antigravity_version()

    destination.mkdir(parents=True, exist_ok=True)
    logger = Logger(destination / "backup.log", callback=log_cb, print_stdout=print_stdout)

    def set_progress(label: str, pct: float) -> None:
        if progress_cb:
            try:
                progress_cb(label, pct)
            except Exception:
                pass

    set_progress("Checking disk space...", 0.03)
    try:
        _, main_est = estimate_gemini_home(gemini_dir, not skip_ide, skip_config_secrets)
        prof_est = 0
        if not skip_profiles:
            for p in active_profiles:
                _, pb = estimate_gemini_home(p / ".gemini", False, skip_config_secrets)
                prof_est += pb
        free_bytes = shutil.disk_usage(destination).free
        needed = int((main_est + prof_est) * 1.2) + 512 * 1024 * 1024
        if free_bytes < needed:
            logger.log(
                f"Low disk space at {destination}: free={free_bytes/(1024**3):.2f} GB, "
                f"recommended>={needed/(1024**3):.2f} GB",
                "WARN",
            )
    except Exception:
        pass

    stamp = now_stamp()
    final_folder = destination / f"backup-{stamp}"
    staging_folder = destination / f"backup-{stamp}.partial"
    if staging_folder.exists():
        shutil.rmtree(staging_folder)
    staging_folder.mkdir(parents=True, exist_ok=True)

    logger.log(f"Backup started -> {final_folder}")
    if app_running:
        logger.log(f"WARNING: Hot backup taken while running: {len(running_procs)} process(es)", "WARN")

    stats = {"files": 0, "bytes": 0, "skipped": 0}
    errors: list[str] = []
    db_records: list[dict[str, Any]] = []
    sha256_checks: dict[str, str] = {}
    run_qc = not skip_quick_check

    total_stages = 2 + (len(active_profiles) if not skip_profiles else 0) + 1
    done_stages = 0

    set_progress("Backing up Main profile (.gemini)...", 0.08)
    main_info = backup_gemini_home(
        gemini_src=gemini_dir,
        dst_root=staging_folder,
        rel_base="",
        label="Main",
        logger=logger,
        global_stats=stats,
        errors=errors,
        db_records=db_records,
        sha256_checks=sha256_checks,
        skip_config_secrets=skip_config_secrets,
        run_qc=run_qc,
        include_ide=not skip_ide,
        appdata_ag_dir=appdata_ag_dir,
        skip_app_storage=skip_app_storage,
    )
    done_stages += 1
    set_progress("Main profile complete.", 0.08 + 0.80 * (done_stages / total_stages))

    if agents_skills_dir.is_dir():
        logger.log("Copying ~/.agents/skills/ ...")
        copy_tree_filtered(
            agents_skills_dir,
            staging_folder / "agents_skills",
            logger,
            stats,
            errors,
            skip_dirs=SKIP_DIR_NAMES,
        )
    done_stages += 1

    multigravity_manifest: list[dict[str, Any]] = []
    if not skip_profiles and active_profiles:
        for p in active_profiles:
            set_progress(f"Backing up Multigravity profile '{p.name}'...", 0.08 + 0.80 * (done_stages / total_stages))
            prof_info = backup_gemini_home(
                gemini_src=p / ".gemini",
                dst_root=staging_folder / "profiles" / p.name,
                rel_base=f"profiles/{p.name}",
                label=p.name,
                logger=logger,
                global_stats=stats,
                errors=errors,
                db_records=db_records,
                sha256_checks=sha256_checks,
                skip_config_secrets=skip_config_secrets,
                run_qc=run_qc,
                include_ide=False,
            )
            multigravity_manifest.append(prof_info)
            done_stages += 1

    if not skip_profiles and desktop_shortcuts_dir is not None:
        sc_dst = staging_folder / "reference" / "multigravity_shortcuts"
        sc_dst.mkdir(parents=True, exist_ok=True)
        for lnk in sorted(desktop_shortcuts_dir.glob("*.lnk")):
            try:
                dst_lnk = sc_dst / lnk.name
                shutil.copy2(lnk, dst_lnk)
                stats["files"] += 1
                stats["bytes"] += dst_lnk.stat().st_size
            except Exception as exc:
                logger.log(f"Could not copy shortcut {lnk.name}: {exc}", "WARN")

    set_progress("Finalizing checksums & manifest.json...", 0.92)
    for rec in db_records:
        if rec.get("backup_relpath") and rec.get("sha256"):
            sha256_checks[rec["backup_relpath"]] = rec["sha256"]

    fallback_dbs = [r["backup_relpath"] for r in db_records if r.get("method") == "raw_copy_fallback"]

    manifest: dict[str, Any] = {
        "schema_version": 2,
        "script_version": SCRIPT_VERSION,
        "verified_for_antigravity_version": VERIFIED_AG_VERSION,
        "created_at": now_local_str(),
        "antigravity_version": ag_version,
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "os": platform.platform(),
        "original_userprofile": str(user_profile),
        "app_was_running": app_running,
        "running_processes": running_procs,
        "options": {
            "skip_ide": skip_ide,
            "skip_profiles": skip_profiles,
            "skip_config_secrets": skip_config_secrets,
            "skip_app_storage": skip_app_storage,
            "skip_quick_check": skip_quick_check,
        },
        "excluded_for_safety": [
            "oauth_creds.json",
            "google_accounts.json",
            "antigravity/bin",
            "antigravity/builtin",
            "antigravity/cache",
            "antigravity/crashes",
            "antigravity/daemon",
            "antigravity/presence",
            "AntigravityProfiles/*/AppData (caches/cookies/auth)",
            "AppData/Roaming/Antigravity/{Cache,Code Cache,GPUCache,Network,Cookies,credential-user-scope,Local Storage,Session Storage}",
            "AppData/Local/antigravity-updater",
        ],
        "empty_multigravity_profiles_skipped": [p.name for p in empty_profiles],
        "stats": stats,
        "total_bytes": stats["bytes"],
        "projects": main_info["projects"],
        "inventory": main_info["inventory"],
        "multigravity_profiles": multigravity_manifest,
        "sqlite_backups_count": len(db_records),
        "sqlite_raw_fallbacks": fallback_dbs,
        "sha256_checks": sha256_checks,
        "errors": errors,
        "ok": len(errors) == 0,
    }

    (staging_folder / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (staging_folder / "RESTORE_GUIDE.md").write_text(
        build_restore_guide(manifest),
        encoding="utf-8",
    )

    if errors:
        failed_folder = destination / f"FAILED-backup-{stamp}"
        staging_folder.rename(failed_folder)
        logger.log(
            f"Backup FINISHED WITH {len(errors)} ERROR(S). Saved to {failed_folder}. Rotation SKIPPED.",
            "ERROR",
        )
        set_progress("Backup finished with errors.", 1.0)
        return 2, failed_folder, manifest

    target_folder = final_folder if not final_folder.exists() else destination / f"backup-{stamp}-1"
    staging_folder.rename(target_folder)
    logger.log(f"BACKUP OK: {target_folder} ({stats['files']} files, {stats['bytes']/(1024*1024):.2f} MB)", "OK")

    rotate_old_backups(destination, keep_count, logger)
    kept = sum(1 for d in destination.iterdir() if d.is_dir() and BACKUP_NAME_RE.match(d.name))
    logger.log(f"Healthy backups kept in destination: {kept} (limit: {keep_count if keep_count > 0 else 'unlimited'}).")
    set_progress("Backup complete & verified!", 1.0)
    return 0, target_folder, manifest


# ---------- Modern Large-Text Dark-Mode GUI (tkinter) ----------

def _enable_dpi_awareness() -> None:
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def launch_backup_gui() -> int:
    _enable_dpi_awareness()
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    BG = "#0F172A"
    CARD = "#1E293B"
    INPUT_BG = "#0B1220"
    BORDER = "#334155"
    TEXT = "#F8FAFC"
    MUTED = "#CBD5E1"
    SUBTLE = "#94A3B8"
    ACCENT = "#38BDF8"
    SUCCESS = "#22C55E"
    SUCCESS_DARK = "#15803D"
    WARN = "#F59E0B"
    WARN_BG = "#451A03"
    DANGER = "#EF4444"
    DANGER_BG = "#450A0A"
    OK_BG = "#052E16"

    FONT_TITLE = ("Segoe UI", 19, "bold")
    FONT_H2 = ("Segoe UI", 12, "bold")
    FONT_BODY = ("Segoe UI", 11)
    FONT_BTN = ("Segoe UI", 12, "bold")
    FONT_BTN_SM = ("Segoe UI", 11, "bold")
    FONT_MONO = ("Consolas", 11)

    script_dir = Path(__file__).resolve().parent
    default_dest = script_dir / "Backups"
    user_profile = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    gemini_dir = user_profile / ".gemini"
    ag_dir = gemini_dir / "antigravity"
    ag_version = detect_antigravity_version()
    active_profiles, empty_profiles = discover_multigravity_profiles(user_profile)
    has_ide = (gemini_dir / "antigravity-ide").is_dir()
    has_skills = (user_profile / ".agents" / "skills").is_dir()

    root = tk.Tk()
    root.title(f"Antigravity Backup Tool  v{SCRIPT_VERSION}")
    root.configure(bg=BG)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    win_w, win_h = min(980, max(780, sw - 60)), min(790, max(620, sh - 90))
    root.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{max(10, (sh - win_h) // 2 - 20)}")
    root.minsize(780, 620)

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        "Blue.Horizontal.TProgressbar",
        troughcolor=INPUT_BG,
        background=ACCENT,
        bordercolor=BORDER,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
        thickness=18,
    )

    msg_q: queue.Queue[tuple[str, Any]] = queue.Queue()
    busy = {"running": False}
    last_procs: list[dict[str, Any]] = []

    def make_card(parent: tk.Misc, pady: tuple[int, int] = (0, 10)) -> tk.Frame:
        f = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=16, pady=12)
        f.pack(fill="x", pady=pady)
        return f

    # Scrollable container fallback if screen is small
    outer = tk.Frame(root, bg=BG, padx=20, pady=16)
    outer.pack(fill="both", expand=True)

    # Header
    hdr = tk.Frame(outer, bg=BG)
    hdr.pack(fill="x", pady=(0, 12))
    tk.Label(hdr, text="Antigravity Backup Tool", font=FONT_TITLE, bg=BG, fg=TEXT).pack(side="left")
    ver_fg = SUCCESS if ag_version == VERIFIED_AG_VERSION else WARN
    tk.Label(
        hdr,
        text=f"v{SCRIPT_VERSION}  |  Installed AG: {ag_version}",
        font=FONT_H2,
        bg=CARD,
        fg=ver_fg,
        padx=12,
        pady=5,
        highlightbackground=BORDER,
        highlightthickness=1,
    ).pack(side="right")

    tk.Label(
        outer,
        text="Clean, verified SQLite snapshot of your Antigravity conversations, projects & optional Multigravity profiles.",
        font=FONT_BODY,
        bg=BG,
        fg=MUTED,
        anchor="w",
    ).pack(fill="x", pady=(0, 12))

    # Process Status Card
    proc_card = make_card(outer)
    proc_top = tk.Frame(proc_card, bg=CARD)
    proc_top.pack(fill="x")
    proc_status_lbl = tk.Label(
        proc_top,
        text="Checking whether Antigravity is running...",
        font=FONT_H2,
        bg=CARD,
        fg=MUTED,
        anchor="w",
    )
    proc_status_lbl.pack(side="left", fill="x", expand=True)
    refresh_btn = tk.Button(
        proc_top,
        text="↻  Refresh Status",
        font=FONT_BTN_SM,
        bg="#334155",
        fg=TEXT,
        activebackground="#475569",
        activeforeground=TEXT,
        relief="flat",
        padx=14,
        pady=6,
        cursor="hand2",
    )
    refresh_btn.pack(side="right")

    proc_detail_lbl = tk.Label(
        proc_card,
        text="",
        font=FONT_BODY,
        bg=CARD,
        fg=SUBTLE,
        justify="left",
        anchor="w",
        wraplength=880,
    )
    proc_detail_lbl.pack(fill="x", pady=(6, 0))

    allow_hot_var = tk.BooleanVar(value=False)
    allow_hot_chk = tk.Checkbutton(
        proc_card,
        text="Allow hot backup while Antigravity is running (SQLite Online Backup API)",
        variable=allow_hot_var,
        font=FONT_BODY,
        bg=CARD,
        fg=WARN,
        selectcolor=INPUT_BG,
        activebackground=CARD,
        activeforeground=WARN,
    )

    # Discovered Stores Card
    info_card = make_card(outer)
    tk.Label(info_card, text="Detected Sources on This PC", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x")
    store_lbl = tk.Label(
        info_card,
        text=f"Main profile: {gemini_dir}\nScanning estimated backup size...",
        font=FONT_BODY,
        bg=CARD,
        fg=TEXT,
        justify="left",
        anchor="w",
    )
    store_lbl.pack(fill="x", pady=(6, 0))

    # Destination Card
    dest_card = make_card(outer)
    tk.Label(dest_card, text="Backup Destination Folder", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x")
    tk.Label(
        dest_card,
        text="TIP: If you plan to format C:, pick a folder on another drive or USB drive (e.g. D:\\Antigravity-Backups).",
        font=FONT_BODY,
        bg=CARD,
        fg=WARN,
        anchor="w",
    ).pack(fill="x", pady=(3, 6))

    dest_row = tk.Frame(dest_card, bg=CARD)
    dest_row.pack(fill="x")
    dest_var = tk.StringVar(value=str(default_dest))
    dest_entry = tk.Entry(
        dest_row,
        textvariable=dest_var,
        font=FONT_BODY,
        bg=INPUT_BG,
        fg=TEXT,
        insertbackground=TEXT,
        relief="flat",
        highlightbackground=BORDER,
        highlightthickness=1,
    )
    dest_entry.pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))

    def browse_dest() -> None:
        chosen = filedialog.askdirectory(initialdir=dest_var.get() or str(user_profile), title="Choose Backup Destination Folder")
        if chosen:
            dest_var.set(str(Path(chosen).resolve()))

    tk.Button(
        dest_row,
        text="Browse...",
        font=FONT_BTN_SM,
        bg="#334155",
        fg=TEXT,
        activebackground="#475569",
        activeforeground=TEXT,
        relief="flat",
        padx=16,
        pady=6,
        cursor="hand2",
        command=browse_dest,
    ).pack(side="right")

    # Options Card
    opt_card = make_card(outer)
    tk.Label(opt_card, text="Backup Options", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x", pady=(0, 4))
    grid = tk.Frame(opt_card, bg=CARD)
    grid.pack(fill="x")

    inc_profiles_var = tk.BooleanVar(value=bool(active_profiles))
    inc_ide_var = tk.BooleanVar(value=has_ide)
    skip_secrets_var = tk.BooleanVar(value=False)
    run_qc_var = tk.BooleanVar(value=True)
    keep_var = tk.StringVar(value="7")

    def mk_chk(parent: tk.Misc, text: str, var: tk.BooleanVar, state: str = "normal") -> tk.Checkbutton:
        return tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            state=state,
            font=FONT_BODY,
            bg=CARD,
            fg=TEXT if state == "normal" else SUBTLE,
            disabledforeground=SUBTLE,
            selectcolor=INPUT_BG,
            activebackground=CARD,
            activeforeground=TEXT,
            anchor="w",
        )

    prof_label = (
        f"Include Multigravity profiles ({len(active_profiles)} found)"
        if active_profiles
        else "Include Multigravity profiles (none detected)"
    )
    mk_chk(grid, prof_label, inc_profiles_var, "normal" if active_profiles else "disabled").grid(row=0, column=0, sticky="w", padx=(0, 24), pady=2)
    mk_chk(grid, "Include legacy antigravity-ide" + ("" if has_ide else " (none detected)"), inc_ide_var, "normal" if has_ide else "disabled").grid(row=0, column=1, sticky="w", pady=2)
    mk_chk(grid, "Skip config.json & mcp_config.json (extra privacy)", skip_secrets_var).grid(row=1, column=0, sticky="w", padx=(0, 24), pady=2)
    mk_chk(grid, "Verify every SQLite DB (PRAGMA quick_check)", run_qc_var).grid(row=1, column=1, sticky="w", pady=2)

    keep_row = tk.Frame(opt_card, bg=CARD)
    keep_row.pack(fill="x", pady=(6, 0))
    tk.Label(keep_row, text="Keep newest backups (0 = keep all):", font=FONT_BODY, bg=CARD, fg=MUTED).pack(side="left", padx=(0, 8))
    tk.Spinbox(
        keep_row,
        from_=0,
        to=50,
        width=5,
        textvariable=keep_var,
        font=FONT_BODY,
        bg=INPUT_BG,
        fg=TEXT,
        buttonbackground="#334155",
        insertbackground=TEXT,
        relief="flat",
    ).pack(side="left")

    # Buttons Row
    btn_row = tk.Frame(outer, bg=BG)
    btn_row.pack(fill="x", pady=(4, 10))

    start_btn = tk.Button(
        btn_row,
        text="▶   Start Backup",
        font=FONT_BTN,
        bg=SUCCESS_DARK,
        fg=TEXT,
        activebackground=SUCCESS,
        activeforeground="#052E16",
        relief="flat",
        padx=24,
        pady=10,
        cursor="hand2",
    )
    start_btn.pack(side="left", padx=(0, 10))

    verify_btn = tk.Button(
        btn_row,
        text="✓  Verify Backup...",
        font=FONT_BTN_SM,
        bg="#0369A1",
        fg=TEXT,
        activebackground=ACCENT,
        activeforeground="#082F49",
        relief="flat",
        padx=18,
        pady=10,
        cursor="hand2",
    )
    verify_btn.pack(side="left", padx=(0, 10))

    def open_dest_folder() -> None:
        target = Path(dest_var.get().strip() or str(default_dest))
        if not target.exists():
            target = target.parent
        if target.exists() and os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]

    open_btn = tk.Button(
        btn_row,
        text="📂  Open Folder",
        font=FONT_BTN_SM,
        bg="#334155",
        fg=TEXT,
        activebackground="#475569",
        activeforeground=TEXT,
        relief="flat",
        padx=16,
        pady=10,
        cursor="hand2",
        command=open_dest_folder,
    )
    open_btn.pack(side="left")

    # Progress & Log
    prog_lbl = tk.Label(outer, text="Ready.", font=FONT_BODY, bg=BG, fg=MUTED, anchor="w")
    prog_lbl.pack(fill="x")
    prog_bar = ttk.Progressbar(outer, style="Blue.Horizontal.TProgressbar", maximum=100, value=0)
    prog_bar.pack(fill="x", pady=(4, 8))

    log_box = scrolledtext.ScrolledText(
        outer,
        font=FONT_MONO,
        bg=INPUT_BG,
        fg=TEXT,
        insertbackground=TEXT,
        relief="flat",
        height=10,
        highlightbackground=BORDER,
        highlightthickness=1,
        state="disabled",
    )
    log_box.pack(fill="both", expand=True)
    log_box.tag_config("INFO", foreground=MUTED)
    log_box.tag_config("OK", foreground=SUCCESS)
    log_box.tag_config("WARN", foreground=WARN)
    log_box.tag_config("ERROR", foreground=DANGER)

    def append_log(line: str, level: str = "INFO") -> None:
        log_box.configure(state="normal")
        log_box.insert("end", line + "\n", level if level in ("INFO", "OK", "WARN", "ERROR") else "INFO")
        log_box.see("end")
        log_box.configure(state="disabled")

    def refresh_processes_async() -> None:
        proc_status_lbl.configure(text="Checking running processes...", fg=MUTED)

        def worker() -> None:
            procs = get_running_antigravity_processes()
            msg_q.put(("procs", procs))

        threading.Thread(target=worker, daemon=True).start()

    def apply_procs_ui(procs: list[dict[str, Any]]) -> None:
        nonlocal last_procs
        last_procs = procs
        if not procs:
            proc_card.configure(bg=OK_BG, highlightbackground=SUCCESS)
            proc_top.configure(bg=OK_BG)
            proc_status_lbl.configure(text="✓  Antigravity is closed — safe offline snapshot ready.", bg=OK_BG, fg=SUCCESS)
            proc_detail_lbl.configure(text="No Antigravity, language_server, or agy processes detected.", bg=OK_BG, fg=MUTED)
            allow_hot_chk.pack_forget()
            allow_hot_var.set(False)
        else:
            proc_card.configure(bg=DANGER_BG, highlightbackground=DANGER)
            proc_top.configure(bg=DANGER_BG)
            proc_status_lbl.configure(
                text=f"⚠  Antigravity is STILL RUNNING ({len(procs)} process(es))",
                bg=DANGER_BG,
                fg="#FCA5A5",
            )
            proc_detail_lbl.configure(
                text=format_running_processes(procs) + "\nClose Antigravity (File -> Exit + System Tray) and click Refresh Status.",
                bg=DANGER_BG,
                fg="#FECACA",
            )
            allow_hot_chk.configure(bg=DANGER_BG, activebackground=DANGER_BG)
            allow_hot_chk.pack(anchor="w", pady=(8, 0))

    def scan_sources_async() -> None:
        def worker() -> None:
            if not ag_dir.is_dir():
                msg_q.put(("estimate", f"Main profile NOT FOUND: {ag_dir}\nInstall and launch Antigravity first."))
                return
            tf, tb = estimate_gemini_home(gemini_dir, has_ide, False)
            parts = [f"Main profile: {gemini_dir}  ({tf:,} files, {tb/(1024*1024):.1f} MB)"]
            if has_skills:
                sf, sb = dir_size_and_count(user_profile / ".agents" / "skills", skip_dirs=SKIP_DIR_NAMES)
                parts.append(f"Custom skills (~/.agents/skills): {sf:,} files, {sb/(1024*1024):.1f} MB")
            if active_profiles:
                pf_total = 0
                pb_total = 0
                for p in active_profiles:
                    cf, cb = estimate_gemini_home(p / ".gemini", False, False)
                    pf_total += cf
                    pb_total += cb
                parts.append(
                    f"Multigravity profiles: {len(active_profiles)} active ({', '.join(p.name for p in active_profiles)}) — "
                    f"{pf_total:,} files, {pb_total/(1024*1024):.1f} MB"
                )
            else:
                parts.append("Multigravity profiles: none detected on this PC")
            if empty_profiles:
                parts.append(f"Empty Multigravity folders skipped: {', '.join(p.name for p in empty_profiles)}")
            msg_q.put(("estimate", "\n".join(parts)))

        threading.Thread(target=worker, daemon=True).start()

    def set_busy(state: bool) -> None:
        busy["running"] = state
        st = "disabled" if state else "normal"
        start_btn.configure(state=st)
        verify_btn.configure(state=st)
        refresh_btn.configure(state=st)

    def start_backup_action() -> None:
        if busy["running"]:
            return
        if not ag_dir.is_dir():
            messagebox.showerror("Not Found", f"Antigravity data folder not found:\n{ag_dir}")
            return
        raw_dest = dest_var.get().strip().strip('"').strip("'")
        if not raw_dest:
            messagebox.showwarning("Destination Required", "Please choose a backup destination folder.")
            return
        destination = Path(raw_dest).expanduser().resolve()
        if is_drive_root(destination):
            messagebox.showerror("Invalid Destination", f"Please choose a subfolder instead of a drive root:\n{destination}")
            return

        procs = get_running_antigravity_processes()
        apply_procs_ui(procs)
        if procs and not allow_hot_var.get():
            messagebox.showwarning(
                "Close Antigravity First",
                "Antigravity is still running.\n\n"
                "Please close it completely (File -> Exit + System Tray) and click Refresh Status,\n"
                "OR check 'Allow hot backup while Antigravity is running' if you really want to proceed.",
            )
            return
        if procs and allow_hot_var.get():
            if not messagebox.askyesno(
                "Confirm Hot Backup",
                "Antigravity is still running.\n\nSQLite Online Backup API will snapshot databases safely, "
                "but closing the app first is recommended.\n\nProceed with hot backup anyway?",
            ):
                return

        try:
            keep_n = max(0, int(keep_var.get().strip() or "7"))
        except ValueError:
            keep_n = 7

        set_busy(True)
        prog_bar["value"] = 0
        prog_lbl.configure(text="Starting backup...", fg=ACCENT)
        append_log("=" * 64, "INFO")

        def worker() -> None:
            try:
                rc, target, manifest = execute_backup(
                    destination=destination,
                    keep_count=keep_n,
                    skip_ide=not inc_ide_var.get(),
                    skip_profiles=not inc_profiles_var.get(),
                    skip_config_secrets=skip_secrets_var.get(),
                    skip_app_storage=False,
                    skip_quick_check=not run_qc_var.get(),
                    app_running=bool(procs),
                    running_procs=procs,
                    log_cb=lambda line, lvl: msg_q.put(("log", (line, lvl))),
                    progress_cb=lambda lbl, frac: msg_q.put(("prog", (lbl, frac))),
                    print_stdout=False,
                )
                msg_q.put(("done", (rc, target, manifest)))
            except Exception as exc:
                msg_q.put(("log", (f"FATAL: {exc}\n{traceback.format_exc()}", "ERROR")))
                msg_q.put(("done", (1, None, None)))

        threading.Thread(target=worker, daemon=True).start()

    def verify_action() -> None:
        if busy["running"]:
            return
        folder = filedialog.askdirectory(initialdir=dest_var.get() or str(default_dest), title="Select a backup-YYYYMMDD-HHMMSS folder to verify")
        if not folder:
            return
        set_busy(True)
        prog_bar["value"] = 10
        prog_lbl.configure(text="Verifying backup checksums and SQLite DBs...", fg=ACCENT)

        def worker() -> None:
            vlogger = Logger(None, callback=lambda line, lvl: msg_q.put(("log", (line, lvl))), print_stdout=False)
            rc, summary = verify_backup_folder(Path(folder), logger=vlogger)
            msg_q.put(("verify_done", (rc, summary)))

        threading.Thread(target=worker, daemon=True).start()

    refresh_btn.configure(command=refresh_processes_async)
    start_btn.configure(command=start_backup_action)
    verify_btn.configure(command=verify_action)

    def poll_queue() -> None:
        try:
            while True:
                kind, payload = msg_q.get_nowait()
                if kind == "procs":
                    apply_procs_ui(payload)
                elif kind == "estimate":
                    store_lbl.configure(text=payload)
                elif kind == "log":
                    line, lvl = payload
                    append_log(line, lvl)
                elif kind == "prog":
                    lbl, frac = payload
                    prog_lbl.configure(text=lbl, fg=ACCENT)
                    prog_bar["value"] = max(0, min(100, int(frac * 100)))
                elif kind == "done":
                    rc, target, manifest = payload
                    set_busy(False)
                    if rc == 0 and target and manifest:
                        mb = manifest["total_bytes"] / (1024 * 1024)
                        prog_lbl.configure(text=f"Backup complete & verified! ({mb:.1f} MB)", fg=SUCCESS)
                        messagebox.showinfo(
                            "Backup Complete",
                            f"Backup finished and verified!\n\nFolder:\n{target}\n\n"
                            f"Files: {manifest['stats']['files']:,}  |  Size: {mb:.1f} MB\n"
                            f"SQLite DBs checked: {manifest['sqlite_backups_count']}\n\n"
                            "Copy this folder to another drive or USB before formatting C:.",
                        )
                    else:
                        prog_lbl.configure(text="Backup finished with errors — check log below.", fg=DANGER)
                        messagebox.showerror("Backup Failed", f"Backup exited with code {rc}.\nCheck the log output for details.")
                elif kind == "verify_done":
                    rc, summary = payload
                    set_busy(False)
                    prog_bar["value"] = 100 if rc == 0 else 0
                    prog_lbl.configure(text=summary, fg=SUCCESS if rc == 0 else DANGER)
                    if rc == 0:
                        messagebox.showinfo("Verification Passed", summary)
                    else:
                        messagebox.showerror("Verification Failed", summary)
        except queue.Empty:
            pass
        root.after(80, poll_queue)

    refresh_processes_async()
    scan_sources_async()
    poll_queue()
    root.mainloop()
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Complete, verified backup tool for Google Antigravity 2.x (verified on v2.43.0)."
    )
    parser.add_argument("--gui", action="store_true", help="Force launch the graphical interface.")
    parser.add_argument("--cli", action="store_true", help="Force console/CLI mode instead of GUI.")
    parser.add_argument("--dest", type=str, default=None, help="Destination root folder for backup-* snapshots.")
    parser.add_argument("--no-prompt", action="store_true", help="Do not prompt for destination; use --dest or default.")
    parser.add_argument("--keep", type=int, default=7, help="Number of newest backup-* folders to keep (0 = keep all).")
    parser.add_argument("--require-closed", action="store_true", help="Abort immediately (exit 3) if Antigravity is running.")
    parser.add_argument("--allow-running", action="store_true", help="Skip interactive close check and take hot SQLite backup.")
    parser.add_argument("--skip-ide", action="store_true", help="Skip legacy .gemini/antigravity-ide silo.")
    parser.add_argument("--skip-profiles", action="store_true", help="Skip Multigravity profiles in ~/AntigravityProfiles.")
    parser.add_argument(
        "--skip-config-secrets",
        action="store_true",
        help="Skip config/config.json and config/mcp_config.json (still backs up config/projects/ and plugins).",
    )
    parser.add_argument("--skip-app-storage", action="store_true", help="Skip reference/app_storage.json.")
    parser.add_argument("--skip-quick-check", action="store_true", help="Skip PRAGMA quick_check after SQLite backup.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect sources and estimate backup size without writing.")
    parser.add_argument("--verify", type=str, default=None, help="Verify an existing backup folder (read-only).")
    return parser.parse_args()


def _should_auto_gui(args: argparse.Namespace) -> bool:
    if args.cli:
        return False
    if args.gui:
        return True
    # Only auto-launch GUI when invoked with no operational flags
    cli_flags_used = any([
        args.dest,
        args.no_prompt,
        args.require_closed,
        args.allow_running,
        args.skip_ide,
        args.skip_profiles,
        args.skip_config_secrets,
        args.skip_app_storage,
        args.skip_quick_check,
        args.dry_run,
        args.verify,
    ])
    if cli_flags_used or len(sys.argv) > 1:
        return False
    if os.name != "nt" and not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:
        return False


def main() -> int:
    configure_stdio()
    args = parse_args()

    if _should_auto_gui(args):
        try:
            return launch_backup_gui()
        except Exception as exc:
            err_log = Path(__file__).resolve().parent / "backup_gui_error.log"
            try:
                err_log.write_text(f"{now_local_str()}\n{traceback.format_exc()}", encoding="utf-8")
            except OSError:
                pass
            if args.gui:
                try:
                    import tkinter.messagebox as mb
                    mb.showerror("Backup GUI Error", f"Failed to open GUI:\n{exc}\n\nDetails written to {err_log}")
                except Exception:
                    pass
                return 1
            # Fall through gracefully to console UI if auto-GUI failed

    _enable_windows_console_polish()

    if args.verify:
        rc, _ = verify_backup_folder(Path(args.verify))
        return rc

    script_path = Path(__file__).resolve()
    script_dir = script_path.parent
    default_dest = script_dir / "Backups"

    user_profile = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    gemini_dir = user_profile / ".gemini"
    ag_dir = gemini_dir / "antigravity"
    agents_skills_dir = user_profile / ".agents" / "skills"

    if not ag_dir.is_dir():
        print(f"{C_RED}ABORT:{C_RESET} Antigravity data folder not found: {ag_dir}")
        return 1

    active_profiles, empty_profiles = discover_multigravity_profiles(user_profile)
    ag_version = detect_antigravity_version()

    print(f"{C_CYAN}" + "=" * 72 + f"{C_RESET}")
    print(f"{C_BOLD}Antigravity Backup Tool v{SCRIPT_VERSION}{C_RESET} (verified on v{VERIFIED_AG_VERSION})")
    print(f"  Installed Antigravity version : {C_BOLD}{ag_version}{C_RESET}")
    if ag_version not in ("unknown", VERIFIED_AG_VERSION):
        print(
            f"  {C_YELLOW}[NOTE]{C_RESET} Version differs from v{VERIFIED_AG_VERSION}. After reinstalling/upgrading, "
            "double-check storage paths before restoring!"
        )
    print(f"  Main profile                  : {gemini_dir}")
    print(
        f"  Multigravity active profiles  : {len(active_profiles)} "
        f"({', '.join(p.name for p in active_profiles) if active_profiles else 'none'})"
    )
    if empty_profiles:
        print(f"  Multigravity empty (skipped)  : {', '.join(p.name for p in empty_profiles)}")
    print(f"{C_CYAN}" + "=" * 72 + f"{C_RESET}")

    if args.dry_run:
        procs = get_running_antigravity_processes()
        status = f"{C_RED}YES{C_RESET}" if procs else f"{C_GREEN}NO (closed){C_RESET}"
        print(f"  Currently running             : {status}")
        if procs:
            print(format_running_processes(procs))
        print("\n[DRY RUN] Estimating clean backup size (no files will be written):")
        total_f, total_b = estimate_gemini_home(gemini_dir, not args.skip_ide, args.skip_config_secrets)
        print(f"  Main (.gemini + IDE={not args.skip_ide})        {total_f:7d} files  {total_b/(1024*1024):9.2f} MB")
        if agents_skills_dir.is_dir():
            c, b = dir_size_and_count(agents_skills_dir, skip_dirs=SKIP_DIR_NAMES)
            total_f += c
            total_b += b
            print(f"  ~/.agents/skills/                   {c:7d} files  {b/(1024*1024):9.2f} MB")
        if not args.skip_profiles:
            for p in active_profiles:
                c, b = estimate_gemini_home(p / ".gemini", False, args.skip_config_secrets)
                total_f += c
                total_b += b
                print(f"  Multigravity/{p.name:22s} {c:7d} files  {b/(1024*1024):9.2f} MB")
        print(f"\n[DRY RUN] Grand total estimate: {total_f} files, {total_b/(1024*1024):.2f} MB")
        return 0

    should_continue, app_running, running_procs = wait_until_closed_gate(
        require_closed=args.require_closed,
        allow_running=args.allow_running,
    )
    if not should_continue:
        return 3

    if args.dest:
        destination = Path(args.dest).expanduser().resolve()
    elif args.no_prompt:
        destination = default_dest.resolve()
    else:
        destination = prompt_destination(default_dest)

    rc, target_folder, manifest = execute_backup(
        destination=destination,
        keep_count=args.keep,
        skip_ide=args.skip_ide,
        skip_profiles=args.skip_profiles,
        skip_config_secrets=args.skip_config_secrets,
        skip_app_storage=args.skip_app_storage,
        skip_quick_check=args.skip_quick_check,
        app_running=app_running,
        running_procs=running_procs,
        print_stdout=True,
    )
    if rc == 0 and target_folder and manifest:
        print_final_summary(target_folder, manifest, script_path)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
