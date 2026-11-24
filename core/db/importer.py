"""旧 JSON 数据导入：accounts.json + usage_daily.json → MySQL（第一阶段）。

口径：
- 预览（dry-run）只读校验与对账，不写任何数据；执行（apply）在单个
  InnoDB 事务内完成，历史基数冲突时明确报告并整体回滚；
- 历史基数用“已导入”标记列区分三种状态：已导入（标记=1，逐项核对源值，
  与库内基数不一致即冲突回滚——含“已导入 0”后再导入非零、非零改 0）、
  尚未导入（标记=0，本次写入基数并置标记）、未提供（源文件该日没有该
  键，不核对也不写入）。账号 token、全局 token、登录与提问基数全部覆盖；
- 二次导入不重复加账：与库内一致的日期原样命中跳过；首次导入之后的新
  业务增量（*_inc）与 MySQL 中已有账号的密码资料不受影响；
- __total__ 缺失时按旧逻辑用账号合计；显式 __total__ 与账号合计不同时
  保留原值，并在报告中列出差异（不把全局计数分摊给账号）；
- __logins__ / __questions__ 是全局每日次数；只存在用量的历史账号名也
  保留在日账中（用量表 account 列无外键约束）；
- 旧账号明文密码在导入时转换为带独立随机盐、参数可升级的 PBKDF2 哈希，
  用户继续用原密码登录；
- 对账报告逐日列出源值、目标历史基数和差异，包含一致的日期；预览标明
  预计写入项；全部报告与日志不包含密码、哈希或数据库凭据。
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field
from pathlib import Path

from core.db.accounts_store import validate_username
from core.db.connection import Database
from core.db.passwords import hash_password

TOTAL_KEY = "__total__"
LOGINS_KEY = "__logins__"
QUESTIONS_KEY = "__questions__"
RESERVED_KEYS = (TOTAL_KEY, LOGINS_KEY, QUESTIONS_KEY)

ACCOUNTS_FILE_NAME = "accounts.json"
USAGE_FILE_NAME = "usage_daily.json"

# 对账动作：一致（幂等命中）/ 写入（尚未导入，本次补基数）/ 冲突（已导入
# 基数与源值不同，整体回滚）/ 未提供（源文件该日无此键）
# 保留键 → 写入路由 kind（lstrip 会把 __logins__ 变成 logins__，显式映射更稳）
_GLOBAL_KINDS = {LOGINS_KEY: "logins", QUESTIONS_KEY: "questions"}

ACTION_MATCH = "match"
ACTION_WRITE = "write"
ACTION_CONFLICT = "conflict"
ACTION_ABSENT = "absent"

_ACTION_LABELS = {
    ACTION_MATCH: "一致",
    ACTION_WRITE: "将写入",
    ACTION_CONFLICT: "冲突",
    ACTION_ABSENT: "未提供",
}


class ImportSourceError(Exception):
    """源文件缺失、损坏或内容非法（消息不含文件内容细节）。"""


class ImportConflictError(Exception):
    """历史基数与源值冲突，本次导入已整体回滚；report 属性携带明细。"""

    def __init__(self, message: str, report: "ImportReport") -> None:
        super().__init__(message)
        self.report = report


@dataclass
class ImportReport:
    """导入/对账结果：逐日明细 + 可直接打印的文本。"""

    accounts_created: list[str] = field(default_factory=list)
    accounts_kept: list[str] = field(default_factory=list)
    accounts_invalid: int = 0
    day_details: list[dict] = field(default_factory=list)
    global_diffs: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    dry_run: bool = True

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def render(self) -> str:
        lines: list[str] = []
        lines.append(
            f"账号：{'将新建' if self.dry_run else '新建'} "
            f"{len(self.accounts_created)} 个（{self._names(self.accounts_created)}），"
            f"保留 MySQL 既有账号 {len(self.accounts_kept)} 个"
            f"（{self._names(self.accounts_kept)}），"
            f"非法/跳过 {self.accounts_invalid} 条"
        )
        lines.append("逐日对账（源值 → 库内历史基数 [状态]）：")
        write_dates: list[str] = []
        matched_dates: list[str] = []
        for day in self.day_details:
            parts = []
            day_writes = day_conflicts = day_matches = 0
            for item in day["items"]:
                source = item["source"]
                source_text = "未提供" if source is None else str(source)
                if item["action"] == ACTION_ABSENT:
                    parts.append(f"{item['label']} 未提供")
                    continue
                target = item["target"]
                target_text = "未导入" if not item["target_imported"] else str(target)
                label = f"{item['label']} {source_text}→{target_text}"
                if item["action"] == ACTION_CONFLICT:
                    label += (
                        f" [冲突：源值与已导入基数不同（差 {item['source'] - item['target']}）]"
                    )
                    day_conflicts += 1
                elif item["action"] == ACTION_WRITE:
                    label += f" [{_ACTION_LABELS[ACTION_WRITE]} {item['source']}]"
                    day_writes += 1
                else:
                    label += f" [{_ACTION_LABELS[ACTION_MATCH]}]"
                    day_matches += 1
                parts.append(label)
            status = []
            if day_writes:
                status.append(f"写入 {day_writes} 项")
                write_dates.append(day["date"])
            if day_matches:
                status.append(f"一致 {day_matches} 项")
            if day_conflicts:
                status.append(f"冲突 {day_conflicts} 项")
            summary = "，".join(status) if status else "无核对项"
            lines.append(f"  {day['date']}：{'；'.join(parts) if parts else summary}（{summary}）")
            if not day_writes and not day_conflicts and day_matches:
                matched_dates.append(day["date"])
        for diff in self.global_diffs:
            lines.append(
                f"全局差异：{diff['date']} 显式 __total__={diff['explicit']}，"
                f"账号合计={diff['account_sum']}，差额={diff['diff']}（按显式值保留）"
            )
        if self.dry_run:
            lines.append(
                f"预览模式：未写入任何数据。预计写入基数日期 {len(dict.fromkeys(write_dates))} 天。"
            )
        elif self.ok:
            lines.append(
                f"导入完成：全部变更已提交（新增基数日期 {len(dict.fromkeys(write_dates))} 天，"
                f"幂等命中 {len(matched_dates)} 天）。"
            )
        else:
            lines.append("导入已回滚：数据库未做任何变更。")
        return "\n".join(lines)

    @staticmethod
    def _names(names: list[str]) -> str:
        return "、".join(names) if names else "无"


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ImportSourceError(f"缺少源文件：{path.name}") from None
    except (OSError, ValueError) as exc:
        raise ImportSourceError(
            f"源文件 {path.name} 无法读取（{type(exc).__name__}），已终止导入"
        ) from exc


def read_accounts_source(source_dir: str | Path) -> tuple[list[dict], int]:
    """读取并校验 accounts.json：返回（合法条目, 非法条数）。

    合法条目含明文密码，仅在导入流程内部使用，任何输出都不携带。
    用户名按旧系统的精确匹配语义（大小写敏感）逐条校验与去重。
    """
    raw = _read_json(Path(source_dir) / ACCOUNTS_FILE_NAME)
    if not isinstance(raw, list):
        raise ImportSourceError("accounts.json 顶层必须是数组")
    valid: list[dict] = []
    invalid = 0
    for item in raw:
        if not isinstance(item, dict):
            invalid += 1
            continue
        username = str(item.get("username", "")).strip()
        password = str(item.get("password", "")).strip()
        try:
            validate_username(username)
        except Exception:
            invalid += 1
            continue
        if not password:
            invalid += 1
            continue
        valid.append(
            {
                "username": username,
                "password": password,
                "display_name": str(item.get("display_name") or username).strip() or username,
                "level": str(item.get("level") or "高中").strip() or "高中",
                "enabled": bool(item.get("enabled", True)),
            }
        )
    seen: set[str] = set()
    deduped: list[dict] = []
    for item in valid:
        if item["username"] in seen:
            invalid += 1
            continue
        seen.add(item["username"])
        deduped.append(item)
    return deduped, invalid


def read_usage_source(source_dir: str | Path) -> dict[str, dict]:
    """读取并校验 usage_daily.json：{日期: {账号或保留键: 非负整数}}。"""
    raw = _read_json(Path(source_dir) / USAGE_FILE_NAME)
    if not isinstance(raw, dict):
        raise ImportSourceError("usage_daily.json 顶层必须是对象")
    days: dict[str, dict] = {}
    for date_key, day in raw.items():
        if not isinstance(day, dict):
            continue
        try:
            datetime.date.fromisoformat(str(date_key))
        except ValueError:
            continue
        clean: dict[str, int] = {}
        for key, value in day.items():
            if not isinstance(key, str) or not key:
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number < 0:
                continue
            clean[key] = number
        days[str(date_key)] = clean
    return days


def _account_sum(day: dict) -> int:
    return sum(value for key, value in day.items() if key not in RESERVED_KEYS)


class _DatabaseReader:
    """dry-run 的只读适配（Database 原生查询，无任何写路径）。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    def query_all_accounts(self) -> list[dict]:
        return self._db.query_all("SELECT username FROM accounts")

    def account_base(self, date: str, account: str) -> dict | None:
        return self._db.query_one(
            "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
            " WHERE event_date = %s AND account = %s",
            (date, account),
        )

    def global_bases(self, date: str) -> dict | None:
        return self._db.query_one(
            "SELECT tokens_base, tokens_base_imported, logins_base,"
            " logins_base_imported, questions_base, questions_base_imported"
            " FROM global_usage_daily WHERE event_date = %s",
            (date,),
        )


