"""管理端登录会话与登录限流。

管理页面把令牌换成短期会话 Cookie，之后的每个请求只带 Cookie，不再重复传令牌，
这样「下载完整源文件」可以直接用浏览器地址栏或 ``<a download>`` 触发。会话只存在
进程内存里：进程重启后自动失效，管理员重新登录即可；不落库，也不写日志。

令牌比较一律走 :func:`hmac.compare_digest`，避免按字节比较泄露前缀信息。登录失败
按客户端地址计数，超过阈值后短暂拒绝，减缓在线爆破。
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass

MAX_FAILURE_KEYS = 1024


def constant_time_equals(provided: str, expected: str) -> bool:
    """等时比较两段文本，任一侧为空都返回 ``False``。

    :param provided: 调用方提交的值，可能为空或含非 ASCII 字符。
    :param expected: 服务端配置的值。
    :return: 完全相同时为 ``True``。
    """
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


@dataclass(frozen=True)
class SessionInfo:
    """一条有效会话的只读信息。"""

    token: str
    created_at: float
    expires_at: float

    def remaining_seconds(self, now: float) -> int:
        """返回剩余有效秒数。

        :param now: 当前时间戳。
        :return: 不小于 0 的整数秒。
        """
        return max(0, int(self.expires_at - now))


class AdminSessionStore:
    """内存会话表，按 TTL 过期，按数量上限淘汰最早的会话。"""

    def __init__(
        self,
        *,
        ttl_seconds: int = 8 * 60 * 60,
        max_sessions: int = 200,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """创建会话表。

        :param ttl_seconds: 单条会话的有效期。
        :param max_sessions: 同时保留的会话上限，超出时淘汰最早签发的一条。
        :param clock: 取当前时间的函数，测试时可注入。
        """
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_sessions <= 0:
            raise ValueError("max_sessions must be positive")
        self._ttl = ttl_seconds
        self._max = max_sessions
        self._clock = clock
        self._sessions: OrderedDict[str, SessionInfo] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self) -> SessionInfo:
        """签发一条新会话。

        :return: 会话信息，``token`` 为 URL 安全的随机串。
        """
        now = self._clock()
        info = SessionInfo(
            token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + self._ttl,
        )
        with self._lock:
            self._purge(now)
            self._sessions[info.token] = info
            while len(self._sessions) > self._max:
                self._sessions.popitem(last=False)
        return info

    def get(self, token: str | None) -> SessionInfo | None:
        """按令牌取会话。

        :param token: Cookie 中的会话令牌。
        :return: 仍有效的会话；无效或过期时为 ``None``。
        """
        if not token:
            return None
        now = self._clock()
        with self._lock:
            info = self._sessions.get(token)
            if info is None:
                return None
            if info.expires_at <= now:
                self._sessions.pop(token, None)
                return None
            return info

    def revoke(self, token: str | None) -> bool:
        """注销一条会话。

        :param token: 会话令牌。
        :return: 确实删除了会话时为 ``True``。
        """
        if not token:
            return False
        with self._lock:
            return self._sessions.pop(token, None) is not None

    def clear(self) -> None:
        """清空全部会话，测试与排障使用。"""
        with self._lock:
            self._sessions.clear()

    def __len__(self) -> int:
        """返回当前保留的会话数（含已过期但尚未清理的）。"""
        with self._lock:
            return len(self._sessions)

    def _purge(self, now: float) -> None:
        """删除已过期会话，调用方需持锁。"""
        expired = [
            token
            for token, info in self._sessions.items()
            if info.expires_at <= now
        ]
        for token in expired:
            self._sessions.pop(token, None)


class LoginLimiter:
    """按客户端地址统计登录失败次数，超过阈值后在窗口内拒绝。"""

    def __init__(
        self,
        *,
        max_failures: int = 8,
        window_seconds: int = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """创建限流器。

        :param max_failures: 窗口内允许的失败次数。
        :param window_seconds: 统计窗口长度。
        :param clock: 取当前时间的函数。
        """
        if max_failures <= 0 or window_seconds <= 0:
            raise ValueError("max_failures and window_seconds must be positive")
        self._max = max_failures
        self._window = window_seconds
        self._clock = clock
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """判断该地址当前是否还能尝试登录。

        :param key: 客户端标识，通常是 IP。
        :return: 未被限流时为 ``True``。
        """
        now = self._clock()
        with self._lock:
            window = self._recent(key, now)
            return len(window) < self._max

    def record_failure(self, key: str) -> None:
        """记录一次失败尝试。

        :param key: 客户端标识。
        """
        now = self._clock()
        with self._lock:
            window = self._recent(key, now)
            window.append(now)
            self._failures[key] = window
            self._failures.move_to_end(key)
            while len(self._failures) > MAX_FAILURE_KEYS:
                self._failures.popitem(last=False)

    def reset(self, key: str) -> None:
        """登录成功后清除该地址的失败记录。

        :param key: 客户端标识。
        """
        with self._lock:
            self._failures.pop(key, None)

    def _recent(self, key: str, now: float) -> deque[float]:
        """取出窗口内的失败时间，调用方需持锁。"""
        window = self._failures.get(key)
        if window is None:
            return deque()
        while window and window[0] <= now - self._window:
            window.popleft()
        if not window:
            self._failures.pop(key, None)
            return deque()
        return window
