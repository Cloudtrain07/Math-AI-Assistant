"""每日用量与调用明细的数据库存储：明细与账号、全局日账同一事务提交。

口径（与旧 JSON 语义对齐并细化）：
- 历史基数（tokens_base/logins_base/questions_base，来自旧 JSON 导入）与
  新业务增量（*_inc）分列保存，读取时合并——额度检查与统计语义不变；
- settle_turn 是唯一的结算入口：正常完成、中止/取消与结算重试都走它——
  一个事务内写入本轮全部调用明细（model_calls，call_id 唯一，重复提交只
  记一笔），并把"实际新插入行"的可计入 token（接口报告总量；缺失时按已
  知输入+输出推导）计入账号与全局日账；取消轮次中已报告的摘要照常入账，
  未知用量保留 NULL；
- 提问事件在业务受理点单独落一行（question_events），提问数=基数+行数；
  登录数=基数+增量（登录事务内按本地日期累加）；
- 严格提问记账：strict_question_accounting 为真时，受理点写提问事件失败
  必须让本轮失败，禁止在计数缺失的情况下继续调用模型。
"""

from __future__ import annotations

import datetime

from core.call_accounting import CallRecord, countable_tokens
from core.db.connection import Database

_CALL_TYPES = ("answer", "summary", "retry")
_USAGE_SOURCES = ("api_reported", "estimated", "unknown")
_STATUSES = ("completed", "failed", "cancelled", "in_flight", "interrupted")


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _int_or_none(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class DbUsageStore:
    """MySQL 版每日用量存储：实现 legacy 读写接口并新增明细结算。"""

    # 数据库模式的严格口径：提问事件写失败时受理点应拒绝本轮（JSON 模式
    # 的文件实现沿用旧的"记日志后继续"行为）
    strict_question_accounting = True

    def __init__(self, db: Database) -> None:
        self._db = db

    # ---- 读取（历史基数 + 增量合并） ----

    def get_used(self, date: str, account: str) -> int:
        row = self._db.query_one(
            "SELECT tokens_base + tokens_inc AS used FROM account_usage_daily"
            " WHERE event_date = %s AND account = %s",
            (date, account),
        )
        return int(row["used"]) if row else 0

    def get_total(self, date: str) -> int:
        row = self._db.query_one(
            "SELECT tokens_base + tokens_inc AS total FROM global_usage_daily"
            " WHERE event_date = %s",
            (date,),
        )
        return int(row["total"]) if row else 0

    def get_account_usage(self, date: str) -> dict[str, int]:
        rows = self._db.query_all(
            "SELECT account, tokens_base + tokens_inc AS used FROM account_usage_daily"
            " WHERE event_date = %s",
            (date,),
        )
        return {row["account"]: int(row["used"]) for row in rows}

    def get_logins(self, date: str) -> int:
        row = self._db.query_one(
            "SELECT logins_base + logins_inc AS n FROM global_usage_daily"
            " WHERE event_date = %s",
            (date,),
        )
        return int(row["n"]) if row else 0

    def get_questions(self, date: str) -> int:
        base = self._db.query_one(
            "SELECT questions_base FROM global_usage_daily WHERE event_date = %s",
            (date,),
        )
        counted = self._db.query_one(
            "SELECT COUNT(*) AS n FROM question_events WHERE event_date = %s",
            (date,),
        )
        return int((base or {}).get("questions_base") or 0) + int(
            (counted or {}).get("n") or 0
        )

    def count_calls(self, date: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM model_calls WHERE event_date = %s",
            (date,),
        )
        return int((row or {}).get("n") or 0)

    # ---- 写入 ----

    def add_question(self, date: str, account: str) -> None:
        """业务受理点记一次提问（独立事件行；失败由调用方降级处理）。"""
        self._db.execute(
            "INSERT INTO question_events (account, event_date, created_at)"
            " VALUES (%s, %s, %s)",
            (account, date, _utcnow()),
        )

    def add_usage(self, date: str, account: str, tokens: int) -> int:
        """累加指定日期、账号的 token（无明细场景：假客户端/历史兜底路径）。

        与 JSON 版语义一致：账号与全局总量同步累加，返回该账号当日累计。
        """
        tokens = int(tokens)
        with self._db.transaction() as cursor:
            self._upsert_daily(cursor, date, account, tokens)
            cursor.execute(
                "SELECT tokens_base + tokens_inc AS used FROM account_usage_daily"
                " WHERE event_date = %s AND account = %s",
                (date, account),
            )
            row = cursor.fetchone()
        return int(row["used"]) if row else 0

    def add_login(self, date: str) -> int:
        """记录一次成功登录（登录事务之外的独立入口，测试/兼容用）。"""
        self._db.execute(
            "INSERT INTO global_usage_daily (event_date, logins_inc) VALUES (%s, 1)"
            " ON DUPLICATE KEY UPDATE logins_inc = logins_inc + 1",
            (date,),
        )
        return self.get_logins(date)

    def start_call(self, record) -> None:
        """Persist a prepared call before the SDK can dispatch; this is not a confirmed call."""
        self._db.execute(
            "INSERT INTO model_call_journal (call_id,turn_id,account,event_date,call_type,"
            "provider,model,usage_source,status,state,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'unknown','in_flight','prepared',%s)",
            (record.call_id, record.turn_id, record.account, record.event_date,
             record.call_type, record.provider, record.model, _utcnow()),
        )

    def observe_call(self, record) -> None:
        """Persist each observed usage snapshot before returning it to the consumer."""
        state = ('pending' if record.usage_source != 'unknown' else
                 'observed' if record.confirmed else 'prepared')
        self._db.execute(
            "UPDATE model_call_journal SET prompt_tokens=%s,completion_tokens=%s,"
            "total_tokens=%s,usage_source=%s,status=%s,state=%s "
            "WHERE call_id=%s AND state <> 'settled'",
            (record.prompt_tokens, record.completion_tokens, record.total_tokens,
             record.usage_source, record.status, state, record.call_id),
        )

    def recover_pending(self) -> int:
        """Settle durable observations without issuing any upstream model requests."""
        rows = self._db.query_all(
            "SELECT * FROM model_call_journal WHERE state IN ('pending','observed') ORDER BY created_at,call_id"
        )
        for row in rows:
            record = CallRecord(
                call_id=row['call_id'], turn_id=row['turn_id'], account=row['account'],
                event_date=str(row['event_date']), call_type=row['call_type'],
                provider=row['provider'], model=row['model'],
                prompt_tokens=row['prompt_tokens'], completion_tokens=row['completion_tokens'],
                total_tokens=row['total_tokens'], usage_source=row['usage_source'],
                status='interrupted' if row['status'] == 'in_flight' else row['status'], confirmed=True,
            )
            self.settle_turn(record.event_date, record.account, [record])
        return len(rows)

    def settle_turn(
        self, date: str, username: str, records: list, *, _fail_after_calls: bool = False
    ) -> dict:
        """结算一轮（唯一结算入口）：调用明细 + 账号/全局日账同一事务提交。

        - call_id 唯一键：同一 call_id 重复提交（结算重试）只记一笔，
          日账只按"实际新插入行"的可计入 token 加账，天然幂等；
        - 可计入口径见 core.call_accounting.countable_tokens：接口报告总量
          优先，缺失时按已知输入+输出推导；完全未知保留 NULL、不计入；
        - 取消/失败轮次同样经此入口：已报告的部分（如摘要）入账，未知部分
          保留 NULL；
        - 返回 {"daily_used", "global_used", "added_tokens",
          "status": "recorded"}。
        """
        if not records:
            return {
                "daily_used": None,
                "global_used": None,
                "added_tokens": 0,
                "status": "recorded",
            }
        now = _utcnow()
        with self._db.transaction() as cursor:
            added_tokens = 0
            for record in records:
                cursor.execute("SELECT state FROM model_call_journal WHERE call_id=%s FOR UPDATE", (record.call_id,))
                journal = cursor.fetchone()
                if journal and journal['state'] == 'settled':
                    continue
                # A prepared request may never have reached the network. Preserve it
                # as unknown instead of claiming it is a confirmed model call.
                if journal and journal['state'] == 'prepared' and not record.confirmed:
                    continue
                call_type = record.call_type
                if call_type not in _CALL_TYPES:
                    raise ValueError(f"未知的调用类型：{call_type}")
                if record.usage_source not in _USAGE_SOURCES:
                    raise ValueError(f"未知的用量来源：{record.usage_source}")
                cursor.execute(
                    "INSERT INTO model_calls (call_id, account, call_type, provider,"
                    " model, prompt_tokens, completion_tokens, total_tokens,"
                    " usage_source, status, event_date, created_at, turn_id)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " ON DUPLICATE KEY UPDATE call_id = call_id",
                    (
                        record.call_id,
                        username,
                        call_type,
                        record.provider,
                        record.model,
                        _int_or_none(record.prompt_tokens),
                        _int_or_none(record.completion_tokens),
                        _int_or_none(record.total_tokens),
                        record.usage_source,
                        record.status,
                        date,
                        now,
                        getattr(record, "turn_id", None),
                    ),
                )
                if cursor.rowcount == 1:
                    counted = countable_tokens(record)
                    if counted is not None:
                        added_tokens += int(counted)
                if journal:
                    cursor.execute("UPDATE model_call_journal SET state='settled' WHERE call_id=%s", (record.call_id,))
            if _fail_after_calls:
                # 测试注入点：明细已写入、汇总未完成时失败，验证整笔回滚
                raise RuntimeError("模拟明细写入后、汇总完成前失败")
            if added_tokens:
                self._upsert_daily(cursor, date, username, added_tokens)
            daily_used = self._merged_account_used(cursor, date, username)
            global_used = self._merged_global_used(cursor, date)
        return {
            "daily_used": daily_used,
            "global_used": global_used,
            "added_tokens": added_tokens,
            "status": "recorded",
        }

    # ---- 事务内原语（测试注入 _fail_after_calls 用到的方法边界保持稳定） ----

    @staticmethod
    def _upsert_daily(cursor, date: str, account: str, tokens: int) -> None:
        cursor.execute(
            "INSERT INTO account_usage_daily (event_date, account, tokens_inc)"
            " VALUES (%s, %s, %s)"
            " ON DUPLICATE KEY UPDATE tokens_inc = tokens_inc + VALUES(tokens_inc)",
            (date, account, int(tokens)),
        )
        cursor.execute(
            "INSERT INTO global_usage_daily (event_date, tokens_inc) VALUES (%s, %s)"
            " ON DUPLICATE KEY UPDATE tokens_inc = tokens_inc + VALUES(tokens_inc)",
            (date, int(tokens)),
        )

    @staticmethod
    def _merged_account_used(cursor, date: str, account: str) -> int:
        cursor.execute(
            "SELECT tokens_base + tokens_inc AS used FROM account_usage_daily"
            " WHERE event_date = %s AND account = %s",
            (date, account),
        )
        row = cursor.fetchone()
        return int(row["used"]) if row else 0

    @staticmethod
    def _merged_global_used(cursor, date: str) -> int:
        cursor.execute(
            "SELECT tokens_base + tokens_inc AS total FROM global_usage_daily"
            " WHERE event_date = %s",
            (date,),
        )
        row = cursor.fetchone()
        return int(row["total"]) if row else 0