class _TxnExecutor:
    """apply 的写库适配：只读查询与写入都走同一事务游标。"""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def query_all_accounts(self) -> list[dict]:
        self._cursor.execute("SELECT username FROM accounts")
        return list(self._cursor.fetchall())

    def account_base(self, date: str, account: str) -> dict | None:
        self._cursor.execute(
            "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
            " WHERE event_date = %s AND account = %s",
            (date, account),
        )
        return self._cursor.fetchone()

    def global_bases(self, date: str) -> dict | None:
        self._cursor.execute(
            "SELECT tokens_base, tokens_base_imported, logins_base,"
            " logins_base_imported, questions_base, questions_base_imported"
            " FROM global_usage_daily WHERE event_date = %s",
            (date,),
        )
        return self._cursor.fetchone()

    def insert_account(self, item: dict, password_hash: str) -> None:
        self._cursor.execute(
            "INSERT INTO accounts (username, display_name, level, enabled,"
            " password_hash, created_at, updated_at)"
            " VALUES (%s, %s, %s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())",
            (
                item["username"],
                item["display_name"],
                item["level"],
                1 if item["enabled"] else 0,
                password_hash,
            ),
        )

    def upsert_account_base(self, date: str, account: str, tokens: int) -> int:
        """原子补写账号历史基数并置“已导入”标记（增量 tokens_inc 不受影响）。

        IF 守卫保证：行已导入（标记=1）时不做任何改写。返回受影响行数——
        1 = 新插入（本事务取得写入权）、2 = 补写未导入行（取得写入权）、
        0 = 行已被并发事务导入（本事务未取得写入权，需当前读复核）。
        """
        self._cursor.execute(
            "INSERT INTO account_usage_daily (event_date, account, tokens_base,"
            " tokens_base_imported) VALUES (%s, %s, %s, 1)"
            " ON DUPLICATE KEY UPDATE"
            " tokens_base = IF(tokens_base_imported = 0, VALUES(tokens_base), tokens_base),"
            " tokens_base_imported = IF(tokens_base_imported = 0, 1, tokens_base_imported)",
            (date, account, tokens),
        )
        return self._cursor.rowcount

    def upsert_global_base(self, date: str, column: str, value: int) -> int:
        """原子补写全局历史基数并置“已导入”标记（对应增量列不受影响）。"""
        if column not in ("tokens_base", "logins_base", "questions_base"):
            raise ValueError(f"非法的全局基数列：{column}")
        self._cursor.execute(
            f"INSERT INTO global_usage_daily (event_date, {column},"
            f" {column}_imported) VALUES (%s, %s, 1)"
            f" ON DUPLICATE KEY UPDATE"
            f" {column} = IF({column}_imported = 0, VALUES({column}), {column}),"
            f" {column}_imported = IF({column}_imported = 0, 1, {column}_imported)",
            (date, value),
        )
        return self._cursor.rowcount

    def account_base_for_update(self, date: str, account: str) -> dict | None:
        """当前读（最新已提交版本）锁定账号基数行，供并发冲突复核。"""
        self._cursor.execute(
            "SELECT tokens_base, tokens_base_imported FROM account_usage_daily"
            " WHERE event_date = %s AND account = %s FOR UPDATE",
            (date, account),
        )
        return self._cursor.fetchone()

    def global_base_for_update(self, date: str) -> dict | None:
        """当前读（最新已提交版本）锁定全局基数行，供并发冲突复核。"""
        self._cursor.execute(
            "SELECT tokens_base, tokens_base_imported, logins_base,"
            " logins_base_imported, questions_base, questions_base_imported"
            " FROM global_usage_daily WHERE event_date = %s FOR UPDATE",
            (date,),
        )
        return self._cursor.fetchone()


