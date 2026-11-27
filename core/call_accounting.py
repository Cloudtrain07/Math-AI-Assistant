"""模型调用明细记账：每轮一个收集器，结算事务统一写库。

口径：
- 在实际发起上游请求的边界分配独立 call_id：回答、摘要与 SDK 真正发送的
  重试请求各一条明细（重试由 LLMClient 的 httpx 请求钩子在发出时刻登记）；
- 记录账号、调用类型、实际服务商、实际模型及可取得的 token：接口明确报 0
  才按接口报告的 0 保存，缺失字段保留 NULL（来源 unknown）；中断回答沿用
  既有估算口径并标记来源 estimated；
- 摘要缓存与本地摘要回退不产生上游调用，因此也没有明细；
- 已发出但失败或取消的请求保留明细（status=failed/cancelled，token 缺失）；
- 明细由结算事务与账号、全局日账一起提交；中止路径由 API 层补记明细。
线程安全：SDK 读循环在工作线程执行，钩子登记跨线程。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field

# 调用类型 / 用量来源 / 明细状态的取值（与 core.db.usage_store 的校验一致）
CALL_TYPE_ANSWER = "answer"
CALL_TYPE_SUMMARY = "summary"
CALL_TYPE_RETRY = "retry"

USAGE_SOURCE_API = "api_reported"
USAGE_SOURCE_ESTIMATED = "estimated"
USAGE_SOURCE_UNKNOWN = "unknown"

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


def _int_or_none(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class CallRecord:
    """一次上游请求的明细行；token 字段缺失时保持 None。"""

    call_id: str
    call_type: str
    account: str
    event_date: str
    provider: str | None = None
    model: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    usage_source: str = USAGE_SOURCE_UNKNOWN
    status: str = "in_flight"
    turn_id: str | None = None
    confirmed: bool = False
    _store: object = field(default=None, repr=False, compare=False)

    def set_usage(self, usage) -> None:
        """登记接口报告的用量：字段缺失保留 NULL；明确报 0 按报告的 0 保存。

        只要任一字段来自接口报告，来源即标记 api_reported——总量缺失但
        输入/输出已知时，明细保留 NULL 总量，日账按已知部分推导计入。
        """
        if usage is None:
            return
        total = _int_or_none(getattr(usage, "total_tokens", None))
        prompt = _int_or_none(getattr(usage, "prompt_tokens", None))
        completion = _int_or_none(getattr(usage, "completion_tokens", None))
        if prompt is not None:
            self.prompt_tokens = prompt
        if completion is not None:
            self.completion_tokens = completion
        if total is not None:
            self.total_tokens = total
        if total is not None or prompt is not None or completion is not None:
            self.usage_source = USAGE_SOURCE_API
            self.confirmed = True
            self.persist()

    def set_estimated_total(self, total: int) -> None:
        """中断回答的程序估算：只在尚无接口用量时标记来源 estimated。"""
        if self.total_tokens is None:
            self.total_tokens = int(total)
            self.usage_source = USAGE_SOURCE_ESTIMATED
            self.persist()

    def persist(self) -> None:
        if self._store is not None:
            self._store.observe_call(self)

    def mark_confirmed(self) -> None:
        self.confirmed = True
        self.persist()


def countable_tokens(record: CallRecord) -> int | None:
    """日账可计入的 token 数：接口报告的总量优先；总量缺失而输入与输出
    均已知时按两者之和推导；完全未知返回 None（不计入日账）。

    明细行的 total_tokens 始终按接口原样保存（缺失为 NULL），本函数只用于
    日账累加口径。
    """
    if record.total_tokens is not None:
        return record.total_tokens
    if record.prompt_tokens is not None and record.completion_tokens is not None:
        return record.prompt_tokens + record.completion_tokens
    return None


@dataclass
class TurnCallRecorder:
    """单轮全部上游调用的收集器；结算事务读取 records 写库。"""

    username: str
    event_date: str
    records: list[CallRecord] = field(default_factory=list)
    turn_id: str | None = None
    durable_store: object = None
    settled: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def note_request(
        self, call_type: str, provider: str | None, model: str | None
    ) -> CallRecord:
        """在请求发起边界登记一条明细并返回（回答/摘要/重试各一条）。"""
        record = CallRecord(
            call_id=str(uuid.uuid4()),
            call_type=call_type,
            account=self.username,
            event_date=self.event_date,
            provider=provider,
            model=model,
            turn_id=self.turn_id,
            _store=self.durable_store,
        )
        if self.durable_store is not None:
            self.durable_store.start_call(record)
        with self._lock:
            self.records.append(record)
        return record

    def mark_settled(self) -> None:
        """结算事务已提交（或明确决定不写库）：中止补记不再重复处理。"""
        with self._lock:
            self.settled = True
