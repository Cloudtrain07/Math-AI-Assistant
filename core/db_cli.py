"""数据库命令行工具（第一阶段）：迁移、建账号、旧 JSON 导入。

用法（在项目根目录、已配置 .env 的 MAA_DB_* 后执行）：

  python -m core.db_cli migrate
      空库初始化 / 增量迁移 / 重复执行（幂等，含中断后恢复）
  python -m core.db_cli status
      查看当前结构版本与各迁移校验值
  python -m core.db_cli create-account --username user1 [--display-name 张三] [--level 高中]
      创建账号：密码经终端无回显输入（两次确认）
  python -m core.db_cli import-json --source-dir <受控数据目录> --dry-run
      预览：只读校验与逐日对账，不写任何数据
  python -m core.db_cli import-json --source-dir <受控数据目录> --apply
      执行导入：单事务提交；历史基数冲突时明确报告并整体回滚

配置读取顺序：系统环境变量 → Git 已忽略的 .env（MAA_DB_HOST / MAA_DB_PORT /
MAA_DB_NAME / MAA_DB_USER / MAA_DB_PASSWORD）。任何输出都不包含密码、
哈希或数据库凭据。
"""

from __future__ import annotations

import argparse
import getpass
import sys

from core.config import load_env_file

LEVELS = ("小学", "初中", "高中", "大学")


def _load_config():
    """加载 .env 与 MAA_DB_* 配置；返回 (DatabaseConfig, Database)。"""
    from core.db.config import db_config_from_env
    from core.db.connection import Database
    from core.db.errors import DatabaseError

    load_env_file()
    try:
        config = db_config_from_env()
    except DatabaseError as exc:
        raise SystemExit(f"配置错误：{exc}") from None
    try:
        return config, Database(config)
    except DatabaseError as exc:
        raise SystemExit(
            f"无法连接数据库 {config.host}:{config.port}/{config.database}：{exc}"
        ) from None


def cmd_migrate(args) -> int:
    from core.db import migrations

    _config, db = _load_config()
    try:
        # 幂等执行：重复 migrate 校验既有版本校验值后不做任何变更；
        # 中断后恢复依赖语句幂等（IF NOT EXISTS）+ 版本后置记录
        migrations._ensure_registry(db)
        applied_before = set(migrations._load_applied(db))
        migrations.run_migrations(db)
        applied = migrations._load_applied(db)
    except Exception as exc:
        print(f"迁移失败：{exc}")
        return 1
    finally:
        db.close_all()
    newly = sorted(set(applied) - applied_before)
    if newly:
        print(f"本次应用迁移版本：{newly}")
    else:
        print("没有需要应用的新迁移。")
    for version in sorted(applied):
        row = applied[version]
        print(f"  版本 {version} · {row['name']} · 校验值 {row['checksum'][:16]}…")
    print(f"当前结构版本：{max(applied) if applied else '（空）'}")
    return 0


def cmd_status(args) -> int:
    from core.db import migrations

    _config, db = _load_config()
    try:
        migrations._ensure_registry(db)
        applied = migrations._load_applied(db)
    except Exception as exc:
        print(f"查询失败：{exc}")
        return 1
    finally:
        db.close_all()
    if not applied:
        print("数据库结构尚未初始化（请运行 migrate）。")
        return 0
    for version in sorted(applied):
        row = applied[version]
        print(f"  版本 {version} · {row['name']} · 校验值 {row['checksum'][:16]}…")
    print(f"当前结构版本：{max(applied)}（代码要求 {migrations.MAX_SCHEMA_VERSION}）")
    return 0


def _prompt_password() -> str:
    """终端无回显输入密码，两次一致才接受；输入来自终端而非命令行参数。

    仅在标准输入是真实终端时使用 getpass（Windows 下 getpass 走控制台
    API，无控制台的管道/脚本环境会永久阻塞）；非终端环境（脚本化验收）
    改从标准输入读两行，读到的内容不回显、不打印。
    """
    if sys.stdin.isatty():
        first = getpass.getpass("设置账号密码（输入不回显）：")
        if not first.strip():
            print("密码不能为空。")
            raise SystemExit(1)
        second = getpass.getpass("再次输入确认：")
    else:
        print("（非终端环境：从标准输入读取密码两行，用于脚本化验收）", file=sys.stderr)
        first = sys.stdin.readline().rstrip("\r\n")
        if not first.strip():
            print("密码不能为空。")
            raise SystemExit(1)
        second = sys.stdin.readline().rstrip("\r\n")
    if first != second:
        print("两次输入不一致，未创建账号。")
        raise SystemExit(1)
    return first