def _verify_item(
    conflicts: list[dict],
    items: list[dict],
    *,
    date: str,
    kind: str,
    label: str,
    key: str | None,
    source: int,
    target: int | None,
    target_imported: bool,
) -> None:
    """单项基数核对：已导入→一致/冲突；未导入→将写入（本次补基数）。

    kind 为写入路由标识（account/global/logins/questions），label 为报告
    展示文本。
    """
    item = {
        "date": date,
        "kind": kind,
        "label": label,
        "key": key,
        "source": source,
        "target": target,
        "target_imported": target_imported,
        "diff": (source - target) if target is not None else None,
    }
    if not target_imported:
        item["action"] = ACTION_WRITE
        items.append(item)
        return
    if target == source:
        item["action"] = ACTION_MATCH
        items.append(item)
        return
    item["action"] = ACTION_CONFLICT
    items.append(item)
    conflicts.append(
        {
            "date": date,
            "kind": label,
            "key": key or "",
            "source": source,
            "target": target,
        }
    )


def _recheck_lost_race(
    report: ImportReport,
    items: list[dict],
    item: dict,
    *,
    actual: int | None,
    imported: bool,
) -> None:
    """写入权被并发事务取得（rowcount=0）后的复核。

    实际基数与源值一致 → 本项按命中处理（不重复加账）；不一致 → 本项
    翻转为冲突并登记（apply 将整体回滚本次导入）。已导入的基数在本方案
    中不可改写，因此该复核不会破坏并发事务的结果。
    """
    if not imported or actual == item["source"]:
        item["action"] = ACTION_MATCH
        return
    item["action"] = ACTION_CONFLICT
    report.conflicts.append(
        {
            "date": item["date"],
            "kind": item["label"],
            "key": item["key"] or "",
            "source": item["source"],
            "target": actual,
        }
    )


