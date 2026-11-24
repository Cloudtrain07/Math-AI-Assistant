"""数据库异常的脱敏定义：消息只含操作语义，不含密码、DSN 或驱动原文。

驱动异常原文可能携带连接串、SQL 片段或服务器路径，任何一层都不把它
拼接进对外消息；需要诊断时查应用日志（日志同样只记异常类型名）。
"""

from __future__ import annotations


class DatabaseError(Exception):
    """数据库访问失败的脱敏基类（连接、语句执行、配置缺失等）。"""


class DatabaseUnavailableError(DatabaseError):
    """数据库当前不可用（连不上、连接中断、服务停止）。"""


class SchemaVersionError(DatabaseError):
    """数据库结构版本与代码不匹配（未初始化或迁移落后/超前）。"""


def unwrap(exc: Exception) -> DatabaseError:
    """把任意驱动异常折叠为脱敏的 DatabaseUnavailableError。

    原始异常保留在 __cause__ 供日志按类型名排查；对外消息固定中文，
    不携带驱动原文（原文可能含主机、账号或 SQL 细节）。
    """
    raise DatabaseUnavailableError("数据库暂时不可用，请稍后重试") from exc
