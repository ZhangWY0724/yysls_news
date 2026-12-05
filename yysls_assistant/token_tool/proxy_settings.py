from __future__ import annotations

import ctypes
import json
import winreg
from pathlib import Path
from typing import Any

from cert_manager import APP_DATA_DIR

REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
BACKUP_FILE = APP_DATA_DIR / "proxy_backup.json"

INTERNET_OPTION_SETTINGS_CHANGED = 39
INTERNET_OPTION_REFRESH = 37
DEFAULT_OVERRIDE = "localhost;127.*;10.*;172.16.*;172.17.*;172.18.*;172.19.*;172.20.*;172.21.*;172.22.*;172.23.*;172.24.*;172.25.*;172.26.*;172.27.*;172.28.*;172.29.*;172.30.*;172.31.*;192.168.*;<local>"


def _refresh_system_proxy() -> None:
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
        wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)
    except Exception:
        pass


def _read_reg_value(key: Any, name: str) -> tuple[bool, Any]:
    try:
        val, _ = winreg.QueryValueEx(key, name)
        return True, val
    except FileNotFoundError:
        return False, None


def get_current_proxy_settings() -> dict[str, Any]:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
        en_exists, en_val = _read_reg_value(key, "ProxyEnable")
        srv_exists, srv_val = _read_reg_value(key, "ProxyServer")
        ovr_exists, ovr_val = _read_reg_value(key, "ProxyOverride")
    return {
        "proxy_enable": int(en_val) if en_exists and en_val is not None else 0,
        "proxy_server": str(srv_val) if srv_exists and srv_val is not None else "",
        "proxy_override": str(ovr_val) if ovr_exists and ovr_val is not None else "",
        "has_server": srv_exists,
        "has_override": ovr_exists,
    }


def _apply_proxy_settings(enable: int, server: str | None, override: str | None) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable))
        if server is not None:
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        if override is not None:
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
    _refresh_system_proxy()


def enable_system_proxy(host: str, port: int) -> None:
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    target = f"{host}:{port}"
    current = get_current_proxy_settings()

    # 仅在没有未恢复备份时写入原始代理状态，避免重复开启覆盖原始备份
    if not BACKUP_FILE.exists():
        # 如果当前本身就指向我们自己之前的残留代理，兜底备份为关闭状态
        if current["proxy_enable"] == 1 and current["proxy_server"].startswith("127.0.0.1:188"):
            backup = {"proxy_enable": 0, "proxy_server": "", "proxy_override": current["proxy_override"]}
        else:
            backup = current
        BACKUP_FILE.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    _apply_proxy_settings(1, target, DEFAULT_OVERRIDE)


def restore_system_proxy() -> bool:
    """将系统代理精准恢复到开启抓取前的状态"""
    if not BACKUP_FILE.exists():
        return False
    try:
        backup = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
        _apply_proxy_settings(
            int(backup.get("proxy_enable", 0)),
            str(backup.get("proxy_server", "")),
            str(backup.get("proxy_override", DEFAULT_OVERRIDE)),
        )
    finally:
        try:
            BACKUP_FILE.unlink()
        except Exception:
            pass
    return True


def recover_if_dirty_on_startup() -> bool:
    """若上次进程异常退出残留了代理备份且仍指向本工具端口，自动恢复系统代理"""
    if not BACKUP_FILE.exists():
        return False
    current = get_current_proxy_settings()
    if current["proxy_enable"] == 1 and current["proxy_server"].startswith("127.0.0.1:"):
        return restore_system_proxy()
    try:
        BACKUP_FILE.unlink()
    except Exception:
        pass
    return False


def force_disable_system_proxy() -> None:
    """应急一键关闭系统代理（用于极端情况手动修复上网）"""
    if BACKUP_FILE.exists():
        try:
            BACKUP_FILE.unlink()
        except Exception:
            pass
    _apply_proxy_settings(0, "", None)
