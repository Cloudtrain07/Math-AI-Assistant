# -*- coding: utf-8 -*-
"""数据库不可用场景：启动失败脱敏报错，禁止回写旧账号与用量 JSON。

不依赖真实 MySQL：以"回环已关闭端口"模拟连不上的数据库服务器。
"""

import hashlib
import json
import socket

import pytest

from core.db.config import DatabaseConfig
from core.db.connection import Database
from core.db.errors import DatabaseUnavailableError


def _closed_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _digest(path) -> tuple[str, float]:
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), path.stat().st_mtime_ns


def _secret_values() -> list[str]:
    # 凭据来自本机 .env / 测试环境变量，确保这些值绝不出现在对外错误里
    import os
    from pathlib import Path

    from dotenv import dotenv_values

    env_values = dotenv_values(Path(__file__).resolve().parents[1] / ".env") or {}
    values = []
    for name in ("MAA_DB_PASSWORD", "MAA_TEST_DB_PASSWORD", "MAA_DB_USER"):
        value = os.getenv(name) or env_values.get(name)
        if value:
            values.append(value)
    return [v for v in values if len(v) >= 3]


def test_database_connect_failure_raises_sanitized_error():
    db = Database(
        DatabaseConfig(
            host="127.0.0.1",
            port=_closed_port(),
            database="maa_unreachable",
            user="someone",
            password="not-a-real-password",
        )
    )
    with pytest.raises(DatabaseUnavailableError) as excinfo:
        db.query_one("SELECT 1")
    message = str(excinfo.value)
    # 脱敏：不含密码、用户名或驱动原文（pymysql/OperationalError/errno 等）
    for secret in _secret_values() + ["not-a-real-password", "someone", "pymysql", "OperationalError"]:
        assert secret not in message
    assert "数据库" in message


def test_partial_db_config_fails_startup_and_keeps_json(tmp_path, monkeypatch):
    """只保留部分数据库配置（如移除 MAA_DB_NAME）：正常启动必须报脱敏错误，
    不得静默退回 JSON、不得创建/回写账号与用量 JSON。"""
    import os
    from pathlib import Path

    from core.runtime import build_runtime

    accounts_path = tmp_path / "accounts.json"
    usage_path = tmp_path / "usage_daily.json"
    usage_path.write_text(
        json.dumps({"2026-01-10": {"keep1": 123, "__total__": 123}}, ensure_ascii=False),
        encoding="utf-8",
    )
    usage_before = _digest(usage_path)

    # 只配置 HOST/PORT/USER/PASSWORD，缺少 MAA_DB_NAME
    for name in ("MAA_DB_HOST", "MAA_DB_PORT", "MAA_DB_USER", "MAA_DB_PASSWORD"):
        monkeypatch.setenv(name, {"MAA_DB_HOST": "127.0.0.1", "MAA_DB_PORT": "3306",
                                  "MAA_DB_USER": "someone",
                                  "MAA_DB_PASSWORD": "not-a-real-password"}[name])
    monkeypatch.delenv("MAA_DB_NAME", raising=False)

    with pytest.raises(Exception) as excinfo:
        build_runtime(
            env_file=tmp_path / "missing.env",
            providers_file=tmp_path / "missing.providers.json",
            accounts_path=accounts_path,
            data_dir=tmp_path / "data",
            database_from_env=True,  # 正常启动语义：必须 MySQL
        )
    message = str(excinfo.value)
    # 报错列出缺失的必需变量名（不含值），且不含凭据与驱动原文
    assert "MAA_DB_NAME" in message
    for secret in ["not-a-real-password", "someone", "pymysql"]:
        assert secret not in message
    # 未退回 JSON：accounts.json 未被创建，用量 JSON 原样
    assert not accounts_path.exists()
    assert _digest(usage_path) == usage_before
    # data 目录也没有产生任何账号文件
    assert not (tmp_path / "data" / "accounts.json").exists()