def cmd_create_account(args) -> int:
    from core.db import accounts_store
    from core.db.errors import DatabaseError

    if args.level not in LEVELS:
        print(f"学段必须是 {'、'.join(LEVELS)} 之一。")
        return 1
    password = _prompt_password()
    _config, db = _load_config()
    try:
        account = accounts_store.create_account(
            db,
            args.username,
            password,
            display_name=args.display_name,
            level=args.level,
            enabled=not args.disabled,
        )
    except accounts_store.InvalidUsernameError as exc:
        print(f"创建失败：{exc}")
        return 1
    except DatabaseError as exc:
        print(f"创建失败：{exc}")
        return 2
    except Exception as exc:
        # 用户名冲突（主键重复）等业务失败按类型脱敏提示
        print(f"创建失败：{type(exc).__name__}（用户名可能已存在，或数据库暂时不可用）")
        return 2
    finally:
        db.close_all()
    print(
        f"账号已创建：{account['username']}"
        f"（显示名 {account['display_name']}，学段 {account['level']}，"
        f"{'启用' if account['enabled'] else '停用'}）"
    )
    return 0


def cmd_import_json(args) -> int:
    from core.db.errors import DatabaseError
    from core.db.importer import (
        ImportConflictError,
        ImportSourceError,
        apply_import,
        reconcile_readonly,
    )

    if args.dry_run == args.apply:
        print("必须且只能选择 --dry-run 或 --apply 之一。")
        return 1
    _config, db = _load_config()
    try:
        if args.dry_run:
            report = reconcile_readonly(db, args.source_dir)
            db.close_all()
        else:
            report = apply_import(db, args.source_dir)
            db.close_all()
    except ImportSourceError as exc:
        db.close_all()
        print(f"导入中止：{exc}")
        return 1
    except ImportConflictError as exc:
        db.close_all()
        print("导入已回滚：数据库未做任何变更。")
        print(exc.report.render())
        return 2
    except DatabaseError as exc:
        db.close_all()
        print(f"导入失败：{exc}")
        return 2
    print(report.render())
    return 0 if report.ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.db_cli",
        description="MySQL 数据库命令行工具（迁移 / 建账号 / 旧 JSON 导入）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    migrate = sub.add_parser("migrate", help="空库初始化 / 增量迁移 / 重复执行")
    migrate.set_defaults(func=cmd_migrate)

    status = sub.add_parser("status", help="查看当前结构版本与校验值")
    status.set_defaults(func=cmd_status)

    create = sub.add_parser("create-account", help="创建账号（密码无回显输入）")
    create.add_argument("--username", required=True, help="用户名（1~32 位，字母数字下划线中文连字符）")
    create.add_argument("--display-name", default=None, help="显示名（缺省同用户名）")
    create.add_argument("--level", default="高中", help=f"学段：{'、'.join(LEVELS)}（默认高中）")
    create.add_argument("--disabled", action="store_true", help="创建为停用状态")
    create.set_defaults(func=cmd_create_account)

    import_json = sub.add_parser("import-json", help="导入旧 JSON 数据（accounts.json + usage_daily.json）")
    import_json.add_argument(
        "--source-dir", required=True, help="受控数据目录：其中读取 accounts.json 与 usage_daily.json"
    )
    group = import_json.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="预览：只读校验与对账，不写库")
    group.add_argument("--apply", action="store_true", help="执行导入（单事务，冲突整体回滚）")
    import_json.set_defaults(func=cmd_import_json)

    return parser


def main() -> int:
    # 显式跳转系统路径：脚本目录不可信，命令行工具只从项目内导入
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
