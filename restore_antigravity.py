#!/usr/bin/env python3
"""
Standalone restore / injection tool for Google Antigravity (2.x / G3).
Verified against: Antigravity v2.43.0 (December 2026, Windows).

Required Notice: Copyright (c) 2026 Sizar-Dev (https://github.com/Sizar-Dev)
Licensed under the PolyForm Noncommercial License 1.0.0.

Uses only Python standard library modules (no pip installs required).

Safe workflow:
  1. Validates the selected backup folder (manifest.json, SHA256, SQLite quick_check).
  2. Strict closed-process check gate: refuses to write while Antigravity,
     language_server, or agy processes are running (NO force option on restore).
  3. Checks installed Antigravity version against the backup version and warns
     before proceeding if versions differ.
  4. Automatically takes a safety rollback backup of the CURRENT (new) install FIRST
     (into pre-restore-safety-yyyyMMdd-HHmmss) — you do NOT need to run Backup manually
     on the new install!
  5. Restores / injects using your chosen mode:
       - replace : Clean Replace (recommended right after formatting PC).
                   Removes stale .db-wal/.db-shm/.db-journal files first, then
                   copies the backed-up stores cleanly. Never overwrites auth files
                   (oauth_creds.json, google_accounts.json) or installation_id.
       - merge   : Safe Merge / Inject (keep new conversations + add old ones).
                   Copies only non-colliding files, merges conversation_summaries.db
                   dynamically over the intersection of schema columns (+ parents & FTS5),
                   and losslessly merges agyhub_summaries_proto.pb by protobuf map key.
  6. Supports Multigravity profiles (profiles/*), legacy antigravity-ide,
     ~/.agents/skills/, config/projects/ (+ smart USERPROFILE path rewrite if username
     changed), and optional plugins/hooks/config files.
  7. Verifies restored SQLite DBs and protobuf structure after writing.

Features a modern dark-mode GUI with large readable text (tkinter) when launched
directly, plus a clean color-coded CLI mode (--cli or any CLI flag).
Supports --dry-run and --target-home <dir> (for isolated testing).
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import hashlib
import json
import os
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
from urllib.parse import quote

SCRIPT_VERSION = "1.1.0"
VERIFIED_AG_VERSION = "2.43.0"
SQLITE_HEADER = b"SQLite format 3\x00"
UUID_RE = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STALE_SQLITE_SUFFIXES = (".db-wal", ".db-shm", ".db-journal")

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

AG_IDE_SUBDIRS = ["conversations", "brain", "html_artifacts", "implicit"]
CONFIG_SUBDIRS_SAFE = ["plugins", "sidecars"]
CONFIG_FILES_SAFE = ["hooks.json", "remote_plugin_sync_state.json"]
CONFIG_FILES_SENSITIVE = ["config.json", "mcp_config.json"]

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
    if not (hasattr(sys.stdout, "isatty") and sys.stdout.isatty()):
        return

    ansi_ok = os.name != "nt"
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h_out = k32.GetStdHandle(-11)
            if h_out and h_out != -1:
                mode = ctypes.c_uint32()
                if k32.GetConsoleMode(h_out, ctypes.byref(mode)):
                    if k32.SetConsoleMode(h_out, mode.value | 0x0004):
                        ansi_ok = True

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


def get_desktop_shortcuts_target(target_home: Path) -> Path:
    """Resolve Desktop/Antigravity Profiles (handles OneDrive Desktop redirection when targeting live home)."""
    live_home = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    if target_home.resolve() == live_home:
        for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            od = os.environ.get(env_key)
            if od and (Path(od) / "Desktop").is_dir():
                return Path(od) / "Desktop" / "Antigravity Profiles"
    return target_home / "Desktop" / "Antigravity Profiles"


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".__ag_write_probe__"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def default_safety_dir(backup_dir: Path, stamp: str) -> Path:
    """Place pre-restore safety backup next to backup folder, or fallback if read-only (e.g. USB/CD)."""
    parent = backup_dir.parent
    if _is_writable_dir(parent):
        return parent / f"pre-restore-safety-{stamp}"
    fallback_root = Path(__file__).resolve().parent / "Backups"
    if _is_writable_dir(fallback_root):
        return fallback_root / f"pre-restore-safety-{stamp}"
    return Path.home() / "Antigravity-Safety-Backups" / f"pre-restore-safety-{stamp}"


def get_running_antigravity_processes() -> list[dict[str, Any]]:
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
                        procs.append({"pid": int(pid_s) if pid_s.isdigit() else pid_s, "name": pname, "path": ""})
        except Exception:
            pass
        return sorted(procs, key=lambda x: (str(x["name"]).lower(), str(x["pid"])))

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
        grouped.setdefault(name, []).append(str(p.get("pid") or "?"))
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


def require_antigravity_closed(non_interactive: bool) -> bool:
    """Strictly require Antigravity to be closed before ANY restore/merge write."""
    while True:
        procs = get_running_antigravity_processes()
        if not procs:
            print(f"{C_GREEN}[OK]{C_RESET} Antigravity is completely closed. Safe to restore.")
            return True

        print(f"\n{C_RED}" + "!" * 72 + f"{C_RESET}")
        print(f"{C_BOLD}{C_RED}STOP: Antigravity MUST BE CLOSED before restoring / injecting!{C_RESET}")
        print(format_running_processes(procs))
        print("\nHow to close cleanly:")
        print("  1. Close all Antigravity / Multigravity windows (File -> Exit).")
        print("  2. Exit Antigravity from the Windows System Tray (near the clock).")
        print("  3. If still listed above, end those exact process(es) in Task Manager.")
        print(f"{C_RED}" + "!" * 72 + f"{C_RESET}")

        if non_interactive:
            print(f"{C_RED}[ABORT]{C_RESET} Antigravity is still running. Nothing was changed.")
            return False

        try:
            choice = input("\nChoose: [R] Re-check after closing  |  [Q] Quit [R]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if choice in ("q", "quit", "exit"):
            print("[CANCELLED] Restore cancelled. Nothing was changed.")
            return False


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

    seen: set[str] = set()
    for exe in candidates:
        key = str(exe).lower()
        if not key or key in seen or not exe.is_file():
            continue
        seen.add(key)
        try:
            size = ctypes.windll.version.GetFileVersionInfoSizeW(str(exe), None)
            if size:
                buf = ctypes.create_string_buffer(size)
                if ctypes.windll.version.GetFileVersionInfoW(str(exe), 0, size, buf):
                    lptr = ctypes.c_void_p()
                    lsize = ctypes.c_uint()
                    if ctypes.windll.version.VerQueryValueW(buf, "\\", ctypes.byref(lptr), ctypes.byref(lsize)):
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
                        if info.dwSignature == 0xFEEF04BD:
                            maj = info.dwFileVersionMS >> 16
                            min_ = info.dwFileVersionMS & 0xFFFF
                            bld = info.dwFileVersionLS >> 16
                            rev = info.dwFileVersionLS & 0xFFFF
                            return f"{maj}.{min_}.{bld}.{rev}" if rev else f"{maj}.{min_}.{bld}"
        except Exception:
            pass
    return "unknown"


# ---------- Lossless protobuf map parser for agyhub_summaries_proto.pb ----------

def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while idx < n:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def _extract_entry_key_uuid(chunk: bytes) -> str | None:
    if not chunk:
        return None
    try:
        tag, i = _read_varint(chunk, 0)
        if (tag >> 3) == 1 and (tag & 7) == 2:
            ln, i = _read_varint(chunk, i)
            end = i + ln
            if end <= len(chunk):
                raw_key = chunk[i:end]
                if UUID_RE.fullmatch(raw_key):
                    return raw_key.decode("ascii")
    except Exception:
        pass
    return None


def parse_agyhub_proto_entries(buf: bytes) -> tuple[bool, list[tuple[bytes, str | None]]]:
    """
    Parse top-level wire records of agyhub_summaries_proto.pb.
    Expected on Antigravity 2.x (v2.43.0): repeated field 1, wire type 2 (map<string, Summary>).
    Returns (ok, [(raw_record_bytes, key_uuid_or_None), ...]).
    """
    entries: list[tuple[bytes, str | None]] = []
    i = 0
    n = len(buf)
    while i < n:
        start = i
        try:
            tag, i = _read_varint(buf, i)
            wtype = tag & 7
            if wtype == 0:
                _, i = _read_varint(buf, i)
                if i > n:
                    return False, []
                entries.append((buf[start:i], None))
            elif wtype == 2:
                ln, i = _read_varint(buf, i)
                end = i + ln
                if end > n:
                    return False, []
                chunk = buf[i:end]
                key_uuid = _extract_entry_key_uuid(chunk) if (tag >> 3) == 1 else None
                entries.append((buf[start:end], key_uuid))
                i = end
            elif wtype == 5:
                i += 4
                if i > n:
                    return False, []
                entries.append((buf[start:i], None))
            elif wtype == 1:
                i += 8
                if i > n:
                    return False, []
                entries.append((buf[start:i], None))
            else:
                return False, []
        except Exception:
            return False, []
    return (i == n), entries


def merge_agyhub_proto_files(live_path: Path, backup_path: Path, logger: Logger) -> dict[str, Any]:
    """Losslessly append missing protobuf map entries from backup into live agyhub_summaries_proto.pb."""
    result: dict[str, Any] = {"ok": False, "live_before": 0, "added": 0, "live_after": 0, "note": ""}
    if not backup_path.is_file():
        result["note"] = "backup proto missing"
        return result
    if not live_path.is_file() or live_path.stat().st_size == 0:
        live_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_path, live_path)
        ok, entries = parse_agyhub_proto_entries(live_path.read_bytes())
        result.update({"ok": ok, "live_before": 0, "added": len(entries), "live_after": len(entries), "note": "copied (live was missing/empty)"})
        return result

    live_bytes = live_path.read_bytes()
    bkp_bytes = backup_path.read_bytes()
    ok_live, live_entries = parse_agyhub_proto_entries(live_bytes)
    ok_bkp, bkp_entries = parse_agyhub_proto_entries(bkp_bytes)
    if not ok_live or not ok_bkp:
        result["note"] = f"protobuf parse failed (ok_live={ok_live}, ok_bkp={ok_bkp}); live file left untouched"
        logger.log(result["note"], "WARN")
        return result

    existing_keys = {k for _, k in live_entries if k is not None}
    to_append: list[bytes] = []
    skipped_unkeyed = 0
    for raw, key in bkp_entries:
        if key is None:
            skipped_unkeyed += 1
            continue
        if key not in existing_keys:
            to_append.append(raw)
            existing_keys.add(key)

    merged = live_bytes + b"".join(to_append)
    ok_merged, merged_entries = parse_agyhub_proto_entries(merged)
    if not ok_merged or len(merged_entries) != len(live_entries) + len(to_append):
        result["note"] = "merged protobuf validation failed; live file left untouched"
        logger.log(result["note"], "ERROR")
        return result

    tmp_path = live_path.with_suffix(".pb.tmp")
    tmp_path.write_bytes(merged)
    tmp_path.replace(live_path)

    note = f"merged cleanly ({skipped_unkeyed} unkeyed entries skipped)" if skipped_unkeyed else "merged cleanly"
    result.update(
        {
            "ok": True,
            "live_before": len(live_entries),
            "added": len(to_append),
            "live_after": len(merged_entries),
            "note": note,
        }
    )
    return result


# ---------- SQLite safe helpers ----------

def sqlite_quick_check(db_path: Path) -> tuple[bool, str]:
    if not db_path.is_file() or not is_sqlite_file(db_path):
        return False, "missing or not SQLite"
    try:
        wal = Path(str(db_path) + "-wal")
        has_wal = wal.is_file() and wal.stat().st_size > 0
        suffix = "?mode=ro" if has_wal else "?mode=ro&immutable=1"
        conn = sqlite3.connect(db_path.resolve().as_uri() + suffix, uri=True)
        res = [str(r[0]) for r in conn.execute("PRAGMA quick_check").fetchall()]
        conn.close()
        ok = res == ["ok"]
        return ok, "ok" if ok else "; ".join(res[:5])
    except Exception as exc:
        return False, str(exc)


def sqlite_safe_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not is_sqlite_file(src):
        shutil.copy2(src, dst)
        return
    if dst.exists():
        dst.unlink()
    sconn = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    dconn = sqlite3.connect(str(dst), timeout=30.0)
    try:
        sconn.backup(dconn)
        dconn.commit()
    finally:
        dconn.close()
        sconn.close()


def remove_stale_wal_sidecars(db_path: Path) -> int:
    removed = 0
    for suf in ("-wal", "-shm", "-journal"):
        sc = Path(str(db_path) + suf)
        if sc.is_file():
            try:
                sc.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def merge_summaries_db(live_db: Path, backup_db: Path, logger: Logger) -> dict[str, Any]:
    """
    Merge missing rows from backup conversation_summaries.db into live conversation_summaries.db.
    Handles schema evolution by intersecting column names dynamically.
    """
    res: dict[str, Any] = {
        "ok": False,
        "summaries_inserted": 0,
        "parents_inserted": 0,
        "fts_inserted": 0,
        "quick_check": None,
        "fts_integrity": None,
    }
    if not backup_db.is_file() or not is_sqlite_file(backup_db):
        res["error"] = "backup conversation_summaries.db missing or invalid"
        return res

    if not live_db.is_file() or live_db.stat().st_size == 0:
        live_db.parent.mkdir(parents=True, exist_ok=True)
        remove_stale_wal_sidecars(live_db)
        shutil.copy2(backup_db, live_db)
        ok, msg = sqlite_quick_check(live_db)
        res.update({"ok": ok, "quick_check": msg, "note": "copied (live was missing/empty)"})
        return res

    lconn = sqlite3.connect(str(live_db), timeout=30.0)
    bconn = sqlite3.connect(backup_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
    try:
        live_tables = {r[0] for r in lconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        bkp_tables = {r[0] for r in bconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "conversation_summaries" not in live_tables or "conversation_summaries" not in bkp_tables:
            res["error"] = "conversation_summaries table missing in live or backup DB"
            return res

        live_cols = [r[1] for r in lconn.execute("PRAGMA table_info(conversation_summaries)")]
        bkp_cols = [r[1] for r in bconn.execute("PRAGMA table_info(conversation_summaries)")]
        common_cols = [c for c in live_cols if c in bkp_cols]
        if "conversation_id" not in common_cols:
            res["error"] = "conversation_id column missing"
            return res

        existing_cids = {r[0] for r in lconn.execute("SELECT conversation_id FROM conversation_summaries")}
        col_sql = ", ".join(f"`{c}`" for c in common_cols)
        placeholders = ", ".join("?" for _ in common_cols)
        cid_idx = common_cols.index("conversation_id")

        rows_to_insert = []
        inserted_cids: set[str] = set()
        for row in bconn.execute(f"SELECT {col_sql} FROM conversation_summaries"):
            cid = row[cid_idx]
            if cid not in existing_cids:
                rows_to_insert.append(row)
                inserted_cids.add(cid)

        lconn.execute("BEGIN")
        if rows_to_insert:
            lconn.executemany(
                f"INSERT OR IGNORE INTO conversation_summaries ({col_sql}) VALUES ({placeholders})",
                rows_to_insert,
            )
            res["summaries_inserted"] = len(rows_to_insert)

        # conversation_parents
        if "conversation_parents" in live_tables and "conversation_parents" in bkp_tables:
            lp_cols = [r[1] for r in lconn.execute("PRAGMA table_info(conversation_parents)")]
            bp_cols = [r[1] for r in bconn.execute("PRAGMA table_info(conversation_parents)")]
            cp_cols = [c for c in lp_cols if c in bp_cols]
            if cp_cols and "conversation_id" in cp_cols:
                existing_p = {r[0] for r in lconn.execute("SELECT conversation_id FROM conversation_parents")}
                pc_sql = ", ".join(f"`{c}`" for c in cp_cols)
                pp_sql = ", ".join("?" for _ in cp_cols)
                p_idx = cp_cols.index("conversation_id")
                p_rows = [r for r in bconn.execute(f"SELECT {pc_sql} FROM conversation_parents") if r[p_idx] not in existing_p]
                if p_rows:
                    lconn.executemany(
                        f"INSERT OR IGNORE INTO conversation_parents ({pc_sql}) VALUES ({pp_sql})",
                        p_rows,
                    )
                    res["parents_inserted"] = len(p_rows)

        # conversations_fts (only rows belonging to newly inserted conversation_ids)
        if inserted_cids and "conversations_fts" in live_tables and "conversations_fts" in bkp_tables:
            lf_cols = [r[1] for r in lconn.execute("PRAGMA table_info(conversations_fts)")]
            bf_cols = [r[1] for r in bconn.execute("PRAGMA table_info(conversations_fts)")]
            cf_cols = [c for c in lf_cols if c in bf_cols]
            if cf_cols and "conversation_id" in cf_cols:
                fc_sql = ", ".join(f"`{c}`" for c in cf_cols)
                fp_sql = ", ".join("?" for _ in cf_cols)
                f_idx = cf_cols.index("conversation_id")
                existing_fts_cids = {r[0] for r in lconn.execute("SELECT DISTINCT conversation_id FROM conversations_fts")}
                fts_rows = [
                    r for r in bconn.execute(f"SELECT {fc_sql} FROM conversations_fts")
                    if r[f_idx] in inserted_cids and r[f_idx] not in existing_fts_cids
                ]
                if fts_rows:
                    lconn.executemany(
                        f"INSERT INTO conversations_fts ({fc_sql}) VALUES ({fp_sql})",
                        fts_rows,
                    )
                    res["fts_inserted"] = len(fts_rows)

        lconn.commit()

        qc = [str(r[0]) for r in lconn.execute("PRAGMA quick_check").fetchall()]
        res["quick_check"] = "ok" if qc == ["ok"] else "; ".join(qc[:5])
        fts_ok = True
        if "conversations_fts" in live_tables:
            try:
                lconn.execute("INSERT INTO conversations_fts(conversations_fts) VALUES('integrity-check')")
                res["fts_integrity"] = "ok"
            except Exception as exc:
                fts_ok = False
                res["fts_integrity"] = str(exc)
                logger.log(f"FTS5 integrity-check warning: {exc}", "WARN")
        res["ok"] = (qc == ["ok"]) and fts_ok
        return res
    except Exception as exc:
        try:
            lconn.rollback()
        except Exception:
            pass
        res["error"] = str(exc)
        logger.log(f"ERROR merging conversation_summaries.db: {exc}", "ERROR")
        return res
    finally:
        bconn.close()
        lconn.close()


# ---------- Safety backup of the CURRENT (new) install ----------

def safety_backup_gemini(src_gemini: Path, dst_root: Path, logger: Logger, include_ide: bool) -> int:
    """Create a rollback safety copy of the current live .gemini before overwriting/merging."""
    if not src_gemini.is_dir():
        return 0
    files_copied = 0
    ag_src = src_gemini / "antigravity"
    if ag_src.is_dir():
        ag_dst = dst_root / "antigravity"
        ag_dst.mkdir(parents=True, exist_ok=True)
        sdb = ag_src / "conversation_summaries.db"
        if sdb.is_file():
            sqlite_safe_copy(sdb, ag_dst / "conversation_summaries.db")
            files_copied += 1
        for pb in ag_src.glob("agyhub_summaries_proto.pb*"):
            if pb.is_file():
                shutil.copy2(pb, ag_dst / pb.name)
                files_copied += 1
        conv_src = ag_src / "conversations"
        if conv_src.is_dir():
            (ag_dst / "conversations").mkdir(parents=True, exist_ok=True)
            for db in sorted(conv_src.glob("*.db")):
                sqlite_safe_copy(db, ag_dst / "conversations" / db.name)
                files_copied += 1
        for sub in AG_SUBDIRS:
            ss = ag_src / sub
            if ss.is_dir():
                for root, _, files in os.walk(ss):
                    cur = Path(root)
                    rel = cur.relative_to(ss)
                    td = ag_dst / sub / rel
                    td.mkdir(parents=True, exist_ok=True)
                    for f in files:
                        if f.lower().endswith(".lock"):
                            continue
                        shutil.copy2(cur / f, td / f)
                        files_copied += 1
    cfg_src = src_gemini / "config"
    if cfg_src.is_dir():
        cfg_dst = dst_root / "config"
        for sub in ("projects", "plugins", "sidecars"):
            ss = cfg_src / sub
            if ss.is_dir():
                shutil.copytree(ss, cfg_dst / sub, dirs_exist_ok=True)
                files_copied += sum(len(fs) for _, _, fs in os.walk(ss))
        for fn in CONFIG_FILES_SAFE + CONFIG_FILES_SENSITIVE:
            fp = cfg_src / fn
            if fp.is_file():
                cfg_dst.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, cfg_dst / fn)
                files_copied += 1
    if include_ide and (src_gemini / "antigravity-ide").is_dir():
        ide_src = src_gemini / "antigravity-ide"
        ide_dst = dst_root / "antigravity-ide"
        for sub in AG_IDE_SUBDIRS:
            ss = ide_src / sub
            if ss.is_dir():
                if sub == "conversations":
                    (ide_dst / sub).mkdir(parents=True, exist_ok=True)
                    for db in sorted(ss.glob("*.db")):
                        sqlite_safe_copy(db, ide_dst / sub / db.name)
                        files_copied += 1
                else:
                    shutil.copytree(ss, ide_dst / sub, dirs_exist_ok=True)
                    files_copied += sum(len(fs) for _, _, fs in os.walk(ss))
    return files_copied


# ---------- Copy helpers for restore / merge ----------

def copy_tree_mode(src: Path, dst: Path, mode: str, stats: dict[str, int]) -> None:
    if not src.is_dir():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for root, _, files in os.walk(src):
        cur = Path(root)
        rel = cur.relative_to(src)
        td = dst / rel
        td.mkdir(parents=True, exist_ok=True)
        for fname in files:
            low = fname.lower()
            if low.endswith(STALE_SQLITE_SUFFIXES) or low.endswith(".lock"):
                continue
            sp = cur / fname
            dp = td / fname
            if mode == "merge" and dp.exists():
                stats["skipped_existing"] += 1
                continue
            shutil.copy2(sp, dp)
            stats["copied"] += 1


def rewrite_project_uris_if_needed(
    projects_dir: Path,
    old_userprofile: str,
    new_userprofile: str,
    logger: Logger,
    dry_run: bool = False,
) -> int:
    """
    Update folderUri / path entries in config/projects/*.json if Windows username changed.
    Preserves matched drive-letter case and colon encoding (e.g. file:///c%3A/... stays c%3A).
    """
    if not projects_dir.is_dir() or not old_userprofile:
        return 0
    old_norm = old_userprofile.rstrip("\\/").replace("\\", "/")
    new_norm = new_userprofile.rstrip("\\/").replace("\\", "/")
    if old_norm.lower() == new_norm.lower():
        return 0

    m_old = re.match(r"^([A-Za-z]):(/.*)$", old_norm)
    m_new = re.match(r"^([A-Za-z]):(/.*)$", new_norm)

    def _build_patterns() -> list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]]:
        pats: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = []
        boundary = r"(?=$|[/\\\"'\s])"
        if m_old and m_new:
            od, orest = m_old.group(1), m_old.group(2)
            nd, nrest = m_new.group(1), m_new.group(2)
            # Forward-slash URIs: file:///c:/Users/Old OR file:///c%3A/Users/Old
            ore_enc = quote(orest, safe="/")
            nre_enc = quote(nrest, safe="/")
            uri_pat = re.compile(
                rf"({re.escape(od)})(:|%3[Aa])({re.escape(orest)}|{re.escape(ore_enc)}){boundary}",
                re.IGNORECASE,
            )

            def _uri_repl(m: re.Match[str]) -> str:
                matched_drive, matched_sep, matched_rest = m.group(1), m.group(2), m.group(3)
                out_drive = nd.lower() if matched_drive.islower() else nd.upper()
                out_rest = nre_enc if ("%20" in matched_rest or "%" in matched_rest) else nrest
                return f"{out_drive}{matched_sep}{out_rest}"

            pats.append((uri_pat, _uri_repl))

            # JSON-escaped Windows backslash paths: C:\\Users\\Old
            old_segs = [s for s in orest.split("/") if s]
            new_segs = [s for s in nrest.split("/") if s]
            bs_sep = r"\\"
            bs_old_expr = re.escape(bs_sep) + re.escape(bs_sep).join(re.escape(s) for s in old_segs)
            bs_new_rest = bs_sep + bs_sep.join(new_segs)
            bs_pat = re.compile(rf"({re.escape(od)}):({bs_old_expr}){boundary}", re.IGNORECASE)

            def _bs_repl(m: re.Match[str]) -> str:
                matched_drive = m.group(1)
                out_drive = nd.lower() if matched_drive.islower() else nd.upper()
                return f"{out_drive}:{bs_new_rest}"

            pats.append((bs_pat, _bs_repl))
        else:
            old_enc = quote(old_norm, safe="/")
            new_enc = quote(new_norm, safe="/")
            pats.append((re.compile(re.escape(old_norm) + boundary, re.IGNORECASE), lambda _m, r=new_norm: r))
            pats.append((re.compile(re.escape(old_enc) + boundary, re.IGNORECASE), lambda _m, r=new_enc: r))
        return pats

    patterns = _build_patterns()
    updated_files = 0
    for jf in sorted(projects_dir.glob("*.json")):
        txt = jf.read_text(encoding="utf-8", errors="replace")
        new_txt = txt
        for pat, repl in patterns:
            new_txt = pat.sub(repl, new_txt)
        if new_txt != txt:
            updated_files += 1
            if not dry_run:
                jf.write_text(new_txt, encoding="utf-8")
            logger.log(f"Updated USERPROFILE path in project file: {jf.name}")
    return updated_files


def restore_one_gemini_home(
    bkp_root: Path,
    dst_gemini: Path,
    mode: str,
    label: str,
    logger: Logger,
    with_config: bool,
    with_config_secrets: bool,
    with_ide: bool,
    old_userprofile: str,
    new_userprofile: str,
    rewrite_paths: bool,
) -> dict[str, Any]:
    stats = {"copied": 0, "skipped_existing": 0, "wal_removed": 0}
    bkp_ag = bkp_root / "antigravity"
    dst_ag = dst_gemini / "antigravity"
    dst_ag.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"label": label, "mode": mode, "stats": stats}

    if mode == "replace":
        dst_conv = dst_ag / "conversations"
        if dst_conv.is_dir():
            for db in dst_conv.glob("*.db"):
                stats["wal_removed"] += remove_stale_wal_sidecars(db)
        stats["wal_removed"] += remove_stale_wal_sidecars(dst_ag / "conversation_summaries.db")

        if (bkp_ag / "conversations").is_dir():
            if dst_conv.exists():
                shutil.rmtree(dst_conv)
            copy_tree_mode(bkp_ag / "conversations", dst_conv, "replace", stats)

        bkp_sdb = bkp_ag / "conversation_summaries.db"
        if bkp_sdb.is_file():
            shutil.copy2(bkp_sdb, dst_ag / "conversation_summaries.db")
            stats["copied"] += 1
        for pb in sorted(bkp_ag.glob("agyhub_summaries_proto.pb*")):
            if pb.is_file():
                shutil.copy2(pb, dst_ag / pb.name)
                stats["copied"] += 1

        # Keeps auth/state/installation_id untouched!
        for sub in AG_SUBDIRS:
            src_sub = bkp_ag / sub
            if src_sub.is_dir():
                dst_sub = dst_ag / sub
                if dst_sub.exists():
                    shutil.rmtree(dst_sub)
                copy_tree_mode(src_sub, dst_sub, "replace", stats)
    else:
        copy_tree_mode(bkp_ag / "conversations", dst_ag / "conversations", "merge", stats)
        for sub in AG_SUBDIRS:
            copy_tree_mode(bkp_ag / sub, dst_ag / sub, "merge", stats)

        sdb_res = merge_summaries_db(dst_ag / "conversation_summaries.db", bkp_ag / "conversation_summaries.db", logger)
        report["summaries_merge"] = sdb_res
        logger.log(
            f"[{label}] summaries DB merge: +{sdb_res['summaries_inserted']} rows, "
            f"+{sdb_res['parents_inserted']} parents, +{sdb_res['fts_inserted']} FTS rows "
            f"(quick_check={sdb_res['quick_check']}, fts={sdb_res['fts_integrity']})"
        )

        pb_res = merge_agyhub_proto_files(dst_ag / "agyhub_summaries_proto.pb", bkp_ag / "agyhub_summaries_proto.pb", logger)
        report["proto_merge"] = pb_res
        logger.log(
            f"[{label}] agyhub proto merge: {pb_res['live_before']} -> {pb_res['live_after']} "
            f"(+{pb_res['added']} added; {pb_res['note']})"
        )

    bkp_proj = bkp_root / "config" / "projects"
    dst_proj = dst_gemini / "config" / "projects"
    if bkp_proj.is_dir():
        copy_tree_mode(bkp_proj, dst_proj, "merge" if mode == "merge" else "replace", stats)
        if rewrite_paths:
            report["project_paths_rewritten"] = rewrite_project_uris_if_needed(
                dst_proj, old_userprofile, new_userprofile, logger
            )

    if with_config and (bkp_root / "config").is_dir():
        dst_cfg = dst_gemini / "config"
        for sub in CONFIG_SUBDIRS_SAFE:
            copy_tree_mode(bkp_root / "config" / sub, dst_cfg / sub, "merge" if mode == "merge" else "replace", stats)
        for fn in CONFIG_FILES_SAFE:
            fp = bkp_root / "config" / fn
            dp = dst_cfg / fn
            if fp.is_file() and (mode == "replace" or not dp.exists()):
                dst_cfg.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dp)
                stats["copied"] += 1
        if with_config_secrets:
            for fn in CONFIG_FILES_SENSITIVE:
                fp = bkp_root / "config" / fn
                dp = dst_cfg / fn
                if fp.is_file() and (mode == "replace" or not dp.exists()):
                    dst_cfg.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dp)
                    stats["copied"] += 1

    if with_ide and (bkp_root / "antigravity-ide").is_dir():
        dst_ide = dst_gemini / "antigravity-ide"
        for sub in AG_IDE_SUBDIRS:
            src_sub = bkp_root / "antigravity-ide" / sub
            dst_sub = dst_ide / sub
            if src_sub.is_dir():
                if mode == "replace" and dst_sub.exists():
                    shutil.rmtree(dst_sub)
                copy_tree_mode(src_sub, dst_sub, mode, stats)

    qc_ok, qc_msg = sqlite_quick_check(dst_ag / "conversation_summaries.db")
    report["post_summaries_quick_check"] = qc_msg
    if (dst_ag / "agyhub_summaries_proto.pb").is_file():
        pb_ok, pb_entries = parse_agyhub_proto_entries((dst_ag / "agyhub_summaries_proto.pb").read_bytes())
        report["post_proto_ok"] = pb_ok
        report["post_proto_entries"] = len(pb_entries)
    merge_ok = True
    if "summaries_merge" in report:
        merge_ok = bool(report["summaries_merge"].get("ok"))
    if "proto_merge" in report:
        merge_ok = merge_ok and bool(report["proto_merge"].get("ok"))
    report["ok"] = qc_ok and report.get("post_proto_ok", True) and merge_ok
    return report


def backup_has_safe_config(backup_dir: Path) -> bool:
    cfg = backup_dir / "config"
    return any((cfg / s).is_dir() for s in CONFIG_SUBDIRS_SAFE) or any((cfg / f).is_file() for f in CONFIG_FILES_SAFE)


def backup_has_config_secrets(backup_dir: Path) -> bool:
    cfg = backup_dir / "config"
    return any((cfg / f).is_file() for f in CONFIG_FILES_SENSITIVE)


def validate_backup_source(
    backup_dir: Path,
    skip_verify: bool,
    log_cb: LogCallback | None = None,
) -> tuple[bool, dict[str, Any], str]:
    emit = (lambda msg, lvl="INFO": log_cb(msg, lvl)) if log_cb else (lambda msg, lvl="INFO": print(msg, flush=True))
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        msg = f"manifest.json not found in: {backup_dir}"
        emit(f"ERROR: {msg}", "ERROR")
        return False, {}, msg
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not (backup_dir / "antigravity" / "conversation_summaries.db").is_file():
        msg = "Backup is missing antigravity/conversation_summaries.db"
        emit(f"ERROR: {msg}", "ERROR")
        return False, manifest, msg
    if skip_verify:
        emit("[NOTE] Skipping pre-restore checksum/quick_check verification (--skip-verify).", "WARN")
        return True, manifest, "Skipped verification"

    checks = manifest.get("sha256_checks", {})
    emit(f"Validating backup integrity ({len(checks)} SHA256 checksums)...", "INFO")
    for rel, expected in checks.items():
        fp = backup_dir / rel
        if not fp.is_file():
            msg = f"Missing file in backup: {rel}"
            emit(f"ERROR: {msg}", "ERROR")
            return False, manifest, msg
        if sha256_file(fp) != expected:
            msg = f"SHA256 mismatch in backup: {rel}"
            emit(f"ERROR: {msg}", "ERROR")
            return False, manifest, msg

    qc_ok, qc_msg = sqlite_quick_check(backup_dir / "antigravity" / "conversation_summaries.db")
    if not qc_ok:
        msg = f"Backup conversation_summaries.db failed quick_check: {qc_msg}"
        emit(f"ERROR: {msg}", "ERROR")
        return False, manifest, msg
    emit("[OK] Backup integrity verified.", "OK")
    return True, manifest, f"Verified ({len(checks)} checksums + quick_check OK)"


def execute_restore(
    backup_dir: Path,
    manifest: dict[str, Any],
    target_home: Path,
    safety_dir: Path,
    mode: str,
    with_profiles: bool,
    with_shortcuts: bool,
    with_ide: bool,
    with_skills: bool,
    with_config: bool,
    with_config_secrets: bool,
    rewrite_paths: bool,
    log_cb: LogCallback | None = None,
    progress_cb: ProgressCallback | None = None,
    print_stdout: bool = True,
) -> tuple[int, list[dict[str, Any]]]:
    """Core restore engine shared by both GUI and CLI modes."""
    dst_gemini = target_home / ".gemini"
    old_userprofile = manifest.get("original_userprofile", "")
    profs = manifest.get("multigravity_profiles", [])

    safety_dir.mkdir(parents=True, exist_ok=True)
    logger = Logger(safety_dir / "restore.log", callback=log_cb, print_stdout=print_stdout)

    def set_progress(label: str, pct: float) -> None:
        if progress_cb:
            try:
                progress_cb(label, pct)
            except Exception:
                pass

    logger.log(f"Starting restore v{SCRIPT_VERSION} (mode={mode}) from {backup_dir} -> {target_home}")

    set_progress("Step 1/3: Taking automatic safety rollback backup...", 0.12)
    logger.log(f"Step 1/3: Taking automatic safety backup of current install -> {safety_dir}")
    copied_safety = safety_backup_gemini(dst_gemini, safety_dir / "main", logger, include_ide=with_ide)
    if with_profiles and profs:
        for p in profs:
            p_live_gem = target_home / "AntigravityProfiles" / p["label"] / ".gemini"
            if p_live_gem.is_dir():
                copied_safety += safety_backup_gemini(
                    p_live_gem, safety_dir / "profiles" / p["label"], logger, include_ide=False
                )
    (safety_dir / "SAFETY_BACKUP_INFO.txt").write_text(
        f"Pre-restore safety backup created at {now_local_str()}\n"
        f"Original target home: {target_home}\n"
        f"Files saved: {copied_safety}\n"
        f"Restore source was: {backup_dir}\n"
        f"Restore mode was: {mode}\n"
        "Keep this folder until you confirm every restored conversation works after restarting Antigravity.\n",
        encoding="utf-8",
    )
    logger.log(f"Safety backup complete ({copied_safety} files saved).", "OK")

    set_progress(f"Step 2/3: Restoring Main profile ({mode})...", 0.42)
    logger.log(f"Step 2/3: Restoring Main profile ({mode})...")
    reports: list[dict[str, Any]] = []
    main_rep = restore_one_gemini_home(
        bkp_root=backup_dir,
        dst_gemini=dst_gemini,
        mode=mode,
        label="Main",
        logger=logger,
        with_config=with_config,
        with_config_secrets=with_config_secrets,
        with_ide=with_ide,
        old_userprofile=old_userprofile,
        new_userprofile=str(target_home),
        rewrite_paths=rewrite_paths,
    )
    reports.append(main_rep)

    if with_skills and (backup_dir / "agents_skills").is_dir():
        sk_stats = {"copied": 0, "skipped_existing": 0}
        copy_tree_mode(backup_dir / "agents_skills", target_home / ".agents" / "skills", mode, sk_stats)
        logger.log(f"Restored ~/.agents/skills/: copied={sk_stats['copied']}, skipped={sk_stats['skipped_existing']}")

    if with_profiles and profs:
        for idx, p in enumerate(profs, start=1):
            plabel = p["label"]
            bkp_p = backup_dir / "profiles" / plabel
            if not bkp_p.is_dir():
                continue
            set_progress(
                f"Step 2/3: Restoring Multigravity profile '{plabel}' ({idx}/{len(profs)})...",
                0.55 + 0.35 * (idx / len(profs)),
            )
            dst_p_gem = target_home / "AntigravityProfiles" / plabel / ".gemini"
            logger.log(f"Restoring Multigravity profile '{plabel}' ({mode})...")
            prep = restore_one_gemini_home(
                bkp_root=bkp_p,
                dst_gemini=dst_p_gem,
                mode=mode,
                label=plabel,
                logger=logger,
                with_config=with_config,
                with_config_secrets=with_config_secrets,
                with_ide=False,
                old_userprofile=old_userprofile,
                new_userprofile=str(target_home),
                rewrite_paths=rewrite_paths,
            )
            reports.append(prep)

    if with_shortcuts and (backup_dir / "reference" / "multigravity_shortcuts").is_dir():
        sc_stats = {"copied": 0, "skipped_existing": 0}
        sc_target = get_desktop_shortcuts_target(target_home)
        copy_tree_mode(
            backup_dir / "reference" / "multigravity_shortcuts",
            sc_target,
            "merge" if mode == "merge" else "replace",
            sc_stats,
        )
        logger.log(f"Restored Multigravity Desktop shortcuts to {sc_target}: {sc_stats['copied']} file(s)")

    all_ok = all(r.get("ok") for r in reports)
    set_progress(
        "Step 3/3: Restore complete — all checks passed!" if all_ok else "Step 3/3: Completed with warnings.",
        1.0,
    )
    logger.log("Restore finished cleanly." if all_ok else "Restore completed with warnings — review summary.", "OK" if all_ok else "WARN")
    return (0 if all_ok else 2), reports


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


def launch_restore_gui() -> int:
    _enable_dpi_awareness()
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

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
    DANGER = "#EF4444"
    DANGER_BG = "#450A0A"
    OK_BG = "#052E16"

    FONT_TITLE = ("Segoe UI", 19, "bold")
    FONT_H2 = ("Segoe UI", 12, "bold")
    FONT_BODY = ("Segoe UI", 11)
    FONT_BTN = ("Segoe UI", 12, "bold")
    FONT_BTN_SM = ("Segoe UI", 11, "bold")
    FONT_MONO = ("Consolas", 11)

    target_home = Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    installed_ver = detect_antigravity_version()
    script_dir = Path(__file__).resolve().parent
    default_backups_dir = script_dir / "Backups"

    root = tk.Tk()
    root.title(f"Antigravity Restore & Injection Tool  v{SCRIPT_VERSION}")
    root.configure(bg=BG)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    win_w, win_h = min(1000, max(800, sw - 60)), min(820, max(640, sh - 90))
    root.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{max(10, (sh - win_h) // 2 - 20)}")
    root.minsize(800, 640)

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
    state: dict[str, Any] = {
        "busy": False,
        "backup_dir": None,
        "manifest": None,
        "verified": False,
        "safety_dir": None,
    }

    def make_card(parent: tk.Misc, pady: tuple[int, int] = (0, 10)) -> tk.Frame:
        f = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=16, pady=11)
        f.pack(fill="x", pady=pady)
        return f

    outer = tk.Frame(root, bg=BG, padx=20, pady=14)
    outer.pack(fill="both", expand=True)

    # Header
    hdr = tk.Frame(outer, bg=BG)
    hdr.pack(fill="x", pady=(0, 8))
    tk.Label(hdr, text="Antigravity Restore Tool", font=FONT_TITLE, bg=BG, fg=TEXT).pack(side="left")
    ver_fg = SUCCESS if installed_ver == VERIFIED_AG_VERSION else WARN
    tk.Label(
        hdr,
        text=f"v{SCRIPT_VERSION}  |  Installed AG: {installed_ver}",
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
        text=(
            "You do NOT need to run Backup manually on a fresh install — this tool automatically saves a rollback "
            "safety backup first and keeps your new login/auth files untouched."
        ),
        font=FONT_BODY,
        bg=BG,
        fg=MUTED,
        anchor="w",
        wraplength=940,
        justify="left",
    ).pack(fill="x", pady=(0, 10))

    # Strict Closed-Process Status Card
    proc_card = make_card(outer)
    proc_top = tk.Frame(proc_card, bg=CARD)
    proc_top.pack(fill="x")
    proc_status_lbl = tk.Label(proc_top, text="Checking whether Antigravity is running...", font=FONT_H2, bg=CARD, fg=MUTED, anchor="w")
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
        pady=5,
        cursor="hand2",
    )
    refresh_btn.pack(side="right")
    proc_detail_lbl = tk.Label(proc_card, text="", font=FONT_BODY, bg=CARD, fg=SUBTLE, justify="left", anchor="w", wraplength=900)
    proc_detail_lbl.pack(fill="x", pady=(4, 0))

    # Backup Folder Card
    bkp_card = make_card(outer)
    tk.Label(bkp_card, text="1. Select Your Backup Folder (backup-YYYYMMDD-HHMMSS)", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x", pady=(0, 5))
    bkp_row = tk.Frame(bkp_card, bg=CARD)
    bkp_row.pack(fill="x")
    bkp_var = tk.StringVar(value="")
    bkp_entry = tk.Entry(
        bkp_row,
        textvariable=bkp_var,
        font=FONT_BODY,
        bg=INPUT_BG,
        fg=TEXT,
        insertbackground=TEXT,
        relief="flat",
        highlightbackground=BORDER,
        highlightthickness=1,
    )
    bkp_entry.pack(side="left", fill="x", expand=True, ipady=7, padx=(0, 8))

    bkp_info_lbl = tk.Label(
        bkp_card,
        text="Click Browse... to select a backup folder and inspect its integrity.",
        font=FONT_BODY,
        bg=CARD,
        fg=SUBTLE,
        justify="left",
        anchor="w",
        wraplength=920,
    )
    bkp_info_lbl.pack(fill="x", pady=(6, 0))

    # Mode Selection Card
    mode_card = make_card(outer)
    tk.Label(mode_card, text="2. Choose Restore Mode", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x", pady=(0, 4))
    mode_var = tk.StringVar(value="replace")
    tk.Radiobutton(
        mode_card,
        text="Clean Replace (recommended right after formatting PC) — restores backup cleanly while keeping fresh login/auth",
        variable=mode_var,
        value="replace",
        font=FONT_BODY,
        bg=CARD,
        fg=TEXT,
        selectcolor=INPUT_BG,
        activebackground=CARD,
        activeforeground=TEXT,
        anchor="w",
        wraplength=860,
        justify="left",
    ).pack(fill="x", pady=2)
    tk.Radiobutton(
        mode_card,
        text="Safe Merge / Inject — keeps new chats on this install and merges your backed-up conversations on top",
        variable=mode_var,
        value="merge",
        font=FONT_BODY,
        bg=CARD,
        fg=TEXT,
        selectcolor=INPUT_BG,
        activebackground=CARD,
        activeforeground=TEXT,
        anchor="w",
        wraplength=860,
        justify="left",
    ).pack(fill="x", pady=2)

    # Extras Card
    opt_card = make_card(outer)
    tk.Label(opt_card, text="3. Optional Items to Restore", font=FONT_H2, bg=CARD, fg=ACCENT, anchor="w").pack(fill="x", pady=(0, 4))
    grid = tk.Frame(opt_card, bg=CARD)
    grid.pack(fill="x")

    with_profiles_var = tk.BooleanVar(value=False)
    with_shortcuts_var = tk.BooleanVar(value=False)
    with_skills_var = tk.BooleanVar(value=False)
    with_ide_var = tk.BooleanVar(value=False)
    with_config_var = tk.BooleanVar(value=False)
    with_secrets_var = tk.BooleanVar(value=False)
    rewrite_paths_var = tk.BooleanVar(value=False)

    def mk_chk(r: int, c: int, text: str, var: tk.BooleanVar, span: int = 1) -> tk.Checkbutton:
        cb = tk.Checkbutton(
            grid,
            text=text,
            variable=var,
            state="disabled",
            font=FONT_BODY,
            bg=CARD,
            fg=TEXT,
            disabledforeground=SUBTLE,
            selectcolor=INPUT_BG,
            activebackground=CARD,
            activeforeground=TEXT,
            anchor="w",
        )
        cb.grid(row=r, column=c, columnspan=span, sticky="w", padx=(0, 22), pady=2)
        return cb

    chk_profiles = mk_chk(0, 0, "Multigravity profiles", with_profiles_var)
    chk_shortcuts = mk_chk(0, 1, "Multigravity Desktop shortcuts", with_shortcuts_var)
    chk_skills = mk_chk(1, 0, "Custom skills (~/.agents/skills/)", with_skills_var)
    chk_ide = mk_chk(1, 1, "Legacy antigravity-ide", with_ide_var)
    chk_config = mk_chk(2, 0, "Plugins, sidecars & hooks.json", with_config_var)
    chk_secrets = mk_chk(2, 1, "config.json & mcp_config.json (review first)", with_secrets_var)
    chk_rewrite = mk_chk(3, 0, "Rewrite project folderUri paths if Windows username changed", rewrite_paths_var, span=2)

    # Action Buttons
    btn_row = tk.Frame(outer, bg=BG)
    btn_row.pack(fill="x", pady=(4, 10))

    restore_btn = tk.Button(
        btn_row,
        text="▶   Start Restore",
        font=FONT_BTN,
        bg=SUCCESS_DARK,
        fg=TEXT,
        activebackground=SUCCESS,
        activeforeground="#052E16",
        relief="flat",
        padx=24,
        pady=10,
        cursor="hand2",
        state="disabled",
    )
    restore_btn.pack(side="left", padx=(0, 10))

    def open_safety_folder() -> None:
        sd = state.get("safety_dir")
        if sd and Path(sd).exists() and os.name == "nt":
            os.startfile(str(sd))  # type: ignore[attr-defined]

    safety_btn = tk.Button(
        btn_row,
        text="📂  Open Safety Backup",
        font=FONT_BTN_SM,
        bg="#334155",
        fg=TEXT,
        activebackground="#475569",
        activeforeground=TEXT,
        relief="flat",
        padx=16,
        pady=10,
        cursor="hand2",
        state="disabled",
        command=open_safety_folder,
    )
    safety_btn.pack(side="left")

    # Progress & Log
    prog_lbl = tk.Label(outer, text="Select a backup folder to begin.", font=FONT_BODY, bg=BG, fg=MUTED, anchor="w")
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
        height=9,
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

    def set_busy(flag: bool) -> None:
        state["busy"] = flag
        st = "disabled" if flag else "normal"
        browse_btn.configure(state=st)
        refresh_btn.configure(state=st)
        restore_btn.configure(state="normal" if (not flag and state["verified"]) else "disabled")

    def refresh_processes_async() -> None:
        proc_status_lbl.configure(text="Checking running processes...", fg=MUTED)

        def worker() -> None:
            msg_q.put(("procs", get_running_antigravity_processes()))

        threading.Thread(target=worker, daemon=True).start()

    def apply_procs_ui(procs: list[dict[str, Any]]) -> None:
        if not procs:
            proc_card.configure(bg=OK_BG, highlightbackground=SUCCESS)
            proc_top.configure(bg=OK_BG)
            proc_status_lbl.configure(text="✓  Antigravity is completely closed — safe to restore.", bg=OK_BG, fg=SUCCESS)
            proc_detail_lbl.configure(text="No Antigravity, language_server, or agy processes detected.", bg=OK_BG, fg=MUTED)
        else:
            proc_card.configure(bg=DANGER_BG, highlightbackground=DANGER)
            proc_top.configure(bg=DANGER_BG)
            proc_status_lbl.configure(
                text=f"⚠  STOP: Antigravity MUST be closed before restoring ({len(procs)} process(es))",
                bg=DANGER_BG,
                fg="#FCA5A5",
            )
            proc_detail_lbl.configure(
                text=format_running_processes(procs) + "\nClose Antigravity (File -> Exit + System Tray) and click Refresh Status. (No force bypass on restore.)",
                bg=DANGER_BG,
                fg="#FECACA",
            )

    def inspect_backup_folder(folder: Path) -> None:
        state["verified"] = False
        restore_btn.configure(state="disabled")
        bkp_var.set(str(folder))
        bkp_info_lbl.configure(text="Validating backup SHA256 checksums and SQLite database...", fg=ACCENT)
        prog_lbl.configure(text="Validating selected backup...", fg=ACCENT)
        set_busy(True)

        def worker() -> None:
            ok, manifest, msg = validate_backup_source(
                folder,
                skip_verify=False,
                log_cb=lambda line, lvl: msg_q.put(("log", (line, lvl))),
            )
            msg_q.put(("validated", (ok, folder, manifest, msg)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_validated_backup(ok: bool, folder: Path, manifest: dict[str, Any], msg: str) -> None:
        if not ok:
            state["backup_dir"] = None
            state["manifest"] = None
            state["verified"] = False
            bkp_info_lbl.configure(text=f"✗  Invalid backup: {msg}", fg=DANGER)
            prog_lbl.configure(text="Backup validation failed.", fg=DANGER)
            set_busy(False)
            return

        state["backup_dir"] = folder
        state["manifest"] = manifest
        state["verified"] = True

        inv = manifest.get("inventory", {})
        profs = manifest.get("multigravity_profiles", [])
        old_up = manifest.get("original_userprofile", "")
        bkp_ver = manifest.get("antigravity_version", "unknown")
        ver_note = "" if installed_ver in ("unknown", bkp_ver) else f"  ⚠ VERSION MISMATCH (installed: {installed_ver})"
        bkp_info_lbl.configure(
            text=(
                f"✓  {msg}\n"
                f"Created: {manifest.get('created_at')}  |  Backup AG: {bkp_ver}{ver_note}\n"
                f"Main convos: {inv.get('root_conversations_count', 0)} roots ({inv.get('conversation_db_files_count', 0)} .db files)  |  "
                f"Multigravity profiles: {len(profs)}  |  Original USERPROFILE: {old_up}"
            ),
            fg=WARN if ver_note else SUCCESS,
        )

        # Dynamically enable checkboxes based on backup contents
        has_profs = bool(profs)
        has_sc = (folder / "reference" / "multigravity_shortcuts").is_dir()
        has_sk = (folder / "agents_skills").is_dir()
        has_ide_bkp = (folder / "antigravity-ide").is_dir()
        has_cfg = backup_has_safe_config(folder)
        has_sec = backup_has_config_secrets(folder)
        user_changed = bool(old_up) and old_up.rstrip("\\/").lower() != str(target_home).rstrip("\\/").lower()

        chk_profiles.configure(state="normal" if has_profs else "disabled", text=f"Multigravity profiles ({len(profs)} in backup)")
        with_profiles_var.set(has_profs)
        chk_shortcuts.configure(state="normal" if has_sc else "disabled")
        with_shortcuts_var.set(has_sc)
        chk_skills.configure(state="normal" if has_sk else "disabled")
        with_skills_var.set(has_sk)
        chk_ide.configure(state="normal" if has_ide_bkp else "disabled")
        with_ide_var.set(False)
        chk_config.configure(state="normal" if has_cfg else "disabled")
        with_config_var.set(False)
        chk_secrets.configure(state="normal" if has_sec else "disabled")
        with_secrets_var.set(False)
        chk_rewrite.configure(
            state="normal" if user_changed else "disabled",
            text=(
                f"Rewrite project paths ({old_up} → {target_home})"
                if user_changed
                else "Rewrite project folderUri paths (same Windows username)"
            ),
        )
        rewrite_paths_var.set(user_changed)

        prog_lbl.configure(text="Backup verified and ready to restore.", fg=SUCCESS)
        set_busy(False)

    def browse_backup() -> None:
        init_dir = str(default_backups_dir if default_backups_dir.is_dir() else target_home)
        chosen = filedialog.askdirectory(initialdir=init_dir, title="Select your backup-YYYYMMDD-HHMMSS folder")
        if chosen:
            inspect_backup_folder(Path(chosen).resolve())

    browse_btn = tk.Button(
        bkp_row,
        text="Browse...",
        font=FONT_BTN_SM,
        bg="#0369A1",
        fg=TEXT,
        activebackground=ACCENT,
        activeforeground="#082F49",
        relief="flat",
        padx=18,
        pady=6,
        cursor="hand2",
        command=browse_backup,
    )
    browse_btn.pack(side="right")

    def start_restore_action() -> None:
        if state["busy"] or not state["verified"]:
            return
        procs = get_running_antigravity_processes()
        apply_procs_ui(procs)
        if procs:
            messagebox.showerror(
                "Antigravity Is Running",
                "Restore CANNOT run while Antigravity, language_server, or agy is running.\n\n"
                "Close all Antigravity windows and exit from the System Tray, then click Refresh Status.",
            )
            return

        folder: Path = state["backup_dir"]
        manifest: dict[str, Any] = state["manifest"]
        bkp_ver = manifest.get("antigravity_version", "unknown")
        if installed_ver not in ("unknown", bkp_ver):
            ans = simpledialog.askstring(
                "Version Mismatch Warning",
                f"Backup AG version: {bkp_ver}\nInstalled AG version: {installed_ver}\n\n"
                "Check changelog/storage compatibility first!\nType YES only if you want to continue:",
                parent=root,
            )
            if not ans or ans.strip().upper() != "YES":
                append_log("[CANCELLED] Version mismatch was not confirmed.", "WARN")
                return

        mode = mode_var.get()
        safety_dir = default_safety_dir(folder, now_stamp())
        state["safety_dir"] = safety_dir

        confirm_word = simpledialog.askstring(
            "Confirm Restore",
            f"Mode: {mode.upper()}\nTarget home: {target_home}\n\n"
            f"An automatic rollback safety backup will be saved FIRST to:\n{safety_dir}\n\n"
            "Type RESTORE to begin:",
            parent=root,
        )
        if not confirm_word or confirm_word.strip().upper() != "RESTORE":
            append_log("[CANCELLED] Restore was cancelled before making any changes.", "WARN")
            return

        set_busy(True)
        prog_bar["value"] = 0
        append_log("=" * 64, "INFO")

        opts = {
            "with_profiles": with_profiles_var.get(),
            "with_shortcuts": with_shortcuts_var.get(),
            "with_ide": with_ide_var.get(),
            "with_skills": with_skills_var.get(),
            "with_config": with_config_var.get(),
            "with_config_secrets": with_secrets_var.get(),
            "rewrite_paths": rewrite_paths_var.get(),
        }

        def worker() -> None:
            try:
                rc, reports = execute_restore(
                    backup_dir=folder,
                    manifest=manifest,
                    target_home=target_home,
                    safety_dir=safety_dir,
                    mode=mode,
                    log_cb=lambda line, lvl: msg_q.put(("log", (line, lvl))),
                    progress_cb=lambda lbl, frac: msg_q.put(("prog", (lbl, frac))),
                    print_stdout=False,
                    **opts,
                )
                msg_q.put(("done", (rc, reports, safety_dir)))
            except Exception as exc:
                msg_q.put(("log", (f"FATAL: {exc}\n{traceback.format_exc()}", "ERROR")))
                msg_q.put(("done", (1, [], safety_dir)))

        threading.Thread(target=worker, daemon=True).start()

    refresh_btn.configure(command=refresh_processes_async)
    restore_btn.configure(command=start_restore_action)

    def poll_queue() -> None:
        try:
            while True:
                kind, payload = msg_q.get_nowait()
                if kind == "procs":
                    apply_procs_ui(payload)
                elif kind == "log":
                    line, lvl = payload
                    append_log(line, lvl)
                elif kind == "prog":
                    lbl, frac = payload
                    prog_lbl.configure(text=lbl, fg=ACCENT)
                    prog_bar["value"] = max(0, min(100, int(frac * 100)))
                elif kind == "validated":
                    apply_validated_backup(*payload)
                elif kind == "done":
                    rc, reports, sdir = payload
                    set_busy(False)
                    if Path(sdir).exists():
                        safety_btn.configure(state="normal")
                    lines = []
                    for r in reports:
                        extra = ""
                        if "summaries_merge" in r:
                            sm = r["summaries_merge"]
                            pm = r.get("proto_merge", {})
                            extra = f" | +{sm['summaries_inserted']} rows, +{pm.get('added', 0)} proto"
                        lines.append(
                            f"[{r['label']}] ok={r['ok']} | copied={r['stats']['copied']} | "
                            f"quick_check={r.get('post_summaries_quick_check')}{extra}"
                        )
                    summary_txt = "\n".join(lines) if lines else "No profiles restored."
                    if rc == 0:
                        prog_lbl.configure(text="Restore complete — all checks passed!", fg=SUCCESS)
                        messagebox.showinfo(
                            "Restore Complete",
                            f"All checks passed!\n\n{summary_txt}\n\n"
                            f"Safety rollback backup:\n{sdir}\n\n"
                            "Open Antigravity and verify your conversations & projects appear.\n"
                            "Do NOT delete your backup or safety folder until everything is confirmed!",
                        )
                    else:
                        prog_lbl.configure(text="Restore finished with warnings — check log below.", fg=WARN)
                        messagebox.showwarning(
                            "Restore Completed With Warnings",
                            f"Exit code: {rc}\n\n{summary_txt}\n\nSafety backup:\n{sdir}\n\nReview the log output.",
                        )
        except queue.Empty:
            pass
        root.after(80, poll_queue)

    refresh_processes_async()
    poll_queue()
    root.mainloop()
    return 0


def ask_yn(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    try:
        ans = input(f"{prompt} [{hint}]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not ans:
        return default
    return ans in ("y", "yes")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Safe restore / injection tool for Google Antigravity 2.x (v2.43.0).")
    p.add_argument("--gui", action="store_true", help="Force launch the graphical interface.")
    p.add_argument("--cli", action="store_true", help="Force console/CLI mode instead of GUI.")
    p.add_argument("--from", dest="backup_from", type=str, default=None, help="Path to backup-YYYYMMDD-HHMMSS folder.")
    p.add_argument("--mode", choices=["replace", "merge"], default=None, help="replace (clean) or merge (keep new chats).")
    p.add_argument("--safety-dir", type=str, default=None, help="Where to save automatic pre-restore safety backup.")
    p.add_argument("--with-profiles", action="store_true", help="Also restore Multigravity profiles if present in backup.")
    p.add_argument("--with-ide", action="store_true", help="Also restore legacy antigravity-ide if present.")
    p.add_argument("--with-skills", action="store_true", help="Also restore ~/.agents/skills/ if present.")
    p.add_argument("--with-config", action="store_true", help="Also restore plugins, sidecars, and hooks.json.")
    p.add_argument("--with-config-secrets", action="store_true", help="Also restore config.json and mcp_config.json.")
    p.add_argument("--with-shortcuts", action="store_true", help="Also restore Multigravity Desktop shortcuts.")
    p.add_argument("--rewrite-paths", action="store_true", help="Rewrite project folderUri if Windows username changed.")
    p.add_argument("--skip-verify", action="store_true", help="Skip pre-restore SHA256 verification.")
    p.add_argument("--yes-version-mismatch", action="store_true", help="Proceed non-interactively if versions differ.")
    p.add_argument("--non-interactive", action="store_true", help="Do not prompt (requires --from and --mode).")
    p.add_argument("--dry-run", action="store_true", help="Show exact restore plan without modifying any file.")
    p.add_argument("--target-home", type=str, default=None, help="Override target USERPROFILE (for isolated testing).")
    return p.parse_args()


def _should_auto_gui(args: argparse.Namespace) -> bool:
    if args.cli:
        return False
    if args.gui:
        return True
    if len(sys.argv) > 1:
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
            return launch_restore_gui()
        except Exception as exc:
            err_log = Path(__file__).resolve().parent / "restore_gui_error.log"
            try:
                err_log.write_text(f"{now_local_str()}\n{traceback.format_exc()}", encoding="utf-8")
            except OSError:
                pass
            if args.gui:
                try:
                    import tkinter.messagebox as mb
                    mb.showerror("Restore GUI Error", f"Failed to open GUI:\n{exc}\n\nDetails written to {err_log}")
                except Exception:
                    pass
                return 1

    _enable_windows_console_polish()

    print(f"{C_CYAN}" + "=" * 72 + f"{C_RESET}")
    print(f"{C_BOLD}Antigravity Restore & Injection Tool v{SCRIPT_VERSION}{C_RESET} (verified on v{VERIFIED_AG_VERSION})")
    print(f"{C_CYAN}" + "=" * 72 + f"{C_RESET}")

    if args.backup_from:
        backup_dir = Path(args.backup_from.strip().strip('"').strip("'")).expanduser().resolve()
    elif args.non_interactive:
        print(f"{C_RED}ERROR:{C_RESET} --from <backup_folder> is required with --non-interactive.")
        return 1
    else:
        try:
            raw = input("Drag & drop (or paste) your backup-YYYYMMDD-HHMMSS folder path: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        backup_dir = Path(raw.strip().strip('"').strip("'")).expanduser().resolve()

    ok, manifest, _ = validate_backup_source(backup_dir, args.skip_verify)
    if not ok:
        return 1

    target_home = (
        Path(args.target_home).expanduser().resolve()
        if args.target_home
        else Path(os.environ.get("USERPROFILE") or Path.home()).resolve()
    )
    dst_gemini = target_home / ".gemini"
    old_userprofile = manifest.get("original_userprofile", "")
    bkp_ver = manifest.get("antigravity_version", "unknown")
    installed_ver = detect_antigravity_version()
    inv = manifest.get("inventory", {})
    profs = manifest.get("multigravity_profiles", [])

    print(f"\n  Backup folder         : {backup_dir}")
    print(f"  Backup created        : {manifest.get('created_at')}")
    print(f"  Backup AG version     : {bkp_ver}")
    print(f"  Installed AG version  : {installed_ver}")
    print(f"  Backup USERPROFILE    : {old_userprofile}")
    print(f"  Target USERPROFILE    : {target_home}")
    print(f"  Main root convos      : {inv.get('root_conversations_count', 0)} ({inv.get('conversation_db_files_count', 0)} .db files)")
    print(f"  Multigravity profiles : {len(profs)} ({', '.join(p['label'] for p in profs) if profs else 'none'})")
    print(
        f"\n{C_CYAN}[NOTE]{C_RESET} You do NOT need to run Backup manually on a fresh install — "
        "a safety rollback backup is created automatically before writing."
    )

    if installed_ver not in ("unknown", bkp_ver) and not args.dry_run:
        print(f"\n{C_RED}" + "!" * 72 + f"{C_RESET}")
        print(f"{C_BOLD}{C_RED}WARNING: Antigravity version mismatch! Backup={bkp_ver}, Installed={installed_ver}.{C_RESET}")
        print("Check the changelog / storage layout before restoring onto a newer version!")
        print(f"{C_RED}" + "!" * 72 + f"{C_RESET}")
        if not args.yes_version_mismatch:
            if args.non_interactive:
                print("[ABORT] Version mismatch in non-interactive mode (pass --yes-version-mismatch to override).")
                return 4
            confirm = input("Type YES only if you verified compatibility and want to continue: ").strip()
            if confirm.upper() != "YES":
                print("[CANCELLED] Restore aborted safely.")
                return 4

    mode = args.mode
    if not mode:
        if args.non_interactive:
            print(f"{C_RED}ERROR:{C_RESET} --mode replace|merge is required with --non-interactive.")
            return 1
        print("\nChoose restore / injection mode:")
        print("  [1] replace — Clean Replace (BEST right after formatting PC; keeps fresh auth files)")
        print("  [2] merge   — Safe Merge / Inject (keep new conversations + add old ones on top)")
        choice = input("Select [1/2] (default 1): ").strip()
        mode = "merge" if choice == "2" else "replace"

    with_profiles = args.with_profiles
    with_ide = args.with_ide
    with_skills = args.with_skills
    with_config = args.with_config
    with_config_secrets = args.with_config_secrets
    with_shortcuts = args.with_shortcuts
    rewrite_paths = args.rewrite_paths

    if not args.non_interactive and not args.dry_run:
        if profs and not with_profiles:
            with_profiles = ask_yn(f"Restore {len(profs)} Multigravity profile(s) ({', '.join(p['label'] for p in profs)})?", True)
        if with_profiles and (backup_dir / "reference" / "multigravity_shortcuts").is_dir() and not with_shortcuts:
            with_shortcuts = ask_yn("Restore Multigravity Desktop shortcuts?", True)
        if (backup_dir / "antigravity-ide").is_dir() and not with_ide:
            with_ide = ask_yn("Restore legacy antigravity-ide conversations?", False)
        if (backup_dir / "agents_skills").is_dir() and not with_skills:
            with_skills = ask_yn("Restore ~/.agents/skills/ ?", True)
        if backup_has_safe_config(backup_dir) and not with_config:
            with_config = ask_yn("Restore plugins, sidecars, and hooks.json?", False)
        if with_config and backup_has_config_secrets(backup_dir) and not with_config_secrets:
            with_config_secrets = ask_yn("Also restore config.json & mcp_config.json (review for API keys/paths)?", False)
        if old_userprofile and old_userprofile.rstrip("\\/").lower() != str(target_home).rstrip("\\/").lower() and not rewrite_paths:
            rewrite_paths = ask_yn(
                f"Windows USERPROFILE changed ({old_userprofile} -> {target_home}). Rewrite project folderUri paths?",
                True,
            )

    safety_dir = (
        Path(args.safety_dir).expanduser().resolve()
        if args.safety_dir
        else default_safety_dir(backup_dir, now_stamp())
    )

    if args.dry_run:
        print("\n[DRY RUN] Planned actions (NO files modified):")
        print(f"  1. Automatic safety backup of current install -> {safety_dir}")
        print(f"  2. Mode: {mode.upper()} -> {dst_gemini}")
        print("     - Core antigravity/ + config/projects/ (auth files & installation_id untouched)")
        print(
            f"     - Extras: profiles={with_profiles}, shortcuts={with_shortcuts}, ide={with_ide}, "
            f"skills={with_skills}, config={with_config}, config_secrets={with_config_secrets}, "
            f"rewrite_paths={rewrite_paths}"
        )
        return 0

    if not args.target_home:
        if not require_antigravity_closed(non_interactive=args.non_interactive):
            return 3
    else:
        print(f"{C_YELLOW}[TEST MODE]{C_RESET} Targeting isolated --target-home: {target_home} (skipping live process gate).")

    if not args.non_interactive:
        print("\nREADY TO EXECUTE:")
        print(f"  Safety backup first -> {safety_dir}")
        print(f"  Restore mode        -> {mode.upper()}")
        print(f"  Target home         -> {target_home}")
        if input("Type RESTORE to begin: ").strip().upper() != "RESTORE":
            print("[CANCELLED] Nothing was changed.")
            return 1

    rc, reports = execute_restore(
        backup_dir=backup_dir,
        manifest=manifest,
        target_home=target_home,
        safety_dir=safety_dir,
        mode=mode,
        with_profiles=with_profiles,
        with_shortcuts=with_shortcuts,
        with_ide=with_ide,
        with_skills=with_skills,
        with_config=with_config,
        with_config_secrets=with_config_secrets,
        rewrite_paths=rewrite_paths,
        print_stdout=True,
    )

    all_ok = rc == 0
    color = C_GREEN if all_ok else C_YELLOW
    print(f"\n{color}" + "=" * 72 + f"{C_RESET}")
    print(f"{C_BOLD}{color}RESTORE SUMMARY" + (" — ALL CHECKS PASSED!" if all_ok else " — COMPLETED WITH WARNINGS!") + f"{C_RESET}")
    print(f"{color}" + "=" * 72 + f"{C_RESET}")
    print(f"  Safety backup (rollback) : {safety_dir}")
    for r in reports:
        extra = ""
        if "summaries_merge" in r:
            sm = r["summaries_merge"]
            pm = r.get("proto_merge", {})
            extra = (
                f" | +{sm['summaries_inserted']} summaries, +{sm['fts_inserted']} FTS, "
                f"+{pm.get('added', 0)} proto entries"
            )
        print(
            f"  [{r['label']}] ok={r['ok']} | copied={r['stats']['copied']} | "
            f"skipped={r['stats']['skipped_existing']} | quick_check={r.get('post_summaries_quick_check')} | "
            f"proto_entries={r.get('post_proto_entries', '?')}{extra}"
        )
    print("\nNext steps:")
    print("  1. Open Antigravity and confirm all conversations & project groups appear.")
    print("  2. Re-trust your local project folders if prompted (Workspace Trust in v2.43.0+).")
    print(f"  3. Do NOT delete your backup OR safety folder ({safety_dir.name}) until everything is verified!")
    print(f"{color}" + "=" * 72 + f"{C_RESET}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