def test_startup_failure_is_sanitized_and_json_untouched(tmp_path, monkeypatch):
    """配置完整但连不上：启动检查失败，旧 JSON 校验值与修改时间不变。"""
    from core.runtime import build_runtime

    accounts_path = tmp_path / "accounts.json"
    accounts_path.write_text(
        json.dumps(
            [
                {
                    "username": "keep1",
                    "password": "keep-pw",
                    "display_name": "keep1",
                    "level": "高中",
                    "enabled": True,
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    usage_path = tmp_path / "usage_daily.json"
    usage_path.write_text(
        json.dumps({"2026-01-10": {"keep1": 123, "__total__": 123}}, ensure_ascii=False),
        encoding="utf-8",
    )
    accounts_before = _digest(accounts_path)
    usage_before = _digest(usage_path)

    monkeypatch.setenv("MAA_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("MAA_DB_PORT", str(_closed_port()))
    monkeypatch.setenv("MAA_DB_NAME", "maa_unreachable")
    monkeypatch.setenv("MAA_DB_USER", "someone")
    monkeypatch.setenv("MAA_DB_PASSWORD", "not-a-real-password")

    with pytest.raises(DatabaseUnavailableError) as excinfo:
        build_runtime(
            env_file=tmp_path / "missing.env",
            providers_file=tmp_path / "missing.providers.json",
            accounts_path=accounts_path,
            data_dir=tmp_path / "data",
            database_from_env=True,  # 正常启动语义：必须 MySQL
        )
    message = str(excinfo.value)
    for secret in ["not-a-real-password", "someone", "pymysql", "OperationalError"]:
        assert secret not in message

    # 禁止回写旧账号和用量 JSON：内容与修改时间都未变
    assert _digest(accounts_path) == accounts_before
    assert _digest(usage_path) == usage_before


def test_isolated_mode_ignores_business_db_env(tmp_path, monkeypatch):
    """--isolated 显式选择临时 JSON 模式：存在业务 MAA_DB_* 环境变量也不连库。"""
    from pathlib import Path
    from types import SimpleNamespace

    import api

    monkeypatch.setenv("MAA_DB_NAME", "maa_dev")
    monkeypatch.setenv("MAA_DB_USER", "someone")
    monkeypatch.setenv("MAA_DB_PASSWORD", "not-a-real-password")
    args = SimpleNamespace(isolated=True)
    runtime, temp_root = api._build_runtime_for_args(args)
    try:
        assert runtime.database is None  # 未连接业务库
        assert temp_root is not None
        # isolated 的账号仍生成在临时目录（显式 JSON 模式）
        assert (Path(temp_root) / "accounts.json").exists()
    finally:
        if temp_root is not None:
            import shutil

            shutil.rmtree(temp_root, ignore_errors=True)


def test_runtime_error_messages_stay_sanitized():
    from core.db.errors import unwrap

    with pytest.raises(DatabaseUnavailableError) as excinfo:
        unwrap(RuntimeError("errno 2003 host 'secret-host' user 'someone'"))
    wrapped = excinfo.value
    message = str(wrapped)
    assert "secret-host" not in message
    assert "someone" not in message
    assert wrapped.__cause__ is not None  # 原始异常保留供按类型排查


def test_runtime_db_down_returns_503_to_caller(tmp_path, monkeypatch):
    """运行中数据库连不上：登录与会话校验对调用方返回脱敏 503（不伪装 401）。"""
    from fastapi.testclient import TestClient

    from api import create_api_app
    from core.runtime import build_runtime

    # 应用启动时数据库可用（迁移过的库），请求阶段把库指向已关闭端口
    # ——通过替换单个连接配置模拟"运行中不可达"，不动其他组件。
    runtime = build_runtime(
        env_file=tmp_path / "missing.env",
        providers_file=tmp_path / "missing.providers.json",
        accounts_path=tmp_path / "accounts.json",
        data_dir=tmp_path / "data",
    )
    runtime.database = Database(
        DatabaseConfig(
            host="127.0.0.1",
            port=_closed_port(),
            database="maa_unreachable",
            user="someone",
            password="not-a-real-password",
        )
    )
    app = create_api_app(runtime)
    with TestClient(app) as client:
        login = client.post(
            "/api/login", json={"username": "user1", "password": "pw"}
        )
        assert login.status_code == 503
        assert "不可用" in login.json()["detail"]
        # 带 Cookie 的会话校验需要查库：库不可用时同样 503（不是 401）
        client.cookies.set("maa_session", "stale-token")
        me = client.get("/api/me")
        assert me.status_code == 503
        assert "不可用" in me.json()["detail"]
        # 503 详情不含凭据或驱动原文
        for secret in ["not-a-real-password", "someone", "pymysql"]:
            assert secret not in login.text
            assert secret not in me.text


def test_missing_all_db_config_fails_normal_startup(tmp_path, monkeypatch, capsys):
    """正常入口在完全缺少 MAA_DB_* 配置时报缺配置错误退出，不回退 JSON。"""
    import os
    from types import SimpleNamespace

    import api
    import core.runtime as runtime_module

    # 模拟“系统环境与 .env 均无任何 MAA_DB_* 配置”的机器
    for name in ("MAA_DB_HOST", "MAA_DB_PORT", "MAA_DB_NAME",
                 "MAA_DB_USER", "MAA_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime_module, "load_env_file", lambda *a, **k: None)
    monkeypatch.setattr(runtime_module, "DEFAULT_DATABASE_FROM_ENV", True)

    accounts_path = tmp_path / "accounts.json"
    args = SimpleNamespace(isolated=False)
    with pytest.raises(SystemExit) as excinfo:
        api._build_runtime_for_args(args)
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    # 明确报缺配置并列出缺失变量名（不含值）
    assert "数据库配置不完整" in out
    assert "MAA_DB_NAME" in out and "MAA_DB_USER" in out and "MAA_DB_PASSWORD" in out
    # 未回退 JSON：没有创建明文账号文件
    assert not accounts_path.exists()


def test_missing_config_also_fails_in_build_runtime(tmp_path, monkeypatch):
    """build_runtime 缺省（正常启动语义）在无配置时同样报缺配置。"""
    import core.runtime as runtime_module

    for name in ("MAA_DB_HOST", "MAA_DB_PORT", "MAA_DB_NAME",
                 "MAA_DB_USER", "MAA_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runtime_module, "load_env_file", lambda *a, **k: None)
    monkeypatch.setattr(runtime_module, "DEFAULT_DATABASE_FROM_ENV", True)

    with pytest.raises(Exception) as excinfo:
        runtime_module.build_runtime(
            env_file=tmp_path / "missing.env",
            providers_file=tmp_path / "missing.providers.json",
            accounts_path=tmp_path / "accounts.json",
            data_dir=tmp_path / "data",
        )
    message = str(excinfo.value)
    assert "MAA_DB_NAME" in message and "MAA_DB_PASSWORD" in message
    assert not (tmp_path / "accounts.json").exists()  # 未生成明文账号文件
