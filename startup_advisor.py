# -*- coding: utf-8 -*-
"""Windows startup item advisor and safe disabler.

This program is intentionally conservative. It manages startup entries only:
registry Run values, Startup folder shortcuts/files, and boot/logon scheduled
tasks. It does not uninstall programs, kill running processes, or clean files.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
import webbrowser
import winreg
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import BOTH, END, LEFT, RIGHT, X, Y, StringVar, Text, Tk, messagebox
from tkinter import ttk


APP_NAME = "StartupAdvisor"
LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
DATA_DIR = LOCALAPPDATA / APP_NAME
BACKUP_PATH = DATA_DIR / "backups.json"
DISABLED_DIR = DATA_DIR / "disabled"
OPS_DIR = DATA_DIR / "ops"

CREATE_NO_WINDOW = 0x08000000


REGISTRY_SOURCES = [
    ("HKCU", winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", False, "当前用户 Run"),
    ("HKLM", winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", True, "系统 Run"),
    (
        "HKLM",
        winreg.HKEY_LOCAL_MACHINE,
        r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
        True,
        "系统 Run (32 位程序)",
    ),
]

REG_TYPE_NAMES = {
    winreg.REG_SZ: "REG_SZ",
    winreg.REG_EXPAND_SZ: "REG_EXPAND_SZ",
    winreg.REG_MULTI_SZ: "REG_MULTI_SZ",
    winreg.REG_DWORD: "REG_DWORD",
    winreg.REG_QWORD: "REG_QWORD",
    winreg.REG_BINARY: "REG_BINARY",
}

REG_TYPES_BY_NAME = {v: k for k, v in REG_TYPE_NAMES.items()}
ROOTS_BY_NAME = {
    "HKCU": winreg.HKEY_CURRENT_USER,
    "HKLM": winreg.HKEY_LOCAL_MACHINE,
}


@dataclass
class StartupEntry:
    id: str
    kind: str
    name: str
    command: str
    source: str
    status: str
    recommendation: str
    reason: str
    requires_admin: bool
    path_hint: str
    details: dict
    backup_exists: bool = False


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DISABLED_DIR.mkdir(parents=True, exist_ok=True)
    OPS_DIR.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def current_user_tokens() -> set[str]:
    tokens = {getpass.getuser().lower()}
    userprofile = os.environ.get("USERPROFILE")
    if userprofile:
        tokens.add(Path(userprofile).name.lower())
    username = os.environ.get("USERNAME")
    if username:
        tokens.add(username.lower())
    userdomain = os.environ.get("USERDOMAIN")
    if userdomain and username:
        tokens.add(f"{userdomain}\\{username}".lower())
    return {t for t in tokens if t}


def safe_filename(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return value or "startup-item"


def expand_env(value: str) -> str:
    return os.path.expandvars(value or "").strip()


def extract_path_hint(command: str) -> str:
    command = expand_env(command)
    if not command:
        return ""

    quoted = re.match(r'^\s*"([^"]+)"', command)
    if quoted:
        return quoted.group(1)

    exe_match = re.match(r"^\s*([A-Za-z]:\\.*?\.(?:exe|cmd|bat|ps1|lnk|url))(\s|$)", command, re.IGNORECASE)
    if exe_match:
        return exe_match.group(1)

    first = command.strip().split(" ", 1)[0]
    return first.strip('"')


def normalize_task_path(task_path: str, task_name: str) -> str:
    task_path = task_path or "\\"
    if not task_path.startswith("\\"):
        task_path = "\\" + task_path
    if not task_path.endswith("\\"):
        task_path += "\\"
    return task_path + task_name


def serialize_reg_data(value, reg_type: int):
    if reg_type == winreg.REG_BINARY and isinstance(value, (bytes, bytearray)):
        return {"encoding": "bytes", "value": list(value)}
    return {"encoding": "plain", "value": value}


def deserialize_reg_data(payload):
    if isinstance(payload, dict) and payload.get("encoding") == "bytes":
        return bytes(payload.get("value", []))
    if isinstance(payload, dict):
        return payload.get("value")
    return payload


class BackupStore:
    def __init__(self, path: Path = BACKUP_PATH):
        self.path = path
        self.items: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        ensure_data_dirs()
        if not self.path.exists():
            self.items = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.items = data.get("items", {})
        except Exception:
            corrupt = self.path.with_suffix(f".corrupt-{_dt.datetime.now():%Y%m%d%H%M%S}.json")
            try:
                shutil.copy2(self.path, corrupt)
            except Exception:
                pass
            self.items = {}

    def save(self) -> None:
        ensure_data_dirs()
        payload = {"version": 1, "saved_at": now_iso(), "items": self.items}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, entry_id: str) -> dict | None:
        return self.items.get(entry_id)

    def put(self, entry_id: str, item: dict) -> None:
        self.items[entry_id] = item
        self.save()

    def remove(self, entry_id: str) -> None:
        self.items.pop(entry_id, None)
        self.save()


def recommendation_for(name: str, command: str, source: str) -> tuple[str, str]:
    text = f"{name} {command} {source}".lower()

    def has_keyword(keyword: str) -> bool:
        keyword = keyword.lower()
        if len(keyword) <= 3 and keyword.isascii():
            return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", text) is not None
        return keyword in text

    keep_keywords = [
        "securityhealth",
        "defender",
        "huorong",
        "sysdiag",
        "ifly",
        "输入法",
        "onedrive",
        "nvidia",
        "amd",
        "realtek",
        "rtkaud",
        "lenovo",
        "powermgr",
        "codemeter",
        "vmware-tray",
    ]
    close_keywords = [
        "picgo",
        "obsidian",
        "discord",
        "wpsupdate",
        "wps update",
        "ksolaunch",
        "adobe uninstaller",
        "creative cloud",
        "visual studio",
        "backgrounddownload",
        "autodesk",
        "revitaccelerator",
        "office automatic updates",
        "office feature updates",
        "office startup maintenance",
        "office actions server",
        "office performance monitor",
        "sdxhelper",
        "officec2rclient",
        "genuineservice",
        "promecef",
    ]
    caution_keywords = [
        "sunlogin",
        "向日葵",
        "remote",
        "远程",
        "v2ray",
        "xray",
        "sing-box",
        "vpn",
        "proxy",
        "pac",
        "everything",
        "sync",
        "同步",
    ]

    if any(has_keyword(k) for k in keep_keywords):
        return "建议保留", "安全、输入法、驱动、电源或同步类组件，默认保留。"
    if any(has_keyword(k) for k in close_keywords):
        return "可以关闭", "常见非必要后台启动项；关闭只影响下次开机自动运行。"
    if any(has_keyword(k) for k in caution_keywords):
        return "谨慎关闭", "远控、代理、搜索或同步类工具；只有确认不需要开机自启时再关闭。"
    return "需判断", "未命中保守规则，建议查看路径和命令后再决定。"


def scan_registry_entries(backups: BackupStore) -> list[StartupEntry]:
    entries: list[StartupEntry] = []
    for root_name, root, subkey, requires_admin, label in REGISTRY_SOURCES:
        try:
            with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                index = 0
                while True:
                    try:
                        value_name, value_data, value_type = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if not value_name:
                        continue
                    command = value_data if isinstance(value_data, str) else str(value_data)
                    entry_id = f"registry|{root_name}|{subkey}|{value_name}"
                    recommendation, reason = recommendation_for(value_name, command, label)
                    details = {
                        "root": root_name,
                        "subkey": subkey,
                        "value_name": value_name,
                        "value_type": REG_TYPE_NAMES.get(value_type, str(value_type)),
                        "value_data": serialize_reg_data(value_data, value_type),
                    }
                    entries.append(
                        StartupEntry(
                            id=entry_id,
                            kind="registry",
                            name=value_name,
                            command=command,
                            source=label,
                            status="已启用",
                            recommendation=recommendation,
                            reason=reason,
                            requires_admin=requires_admin,
                            path_hint=extract_path_hint(command),
                            details=details,
                            backup_exists=backups.get(entry_id) is not None,
                        )
                    )
        except FileNotFoundError:
            continue
        except PermissionError:
            continue
    return entries


def startup_folder_paths() -> list[tuple[str, Path, bool]]:
    paths: list[tuple[str, Path, bool]] = []
    appdata = os.environ.get("APPDATA")
    programdata = os.environ.get("ProgramData")
    if appdata:
        paths.append(("当前用户启动文件夹", Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup", False))
    if programdata:
        paths.append(("公共启动文件夹", Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup", True))
    return paths


def scan_startup_folder_entries(backups: BackupStore) -> list[StartupEntry]:
    entries: list[StartupEntry] = []
    for label, folder, requires_admin in startup_folder_paths():
        if not folder.exists():
            continue
        for item in folder.iterdir():
            if item.name.lower() == "desktop.ini":
                continue
            entry_id = f"folder|{str(item).lower()}"
            recommendation, reason = recommendation_for(item.name, str(item), label)
            details = {
                "original_path": str(item),
                "folder": str(folder),
            }
            entries.append(
                StartupEntry(
                    id=entry_id,
                    kind="folder",
                    name=item.name,
                    command=str(item),
                    source=label,
                    status="已启用",
                    recommendation=recommendation,
                    reason=reason,
                    requires_admin=requires_admin,
                    path_hint=str(item),
                    details=details,
                    backup_exists=backups.get(entry_id) is not None,
                )
            )
    return entries


def powershell_json(script: str, timeout: int = 35):
    encoded = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    if encoded.returncode != 0:
        raise RuntimeError(encoded.stderr.strip() or encoded.stdout.strip() or "PowerShell command failed")
    output = encoded.stdout.strip()
    if not output:
        return []
    data = json.loads(output)
    if isinstance(data, list):
        return data
    return [data]


def scan_scheduled_tasks(backups: BackupStore) -> list[StartupEntry]:
    script = r'''
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$rows = @()
Get-ScheduledTask | ForEach-Object {
  $task = $_
  $triggerNames = @($task.Triggers | ForEach-Object { $_.CimClass.CimClassName })
  $hasStartupTrigger = ($triggerNames | Where-Object { $_ -match "Logon|Boot|Startup" }).Count -gt 0
  $isInternalWindowsTask = $task.TaskPath -like "\Microsoft\Windows\*"
  if ($hasStartupTrigger -and -not $isInternalWindowsTask -and $task.State -ne "Disabled") {
    $actions = @($task.Actions | ForEach-Object { (($_.Execute + " " + $_.Arguments).Trim()) })
    $rows += [pscustomobject]@{
      TaskName = $task.TaskName
      TaskPath = $task.TaskPath
      State = [string]$task.State
      Actions = ($actions -join " | ")
      Triggers = ($triggerNames -join ", ")
      PrincipalUserId = [string]$task.Principal.UserId
      Description = [string]$task.Description
    }
  }
}
$rows | ConvertTo-Json -Depth 4 -Compress
'''
    try:
        rows = powershell_json(script)
    except Exception:
        return []

    tokens = current_user_tokens()
    entries: list[StartupEntry] = []
    for row in rows:
        task_name = row.get("TaskName", "")
        task_path = row.get("TaskPath", "\\") or "\\"
        full_name = normalize_task_path(task_path, task_name)
        command = row.get("Actions", "")
        principal = (row.get("PrincipalUserId") or "").lower()
        principal_is_current_user = any(token in principal for token in tokens)
        requires_admin = (
            not principal_is_current_user
            or "system" in principal
            or task_path.lower().startswith("\\microsoft\\")
        )
        source = f"计划任务 {task_path}"
        entry_id = f"task|{full_name.lower()}"
        recommendation, reason = recommendation_for(task_name, command, source)
        details = {
            "task_name": task_name,
            "task_path": task_path,
            "full_name": full_name,
            "state": row.get("State", ""),
            "actions": command,
            "triggers": row.get("Triggers", ""),
            "principal": row.get("PrincipalUserId", ""),
            "description": row.get("Description", ""),
        }
        entries.append(
            StartupEntry(
                id=entry_id,
                kind="task",
                name=task_name,
                command=command,
                source=source,
                status="已启用",
                recommendation=recommendation,
                reason=reason,
                requires_admin=requires_admin,
                path_hint=extract_path_hint(command),
                details=details,
                backup_exists=backups.get(entry_id) is not None,
            )
        )
    return entries


def entry_from_backup(entry_id: str, item: dict) -> StartupEntry:
    details = item.get("details", {})
    command = item.get("command", "")
    recommendation = "已关闭"
    reason = "此项目由本工具关闭，可点击“恢复启动”恢复。"
    return StartupEntry(
        id=entry_id,
        kind=item.get("kind", ""),
        name=item.get("name", entry_id),
        command=command,
        source=item.get("source", ""),
        status="已关闭（可恢复）",
        recommendation=recommendation,
        reason=reason,
        requires_admin=bool(item.get("requires_admin", False)),
        path_hint=item.get("path_hint", extract_path_hint(command)),
        details=details,
        backup_exists=True,
    )


def scan_entries() -> list[StartupEntry]:
    backups = BackupStore()
    entries: list[StartupEntry] = []
    entries.extend(scan_registry_entries(backups))
    entries.extend(scan_startup_folder_entries(backups))
    entries.extend(scan_scheduled_tasks(backups))

    active_ids = {entry.id for entry in entries}
    for entry_id, item in backups.items.items():
        if entry_id not in active_ids:
            entries.append(entry_from_backup(entry_id, item))

    order = {
        "可以关闭": 0,
        "谨慎关闭": 1,
        "需判断": 2,
        "建议保留": 3,
        "已关闭": 4,
    }
    entries.sort(key=lambda e: (order.get(e.recommendation, 9), e.name.lower()))
    return entries


def build_backup_item(entry: StartupEntry) -> dict:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "name": entry.name,
        "command": entry.command,
        "source": entry.source,
        "requires_admin": entry.requires_admin,
        "path_hint": entry.path_hint,
        "disabled_at": now_iso(),
        "details": dict(entry.details),
    }


def disable_registry(details: dict) -> None:
    root = ROOTS_BY_NAME[details["root"]]
    with winreg.OpenKey(root, details["subkey"], 0, winreg.KEY_SET_VALUE) as key:
        winreg.DeleteValue(key, details["value_name"])


def restore_registry(details: dict) -> None:
    root = ROOTS_BY_NAME[details["root"]]
    value_type = REG_TYPES_BY_NAME.get(details.get("value_type"), winreg.REG_SZ)
    value_data = deserialize_reg_data(details.get("value_data"))
    with winreg.OpenKey(root, details["subkey"], 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, details["value_name"], 0, value_type, value_data)


def disable_folder(details: dict) -> None:
    ensure_data_dirs()
    original = Path(details["original_path"])
    if not original.exists():
        raise FileNotFoundError(f"启动文件不存在：{original}")
    disabled_name = f"{_dt.datetime.now():%Y%m%d%H%M%S}_{safe_filename(original.name)}"
    disabled_path = DISABLED_DIR / disabled_name
    shutil.move(str(original), str(disabled_path))
    details["disabled_path"] = str(disabled_path)


def restore_folder(details: dict) -> None:
    original = Path(details["original_path"])
    disabled = Path(details.get("disabled_path", ""))
    if not disabled.exists():
        raise FileNotFoundError(f"备份文件不存在：{disabled}")
    original.parent.mkdir(parents=True, exist_ok=True)
    if original.exists():
        raise FileExistsError(f"原位置已有同名文件：{original}")
    shutil.move(str(disabled), str(original))


def run_schtasks(full_name: str, action: str) -> None:
    command = ["schtasks.exe", "/Change", "/TN", full_name, f"/{action}"]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "schtasks failed").strip())


def disable_task(details: dict) -> None:
    run_schtasks(details["full_name"], "DISABLE")


def restore_task(details: dict) -> None:
    run_schtasks(details["full_name"], "ENABLE")


def execute_operation(payload: dict) -> dict:
    op = payload["op"]
    item = payload["item"]
    kind = item["kind"]
    details = item["details"]

    if op == "disable":
        if kind == "registry":
            disable_registry(details)
        elif kind == "folder":
            disable_folder(details)
        elif kind == "task":
            disable_task(details)
        else:
            raise ValueError(f"未知启动项类型：{kind}")
        return {"success": True, "item": item}

    if op == "restore":
        if kind == "registry":
            restore_registry(details)
        elif kind == "folder":
            restore_folder(details)
        elif kind == "task":
            restore_task(details)
        else:
            raise ValueError(f"未知启动项类型：{kind}")
        return {"success": True, "item": item}

    raise ValueError(f"未知操作：{op}")


def run_elevated_operation(payload: dict) -> dict:
    ensure_data_dirs()
    op_id = uuid.uuid4().hex
    op_path = OPS_DIR / f"{op_id}.json"
    result_path = OPS_DIR / f"{op_id}.result.json"
    payload = dict(payload)
    payload["result_path"] = str(result_path)
    op_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if getattr(sys, "frozen", False):
        lp_file = sys.executable
        params = f'--elevated-op "{op_path}"'
    else:
        lp_file = sys.executable
        params = f'"{Path(__file__).resolve()}" --elevated-op "{op_path}"'

    exit_code = shell_execute_runas_and_wait(lp_file, params)
    if not result_path.exists():
        if exit_code == 1223:
            return {"success": False, "cancelled": True, "error": "用户取消了管理员权限确认。"}
        return {"success": False, "error": f"管理员操作未返回结果，退出码：{exit_code}"}
    try:
        return json.loads(result_path.read_text(encoding="utf-8"))
    finally:
        try:
            op_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)
        except Exception:
            pass


def shell_execute_runas_and_wait(lp_file: str, params: str) -> int:
    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    INFINITE = 0xFFFFFFFF

    class SHELLEXECUTEINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("fMask", ctypes.c_ulong),
            ("hwnd", ctypes.c_void_p),
            ("lpVerb", ctypes.c_wchar_p),
            ("lpFile", ctypes.c_wchar_p),
            ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p),
            ("nShow", ctypes.c_int),
            ("hInstApp", ctypes.c_void_p),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", ctypes.c_wchar_p),
            ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_ulong),
            ("hIcon", ctypes.c_void_p),
            ("hProcess", ctypes.c_void_p),
        ]

    info = SHELLEXECUTEINFO()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFO)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.hwnd = None
    info.lpVerb = "runas"
    info.lpFile = lp_file
    info.lpParameters = params
    info.lpDirectory = str(Path(lp_file).parent)
    info.nShow = SW_HIDE

    ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info))
    if not ok:
        return ctypes.windll.kernel32.GetLastError()
    ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, INFINITE)
    exit_code = ctypes.c_ulong()
    ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
    ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return int(exit_code.value)


def handle_elevated_op(path: str) -> int:
    result_path = None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        result_path = Path(payload["result_path"])
        result = execute_operation(payload)
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    except Exception as exc:
        if result_path is None:
            try:
                raw = json.loads(Path(path).read_text(encoding="utf-8"))
                result_path = Path(raw["result_path"])
            except Exception:
                result_path = None
        if result_path:
            result_path.write_text(
                json.dumps({"success": False, "error": str(exc), "traceback": traceback.format_exc()}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return 1


class StartupAdvisorApp:
    def __init__(self, root: Tk):
        self.root = root
        self.root.title("Windows 启动项管理")
        self.root.geometry("1180x720")
        self.entries: list[StartupEntry] = []
        self.displayed: dict[str, StartupEntry] = {}
        self.backups = BackupStore()

        self.search_var = StringVar()
        self.filter_var = StringVar(value="全部")
        self.status_var = StringVar(value="准备就绪")

        self.build_ui()
        self.refresh()

    def build_ui(self) -> None:
        toolbar = ttk.Frame(self.root, padding=(10, 8))
        toolbar.pack(fill=X)

        ttk.Button(toolbar, text="刷新", command=self.refresh).pack(side=LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="关闭启动", command=self.disable_selected).pack(side=LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="恢复启动", command=self.restore_selected).pack(side=LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="打开位置", command=self.open_selected_location).pack(side=LEFT, padx=(0, 8))
        ttk.Button(toolbar, text="查看详情", command=self.show_selected_details).pack(side=LEFT, padx=(0, 16))

        ttk.Label(toolbar, text="筛选").pack(side=LEFT)
        filter_box = ttk.Combobox(
            toolbar,
            textvariable=self.filter_var,
            values=["全部", "可以关闭", "谨慎关闭", "建议保留", "需判断", "已关闭"],
            state="readonly",
            width=10,
        )
        filter_box.pack(side=LEFT, padx=(6, 12))
        filter_box.bind("<<ComboboxSelected>>", lambda _event: self.populate())

        ttk.Label(toolbar, text="搜索").pack(side=LEFT)
        search = ttk.Entry(toolbar, textvariable=self.search_var, width=28)
        search.pack(side=LEFT, padx=(6, 0))
        search.bind("<KeyRelease>", lambda _event: self.populate())

        main = ttk.PanedWindow(self.root, orient="horizontal")
        main.pack(fill=BOTH, expand=True, padx=10, pady=(0, 8))

        table_frame = ttk.Frame(main)
        detail_frame = ttk.Frame(main, padding=(8, 0, 0, 0))
        main.add(table_frame, weight=4)
        main.add(detail_frame, weight=2)

        columns = ("recommendation", "status", "source", "admin", "path")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="名称")
        self.tree.heading("recommendation", text="建议")
        self.tree.heading("status", text="状态")
        self.tree.heading("source", text="来源")
        self.tree.heading("admin", text="权限")
        self.tree.heading("path", text="发布者/路径")

        self.tree.column("#0", width=210, minwidth=150)
        self.tree.column("recommendation", width=90, anchor="center")
        self.tree.column("status", width=110, anchor="center")
        self.tree.column("source", width=170)
        self.tree.column("admin", width=70, anchor="center")
        self.tree.column("path", width=320)

        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.pack(side=LEFT, fill=BOTH, expand=True)
        yscroll.pack(side=RIGHT, fill=Y)
        xscroll.pack(side="bottom", fill=X)

        self.tree.tag_configure("close", foreground="#0b6b2b")
        self.tree.tag_configure("caution", foreground="#9a5b00")
        self.tree.tag_configure("keep", foreground="#666666")
        self.tree.tag_configure("disabled", foreground="#777777")
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self.show_selected_details())

        ttk.Label(detail_frame, text="详情").pack(anchor="w")
        self.details_text = Text(detail_frame, wrap="word", height=12, padx=8, pady=8)
        self.details_text.pack(fill=BOTH, expand=True)
        self.details_text.configure(state="disabled")

        status = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        status.pack(fill=X)
        ttk.Label(status, textvariable=self.status_var).pack(anchor="w")

    def refresh(self) -> None:
        self.status_var.set("正在扫描启动项...")
        self.tree.delete(*self.tree.get_children())
        self.displayed.clear()

        def worker():
            try:
                entries = scan_entries()
                self.root.after(0, lambda: self.finish_refresh(entries, None))
            except Exception as exc:
                self.root.after(0, lambda: self.finish_refresh([], exc))

        threading.Thread(target=worker, daemon=True).start()

    def finish_refresh(self, entries: list[StartupEntry], error: Exception | None) -> None:
        if error:
            messagebox.showerror("扫描失败", str(error))
            self.status_var.set("扫描失败")
            return
        self.entries = entries
        self.backups.load()
        self.populate()
        self.status_var.set(f"已扫描 {len(entries)} 个启动项。")

    def populate(self) -> None:
        selected = self.selected_entry_id()
        self.tree.delete(*self.tree.get_children())
        self.displayed.clear()
        filter_value = self.filter_var.get()
        search = self.search_var.get().strip().lower()

        for entry in self.entries:
            if filter_value != "全部":
                if filter_value == "已关闭":
                    if not entry.status.startswith("已关闭"):
                        continue
                elif entry.recommendation != filter_value:
                    continue
            haystack = f"{entry.name} {entry.command} {entry.source} {entry.path_hint}".lower()
            if search and search not in haystack:
                continue

            tag = self.tag_for(entry)
            admin = "需要" if entry.requires_admin else "普通"
            iid = entry.id
            suffix = 1
            while iid in self.displayed:
                suffix += 1
                iid = f"{entry.id}#{suffix}"
            self.displayed[iid] = entry
            self.tree.insert(
                "",
                END,
                iid=iid,
                text=entry.name,
                values=(entry.recommendation, entry.status, entry.source, admin, entry.path_hint or entry.command),
                tags=(tag,),
            )

        if selected and selected in self.displayed:
            self.tree.selection_set(selected)
            self.tree.focus(selected)
        elif self.tree.get_children():
            first = self.tree.get_children()[0]
            self.tree.selection_set(first)
            self.tree.focus(first)
        self.show_selected_details()

    def tag_for(self, entry: StartupEntry) -> str:
        if entry.status.startswith("已关闭"):
            return "disabled"
        if entry.recommendation == "可以关闭":
            return "close"
        if entry.recommendation == "谨慎关闭":
            return "caution"
        if entry.recommendation == "建议保留":
            return "keep"
        return ""

    def selected_entry_id(self) -> str | None:
        selected = self.tree.selection()
        return selected[0] if selected else None

    def selected_entry(self) -> StartupEntry | None:
        selected = self.selected_entry_id()
        if not selected:
            return None
        return self.displayed.get(selected)

    def show_selected_details(self) -> None:
        entry = self.selected_entry()
        self.details_text.configure(state="normal")
        self.details_text.delete("1.0", END)
        if not entry:
            self.details_text.insert(END, "未选择启动项。")
        else:
            lines = [
                f"名称：{entry.name}",
                f"建议：{entry.recommendation}",
                f"原因：{entry.reason}",
                f"状态：{entry.status}",
                f"来源：{entry.source}",
                f"权限：{'需要管理员权限' if entry.requires_admin else '普通权限'}",
                f"路径：{entry.path_hint}",
                "",
                "命令：",
                entry.command,
                "",
                "原始信息：",
                json.dumps(entry.details, ensure_ascii=False, indent=2),
            ]
            self.details_text.insert(END, "\n".join(lines))
        self.details_text.configure(state="disabled")

    def disable_selected(self) -> None:
        entry = self.selected_entry()
        if not entry:
            return
        if entry.status.startswith("已关闭"):
            messagebox.showinfo("无需关闭", "这个启动项已经处于已关闭状态。")
            return
        if entry.recommendation == "建议保留":
            confirm = messagebox.askyesno(
                "确认关闭",
                f"“{entry.name}”被标记为建议保留。\n\n仍要关闭吗？\n\n关闭只影响下次开机自动运行，不会卸载软件，也不会结束当前正在运行的程序。",
            )
        else:
            confirm = messagebox.askyesno(
                "确认关闭启动项",
                f"确定关闭“{entry.name}”的开机自启动吗？\n\n关闭只影响下次开机自动运行，不会卸载软件，也不会结束当前正在运行的程序。",
            )
        if not confirm:
            return

        item = build_backup_item(entry)
        payload = {"op": "disable", "item": item}
        result = self.run_operation_with_privilege(payload, entry.requires_admin)
        if result.get("success"):
            item = result.get("item", item)
            self.backups.put(entry.id, item)
            self.status_var.set(f"已关闭：{entry.name}")
            self.refresh()
        else:
            messagebox.showwarning("未关闭", result.get("error", "操作失败。"))
            self.status_var.set(f"未关闭：{entry.name}")

    def restore_selected(self) -> None:
        entry = self.selected_entry()
        if not entry:
            return
        backup_item = self.backups.get(entry.id)
        if not backup_item:
            messagebox.showinfo("没有备份", "这个启动项没有可恢复备份。")
            return
        confirm = messagebox.askyesno("确认恢复", f"恢复“{entry.name}”的开机自启动吗？")
        if not confirm:
            return

        payload = {"op": "restore", "item": backup_item}
        result = self.run_operation_with_privilege(payload, bool(backup_item.get("requires_admin")))
        if result.get("success"):
            self.backups.remove(entry.id)
            self.status_var.set(f"已恢复：{entry.name}")
            self.refresh()
        else:
            messagebox.showwarning("未恢复", result.get("error", "操作失败。"))
            self.status_var.set(f"未恢复：{entry.name}")

    def run_operation_with_privilege(self, payload: dict, prefer_admin: bool) -> dict:
        if prefer_admin and not is_admin():
            return run_elevated_operation(payload)
        try:
            return execute_operation(payload)
        except PermissionError as exc:
            if not is_admin():
                return run_elevated_operation(payload)
            return {"success": False, "error": str(exc)}
        except RuntimeError as exc:
            text = str(exc)
            if not is_admin() and any(keyword in text.lower() for keyword in ["access is denied", "拒绝访问", "权限"]):
                return run_elevated_operation(payload)
            return {"success": False, "error": text}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def open_selected_location(self) -> None:
        entry = self.selected_entry()
        if not entry:
            return
        target = entry.path_hint
        if entry.kind == "folder":
            target = entry.details.get("original_path", target)
            if entry.status.startswith("已关闭"):
                target = entry.details.get("disabled_path", target)
        if target and Path(expand_env(target)).exists():
            subprocess.Popen(["explorer.exe", f"/select,{expand_env(target)}"])
            return
        if entry.kind == "registry":
            subprocess.Popen(["regedit.exe"])
            return
        if entry.kind == "task":
            subprocess.Popen(["taskschd.msc"], shell=True)
            return
        webbrowser.open(str(target or DATA_DIR))


def dump_scan_json() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    data = [asdict(entry) for entry in scan_entries()]
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows startup item advisor")
    parser.add_argument("--scan-json", action="store_true", help="Print scanned startup entries as JSON.")
    parser.add_argument("--elevated-op", help="Internal elevated operation payload.")
    args = parser.parse_args(argv)

    ensure_data_dirs()
    if args.elevated_op:
        return handle_elevated_op(args.elevated_op)
    if args.scan_json:
        return dump_scan_json()

    root = Tk()
    app = StartupAdvisorApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
