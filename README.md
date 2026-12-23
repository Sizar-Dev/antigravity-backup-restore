# Antigravity Backup & Restore Kit

English | [العربية](README.ar.md)

A standalone, zero-dependency Python toolkit to **back up, verify, restore, and safely merge** local **Google Antigravity** conversations, project mappings, skills, and optional Multigravity profiles on Windows.

> **Currently verified for:** **Google Antigravity `v2.43.0`** (G3 local storage layout, December 2026, Windows).

> [!IMPORTANT]
> **If your installed Antigravity version is newer than `v2.43.0`:**
> Do **not** restore or merge blindly. Check the installed `Antigravity.exe` version and official release notes (`https://antigravity.google/api/releases.json` and `/docs/changelog.md`), verify local storage paths and SQLite schemas against `manifest.json`, and always keep the automatic rollback safety backup until everything is confirmed working.

---

## Features

- **Modern, Large-Text GUI + Color-Coded CLI:** Double-clicking `Run-Backup.bat` or `Run-Restore.bat` opens a clean dark-mode desktop UI (`tkinter`) with large readable fonts, live process monitoring, folder browsers, and progress bars. Passing CLI flags (or `--cli`) runs a readable colored console mode.
- **Zero External Dependencies:** Uses only the Python 3 standard library (`sqlite3`, `tkinter`, `ctypes`, `hashlib`, `json`, etc.). No `pip install` needed.
- **Portable Across Any Windows PC:** Resolves `%USERPROFILE%`, `%APPDATA%`, `%LOCALAPPDATA%`, and OneDrive-redirected Desktop folders dynamically — no hardcoded usernames or drive letters.
- **SQLite Online Backup API & Integrity Checks:** Every `.db` file is cleanly snapshotted (WAL merged into a single consistent file), verified with `PRAGMA quick_check`, and recorded with SHA-256 checksums in `manifest.json`.
- **Safe Closed-Process Gate:** Detects running `Antigravity.exe`, `language_server`, and `agy` processes with PIDs and paths. Restore strictly refuses to write while Antigravity is running (no force bypass).
- **Automatic Rollback Safety Backup on Restore:** You do **not** need to run Backup manually on a fresh installation — `restore_antigravity.py` automatically creates `pre-restore-safety-YYYYMMDD-HHMMSS` before changing any file, while keeping your fresh login/auth files untouched.
- **Two Restore Modes:**
  - **`replace` (Clean Replace):** Best right after formatting your PC or moving to a new machine.
  - **`merge` (Safe Merge / Inject):** Keeps conversations created on the new installation and merges older ones on top (dynamic SQLite column intersection + `conversation_parents` + `conversations_fts` + lossless protobuf map merging for `agyhub_summaries_proto.pb`).
- **Automatic Username Path Rewrite:** Updates `folderUri` paths inside `config/projects/*.json` when restoring onto a PC with a different Windows username.
- **Privacy First:** Never backs up login tokens or browser session data (`oauth_creds.json`, `google_accounts.json`, `Cookies`, `Network/`). Optional `--skip-config-secrets` flag excludes `config.json` and `mcp_config.json`.

---

## Files in This Repository

| File | Purpose |
|---|---|
| `Run-Backup.bat` | Double-click launcher for backups (opens GUI if `tkinter` is available, or CLI with flags) |
| `backup_antigravity.py` | Standalone backup & verification engine (`v3.1.0`) |
| `Run-Restore.bat` | Double-click launcher for restore / merge |
| `restore_antigravity.py` | Standalone restore & injection engine (`v1.1.0`) |
| `README.md` / `README.ar.md` | Documentation (English / Arabic) |
| `LICENSE` | PolyForm Noncommercial License 1.0.0 |
| `.gitignore` | Keeps personal backups, logs, and local DB artifacts out of GitHub |

---

## Requirements

- **Windows 10 / 11**
- **Python 3.10+** (standard Windows installer from python.org includes `tkinter`)

---

## What Gets Backed Up

