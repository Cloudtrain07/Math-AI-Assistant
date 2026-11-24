"""Start the local Windows MySQL instance used by the double-click launcher."""

from __future__ import annotations

import configparser
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from core.config import load_env_file
from core.db.config import db_config_from_env
from core.db.errors import DatabaseError

_SERVICE = "MySQL84Lab"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_START_TIMEOUT = 25


def _installed_server(port: int) -> tuple[Path, Path]:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{_SERVICE}") as key:
            image = os.path.expandvars(winreg.QueryValueEx(key, "ImagePath")[0])
    except OSError:
        raise DatabaseError(f"本机 MySQL 未监听端口 {port}，且未找到 {_SERVICE} 服务。") from None

    executable = re.match(r'^\s*(?:"([^"]+)"|(.+?\.exe))(?=\s|$)', image, re.I)
    option_file = re.search(r'(?:^|\s)--defaults-file=(?:"([^"]+)"|(\S+))(?=\s|$)', image, re.I)
    if not executable or not option_file:
        raise DatabaseError(f"无法识别 {_SERVICE} 的 MySQL 程序或配置文件。")
    server = Path(executable[1] or executable[2])
    defaults = Path(option_file[1] or option_file[2])
    if server.name.lower() != "mysqld.exe" or not server.is_file() or not defaults.is_file():
        raise DatabaseError(f"{_SERVICE} 的 MySQL 程序或配置文件不存在。")

    settings = configparser.ConfigParser(interpolation=None, allow_no_value=True, strict=False)
    try:
        with defaults.open(encoding="utf-8-sig") as handle:
            settings.read_file(handle)
        service_port = settings.getint("mysqld", "port", fallback=3306)
    except (OSError, ValueError, configparser.Error):
        raise DatabaseError(f"无法读取 {_SERVICE} 的 MySQL 端口配置。") from None
    if service_port != port:
        raise DatabaseError(f"{_SERVICE} 的 MySQL 端口为 {service_port}，应用配置的端口为 {port}。")
    return server, defaults


def ensure_local_mysql(is_listening) -> None:
    """Reuse a running instance or start the registered local Windows instance."""
    if sys.platform != "win32":
        return
    load_env_file()
    config = db_config_from_env()
    if config.host.lower() not in _LOOPBACK or is_listening(config.host, config.port):
        return

    server, defaults = _installed_server(config.port)
    print(f"正在启动本机 MySQL（{_SERVICE}）…", flush=True)
    child = None
    try:
        result = subprocess.run(
            ["sc.exe", "start", _SERVICE], capture_output=True, timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 5 and not is_listening(config.host, config.port):
            # A standard Windows account may run this installation but cannot start services.
            child = subprocess.Popen(
                [str(server), f"--defaults-file={defaults}", "--console"],
                cwd=defaults.parent, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        elif result.returncode not in (0, 5, 1056):
            raise DatabaseError(f"MySQL 服务启动失败（Windows 错误 {result.returncode}）。")
    except (OSError, subprocess.TimeoutExpired):
        raise DatabaseError("无法启动本机 MySQL，请检查 MySQL 服务和安装配置。") from None

    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        if is_listening(config.host, config.port):
            return
        if child is not None and child.poll() is not None:
            break
        time.sleep(0.25)
    raise DatabaseError(f"MySQL 未在端口 {config.port} 就绪，请查看 MySQL 错误日志。")
