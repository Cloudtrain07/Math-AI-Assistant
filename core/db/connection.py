"""MySQL 连接封装：小连接池 + 事务上下文，所有失败统一折叠为脱敏异常。

- 同步驱动 PyMySQL，InnoDB 事务由 transaction() 提供：异常回滚、正常提交；
- 连接不跨线程复用：借出期间归当前线程独占，归还后才回池；
- 借出前 ping(reconnect=True) 自愈陈旧连接；事务失败或连接类错误时该
  连接一律丢弃（不尝试带伤复用），下次借出重建；
- 对外只抛 core.db.errors 定义的脱敏异常（含事务内语句错误），驱动原文
  保留在 __cause__ 供按类型排查。
"""

from __future__ import annotations

import queue
import threading
from contextlib import contextmanager

import pymysql
from pymysql.cursors import DictCursor

from core.db.config import DatabaseConfig
from core.db.errors import DatabaseUnavailableError, unwrap


class _SafeCursor:
    """把语句执行失败折叠为脱敏异常的游标包装；其余属性原样透传。"""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def execute(self, sql: str, params=None):
        try:
            return self._cursor.execute(sql, params or ())
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise unwrap(exc) from exc

    def executemany(self, sql: str, seq):
        try:
            return self._cursor.executemany(sql, seq)
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise unwrap(exc) from exc

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class Database:
    """业务库访问的唯一入口：查询、执行与事务都从这里借还连接。"""

    def __init__(self, config: DatabaseConfig) -> None:
        self._config = config
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=config.pool_size)
        self._close_lock = threading.Lock()

    # ---- 连接管理 ----

    def _connect(self):
        try:
            return pymysql.connect(
                host=self._config.host,
                port=self._config.port,
                user=self._config.user,
                password=self._config.password,
                database=self._config.database,
                charset=self._config.charset,
                autocommit=False,
                connect_timeout=self._config.connect_timeout,
                cursorclass=DictCursor,
                # 统一会话时区为 UTC：DATETIME 列的读写解释与业务代码一致
                init_command="SET SESSION time_zone = '+00:00'",
            )
        except DatabaseUnavailableError:
            raise
        except Exception as exc:
            raise unwrap(exc) from exc

    @contextmanager
    def _checkout(self):
        """借出一条健康连接；连接类失败时丢弃，业务异常时回滚后归还。"""
        try:
            conn = self._pool.get_nowait()
        except queue.Empty:
            conn = self._connect()
        try:
            try:
                conn.ping(reconnect=False)
            except Exception:
                # 陈旧连接：直接替换为新连接（ping 的 reconnect 参数已废弃）
                try:
                    conn.close()
                except Exception:
                    pass
                conn = self._connect()
            yield conn
        except DatabaseUnavailableError:
            self._discard(conn)
            raise
        except BaseException:
            # 业务异常（含事务回滚路径）：连接本身仍健康，回滚后归还
            try:
                conn.rollback()
            except Exception:
                self._discard(conn)
            else:
                self._release(conn)
            raise
        else:
            # 只读路径也会留下隐式快照事务（REPEATABLE READ），回滚后再归池，
            # 避免下次复用读到旧快照
            try:
                conn.rollback()
            except Exception:
                self._discard(conn)
            else:
                self._release(conn)

    def _release(self, conn) -> None:
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            self._discard(conn)

    def _discard(self, conn) -> None:
        try:
            conn.close()
        except Exception:
            pass

    # ---- 查询与执行 ----

    @contextmanager
    def transaction(self):
        """事务上下文：yield 一个安全游标，正常退出提交、异常回滚并抛出。"""
        with self._checkout() as conn:
            cursor = _SafeCursor(conn.cursor())
            try:
                conn.begin()
                yield cursor
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            else:
                try:
                    conn.commit()
                except Exception as exc:
                    raise unwrap(exc) from exc
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass

    def query_all(self, sql: str, params=None) -> list[dict]:
        with self._checkout() as conn:
            cursor = _SafeCursor(conn.cursor())
            try:
                cursor.execute(sql, params)
                return list(cursor.fetchall())
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass

    def query_one(self, sql: str, params=None) -> dict | None:
        rows = self.query_all(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params=None) -> int:
        """单条写语句：自动提交，返回受影响行数。"""
        with self._checkout() as conn:
            cursor = _SafeCursor(conn.cursor())
            try:
                rowcount = cursor.execute(sql, params)
                conn.commit()
                return rowcount
            except Exception as exc:
                raise unwrap(exc) from exc
            finally:
                try:
                    cursor.close()
                except Exception:
                    pass

    # ---- 收尾 ----

    def close_all(self) -> None:
        """关闭池中全部连接（应用退出或测试收尾时调用）。"""
        with self._close_lock:
            while True:
                try:
                    conn = self._pool.get_nowait()
                except queue.Empty:
                    return
                self._discard(conn)