def _run_reconcile(reader, executor, accounts, usage, report: ImportReport) -> None:
    """对账与写库的单一实现。

    reader：基数查询接口（dry-run 用 _DatabaseReader，apply 用事务游标适配）；
    executor：写库接口（dry-run 传 None，只读；apply 传事务游标适配）。
    """
    existing_usernames = {row["username"] for row in reader.query_all_accounts()}

    # 账号：保留 MySQL 既有账号的密码与资料，只新建缺失的
    # （导入量小，哈希在此计算即可；报告不含任何密码或哈希）
    hashed: dict[str, str] = {}
    for item in accounts:
        if item["username"] in existing_usernames:
            report.accounts_kept.append(item["username"])
            continue
        hashed[item["username"]] = hash_password(item["password"])

    for item in accounts:
        if item["username"] in hashed:
            if executor is not None:
                executor.insert_account(item, hashed[item["username"]])
            report.accounts_created.append(item["username"])

    for date in sorted(usage):
        day = usage[date]
        items: list[dict] = []

        # 账号 token 基数：源中出现的键（含显式 0）逐项核对；源未提供则不核对
        for key in sorted(k for k in day if k not in RESERVED_KEYS):
            row = reader.account_base(date, key)
            target = int(row["tokens_base"]) if row else None
            imported = bool(row["tokens_base_imported"]) if row else False
            _verify_item(
                report.conflicts,
                items,
                date=date,
                kind="account",
                label=f"账号用量 {key}",
                key=key,
                source=day[key],
                target=target,
                target_imported=imported,
            )

        row = reader.global_bases(date)
        bases = (
            {
                "tokens_base": int(row["tokens_base"]),
                "tokens_imported": bool(row["tokens_base_imported"]),
                "logins_base": int(row["logins_base"]),
                "logins_imported": bool(row["logins_base_imported"]),
                "questions_base": int(row["questions_base"]),
                "questions_imported": bool(row["questions_base_imported"]),
            }
            if row
            else {
                "tokens_base": None,
                "tokens_imported": False,
                "logins_base": None,
                "logins_imported": False,
                "questions_base": None,
                "questions_imported": False,
            }
        )

        # 全局 token 基数：显式 __total__ 或（缺失时）按旧逻辑账号合计
        explicit_total = day.get(TOTAL_KEY)
        account_sum = _account_sum(day)
        target_total = explicit_total if explicit_total is not None else account_sum
        _verify_item(
            report.conflicts,
            items,
            date=date,
            kind="global",
            label="全局用量",
            key=None,
            source=target_total,
            target=bases["tokens_base"],
            target_imported=bases["tokens_imported"],
        )
        if explicit_total is not None and explicit_total != account_sum:
            report.global_diffs.append(
                {
                    "date": date,
                    "explicit": explicit_total,
                    "account_sum": account_sum,
                    "diff": explicit_total - account_sum,
                }
            )
        for label, key_name, base_key, imported_key in (
            ("登录", LOGINS_KEY, "logins_base", "logins_imported"),
            ("提问", QUESTIONS_KEY, "questions_base", "questions_imported"),
        ):
            if key_name in day:
                _verify_item(
                    report.conflicts,
                    items,
                    date=date,
                    kind=_GLOBAL_KINDS[key_name],
                    label=label,
                    key=None,
                    source=day[key_name],
                    target=bases[base_key],
                    target_imported=bases[imported_key],
                )
            else:
                items.append(
                    {
                        "date": date,
                        "kind": _GLOBAL_KINDS[key_name],
                        "label": label,
                        "key": None,
                        "source": None,
                        "target": bases[base_key],
                        "target_imported": bases[imported_key],
                        "diff": None,
                        "action": ACTION_ABSENT,
                    }
                )

        if executor is not None:
            for item in items:
                if item["action"] != ACTION_WRITE:
                    continue
                # 原子比较并写入：预检（快照读）判为“将写入”后，写入仍可能
                # 与并发导入竞争——IF 守卫保证已导入行绝不被改写；rowcount=0
                # 表示写入权已被并发事务取得，用 FOR UPDATE 当前读复核实际
                # 基数：相等视为命中，不等记冲突（apply 整体回滚）
                if item["kind"] == "account":
                    rowcount = executor.upsert_account_base(date, item["key"], item["source"])
                    if rowcount == 0:
                        row = executor.account_base_for_update(date, item["key"])
                        _recheck_lost_race(
                            report, items, item,
                            actual=int(row["tokens_base"]) if row else None,
                            imported=bool(row["tokens_base_imported"]) if row else False,
                        )
                elif item["kind"] == "global":
                    rowcount = executor.upsert_global_base(date, "tokens_base", item["source"])
                    if rowcount == 0:
                        row = executor.global_base_for_update(date)
                        _recheck_lost_race(
                            report, items, item,
                            actual=int(row["tokens_base"]) if row else None,
                            imported=bool(row["tokens_base_imported"]) if row else False,
                        )
                elif item["kind"] == "logins":
                    rowcount = executor.upsert_global_base(date, "logins_base", item["source"])
                    if rowcount == 0:
                        row = executor.global_base_for_update(date)
                        _recheck_lost_race(
                            report, items, item,
                            actual=int(row["logins_base"]) if row else None,
                            imported=bool(row["logins_base_imported"]) if row else False,
                        )
                elif item["kind"] == "questions":
                    rowcount = executor.upsert_global_base(date, "questions_base", item["source"])
                    if rowcount == 0:
                        row = executor.global_base_for_update(date)
                        _recheck_lost_race(
                            report, items, item,
                            actual=int(row["questions_base"]) if row else None,
                            imported=bool(row["questions_base_imported"]) if row else False,
                        )

        report.day_details.append({"date": date, "items": items})


def reconcile_readonly(db: Database, source_dir: str | Path) -> ImportReport:
    """dry-run：只读校验与对账，不写任何数据。"""
    accounts, invalid = read_accounts_source(source_dir)
    usage = read_usage_source(source_dir)
    report = ImportReport(dry_run=True, accounts_invalid=invalid)
    _run_reconcile(_DatabaseReader(db), None, accounts, usage, report)
    return report


def apply_import(db: Database, source_dir: str | Path) -> ImportReport:
    """执行导入：单事务提交；历史基数冲突时整体回滚并抛 ImportConflictError。"""
    accounts, invalid = read_accounts_source(source_dir)
    usage = read_usage_source(source_dir)
    report = ImportReport(dry_run=False, accounts_invalid=invalid)
    try:
        with db.transaction() as cursor:
            _run_reconcile(_TxnExecutor(cursor), _TxnExecutor(cursor), accounts, usage, report)
            if not report.ok:
                raise ImportConflictError(
                    f"历史基数冲突（{len(report.conflicts)} 处），本次导入已回滚",
                    report,
                )
    except ImportConflictError:
        raise
    return report