| Location | Contents | Included? |
|---|---|---|
| `%USERPROFILE%\.gemini\antigravity\` | `conversations\*.db`, `conversation_summaries.db`, `agyhub_summaries_proto.pb*`, `brain\`, `annotations\`, `chapter_titles\`, `sidecar_data\`, `media_cas\`, `voice_chats\`, `plugin_data\`, `knowledge\`, `scratch\`, `mcp\` | **Yes** |
| `%USERPROFILE%\.gemini\config\` | `projects\` (links conversations to workspaces), `plugins\`, `sidecars\`, `hooks.json`, `remote_plugin_sync_state.json`, optional `config.json` & `mcp_config.json` | **Yes** |
| `%USERPROFILE%\.agents\skills\` | Custom user skills | **Yes (if present)** |
| `%USERPROFILE%\.gemini\antigravity-ide\` | Legacy IDE conversations & data | **Yes (optional, if present)** |
| `%USERPROFILE%\AntigravityProfiles\*\` | Active Multigravity profiles (empty profiles are skipped) | **Yes (optional, if present)** |
| `%USERPROFILE%\Desktop\Antigravity Profiles\*.lnk` | Multigravity Desktop shortcuts (also checks OneDrive Desktop) | **Yes (if present)** |
| `antigravity_state.pbtxt`, `installation_id`, `app_storage.json`, `window_state.json` | Reference state files | **Reference only (never auto-overwritten)** |
| `oauth_creds.json`, `google_accounts.json`, `Cookies`, `Network\`, `bin\`, `builtin\`, `cache\`, `crashes\`, `daemon\`, `presence\` | Auth credentials, binaries, caches, locks | **No (excluded intentionally)** |

> **Privacy Note:** `config\config.json` and `config\mcp_config.json` may contain API keys or tokens. Keep your backup folders private, or enable the *"Skip config.json & mcp_config.json"* option (`--skip-config-secrets`).

---

## Quick Start

### 1. Back Up (Before Formatting / Moving PC)

1. Close Antigravity (and any Multigravity windows) completely (`File -> Exit` + System Tray).
2. Double-click **`Run-Backup.bat`**.
3. Pick a destination folder **outside `C:`** if you plan to format Windows (for example, `D:\Antigravity-Backups` or an external USB drive).
4. Click **Start Backup** and wait for verification to pass.
5. Each snapshot folder (`backup-YYYYMMDD-HHMMSS`) contains `manifest.json` and `RESTORE_GUIDE.md`.

### 2. Restore or Merge (On the New Installation)

> **FAQ — Do I need to run Backup manually on the new install first?**
> **No.** Simply install Antigravity, sign in once (so fresh auth files are generated), and close it completely. When you run `Run-Restore.bat`, the tool **automatically** creates a rollback safety copy (`pre-restore-safety-YYYYMMDD-HHMMSS`) of the new install first, preserves your new login/auth files, and restores or merges your backed-up conversations.

1. Install Antigravity, sign in once, and **close it completely** (`File -> Exit` + System Tray).
2. Double-click **`Run-Restore.bat`**.
3. Click **Browse...** and select your `backup-YYYYMMDD-HHMMSS` folder. The tool validates SHA-256 checksums and `PRAGMA quick_check`.
4. Choose **`Clean Replace`** (recommended after formatting) or **`Safe Merge / Inject`** (to keep new chats created after reinstalling).
5. Select any optional items (Multigravity profiles, skills, plugins, or username path rewrite).
6. Click **Start Restore** and type `RESTORE` to confirm.
7. Reopen Antigravity and confirm your conversations and project groups appear. Re-trust local project folders if prompted (Workspace Trust in `v2.43.0+`). Keep both your backup and the `pre-restore-safety-*` folder until everything is verified after a restart.

---

## CLI Usage (Optional)

```powershell
# Preview backup sources and size estimate without writing anything
python backup_antigravity.py --dry-run

# Run a headless backup (aborts if Antigravity is running)
python backup_antigravity.py --dest "D:\Antigravity-Backups" --no-prompt --require-closed

# Verify an existing backup snapshot (read-only)
python backup_antigravity.py --verify "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS"

# Preview restore plan without modifying any file
python restore_antigravity.py --from "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS" --mode replace --dry-run
python restore_antigravity.py --from "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS" --mode merge --dry-run

# Force console UI instead of GUI
python backup_antigravity.py --cli
python restore_antigravity.py --cli
```

---

## License & Attribution

This project is licensed under the **[PolyForm Noncommercial License 1.0.0](LICENSE)** (source-available, non-commercial).

- **Allowed:** You may freely view, use, copy, modify, and share this software for **personal and non-commercial** purposes, provided you keep the license and attribution notice intact.
- **Not Allowed:** **Commercial use, resale, or monetization is strictly prohibited** without prior written permission from the original developer. Any authorized commercial use must always credit the original developer.

```text
Required Notice: Copyright (c) 2026 Sizar-Dev (https://github.com/Sizar-Dev)
```
