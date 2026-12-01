"""管理端会话与登录限流的单元测试（不连数据库、不启动服务）。"""

from __future__ import annotations

import unittest

from backend.admin_sessions import (
    AdminSessionStore,
    LoginLimiter,
    constant_time_equals,
)


class ConstantTimeCompareTest(unittest.TestCase):
    def test_equal_and_empty_values(self) -> None:
        """相同令牌为真，任一侧为空为假，token 类型不做隐式转换。"""
        self.assertTrue(constant_time_equals("token-123", "token-123"))
        self.assertFalse(constant_time_equals("token-124", "token-123"))
        self.assertFalse(constant_time_equals("", ""))
        self.assertFalse(constant_time_equals("token-123", ""))
        self.assertFalse(constant_time_equals("", "token-123"))

    def test_multibyte_tokens_compare_as_utf8(self) -> None:
        """中文令牌按 UTF-8 比较，不会因编码不同误判。"""
        self.assertTrue(constant_time_equals("管理令牌", "管理令牌"))
        self.assertFalse(constant_time_equals("管理令牌", "管理合牌"))


class SessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_000.0
        self.store = AdminSessionStore(
            ttl_seconds=100, max_sessions=2, clock=lambda: self.now
        )

    def test_issue_and_get(self) -> None:
        """签发的会话可读回，令牌足够长且互不相同。"""
        first = self.store.issue()
        second = self.store.issue()
        self.assertNotEqual(first.token, second.token)
        self.assertGreaterEqual(len(first.token), 32)
        self.assertEqual(self.store.get(first.token).token, first.token)
        self.assertIsNone(self.store.get("not-a-token"))
        self.assertIsNone(self.store.get(None))

    def test_expiry_is_checked_on_read(self) -> None:
        """超过 TTL 的会话立刻失效，并返回剩余秒数。"""
        info = self.store.issue()
        self.assertEqual(info.remaining_seconds(self.now), 100)
        self.now += 99
        self.assertEqual(self.store.get(info.token).remaining_seconds(self.now), 1)
        self.now += 2
        self.assertIsNone(self.store.get(info.token))

    def test_revoke_and_capacity(self) -> None:
        """注销后不可再用；超过上限时淘汰最早签发的会话。"""
        first = self.store.issue()
        self.assertTrue(self.store.revoke(first.token))
        self.assertFalse(self.store.revoke(first.token))
        self.assertIsNone(self.store.get(first.token))

        second = self.store.issue()
        third = self.store.issue()
        self.assertEqual(len(self.store), 2)
        fourth = self.store.issue()
        self.assertIsNone(self.store.get(second.token))
        self.assertIsNotNone(self.store.get(third.token))
        self.assertIsNotNone(self.store.get(fourth.token))

    def test_clear(self) -> None:
        """清空后全部会话失效。"""
        info = self.store.issue()
        self.store.clear()
        self.assertIsNone(self.store.get(info.token))


class LoginLimiterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 500.0
        self.limiter = LoginLimiter(max_failures=2, window_seconds=10, clock=lambda: self.now)

    def test_blocks_after_configured_failures(self) -> None:
        """达到失败上限后拒绝，换一个地址不受影响。"""
        self.assertTrue(self.limiter.allow("1.1.1.1"))
        self.limiter.record_failure("1.1.1.1")
        self.assertTrue(self.limiter.allow("1.1.1.1"))
        self.limiter.record_failure("1.1.1.1")
        self.assertFalse(self.limiter.allow("1.1.1.1"))
        self.assertTrue(self.limiter.allow("2.2.2.2"))

    def test_window_slides_and_success_resets(self) -> None:
        """窗口过期后自动放行；登录成功清除失败记录。"""
        self.limiter.record_failure("1.1.1.1")
        self.limiter.record_failure("1.1.1.1")
        self.assertFalse(self.limiter.allow("1.1.1.1"))
        self.now += 11
        self.assertTrue(self.limiter.allow("1.1.1.1"))

        self.limiter.record_failure("1.1.1.1")
        self.limiter.reset("1.1.1.1")
        self.assertTrue(self.limiter.allow("1.1.1.1"))
        self.assertEqual(len(self.limiter._failures), 0)  # noqa: SLF001 - 断言内部清理


if __name__ == "__main__":
    unittest.main()
