"""
Tests for the Redis backend.
"""

import unittest
from unittest.mock import Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings

from django_smart_ratelimit.exceptions import BackendError

# Check if redis module is available for testing
try:
    import redis as redis_module  # noqa: F401

    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False


@unittest.skipUnless(REDIS_AVAILABLE, "redis package not installed")
class RedisBackendTests(TestCase):
    """Tests for the Redis backend implementation."""

    def setUp(self):
        """Set up test environment."""
        from django_smart_ratelimit import RedisBackend

        self.RedisBackend = RedisBackend

        self.redis_patcher = patch(
            "django_smart_ratelimit.backends.redis_backend.redis"
        )
        self.mock_redis_module = self.redis_patcher.start()

        # Create mock Redis client
        self.mock_redis_client = Mock()
        self.mock_redis_module.Redis.return_value = self.mock_redis_client
        self.mock_redis_module.RedisError = (
            Exception  # Needs to be a valid exception class
        )
        self.mock_redis_client.ping.return_value = True
        self.mock_redis_client.script_load.return_value = "script_sha"

        self.addCleanup(self.redis_patcher.stop)

    def test_url_in_redis_config_does_not_collide(self):
        """A ``url`` key in RATELIMIT_REDIS must not crash init (PR #97 regression).

        Previously ``_get_or_create_pool(url, **self.config)`` passed ``url`` both
        positionally and (via the config dict) as a keyword, raising
        "got multiple values for argument 'url'".
        """
        from django.test import override_settings

        from django_smart_ratelimit.config import reset_settings

        with override_settings(RATELIMIT_REDIS={"url": "redis://localhost:6379/0"}):
            reset_settings()
            try:
                backend = self.RedisBackend()
                self.assertIsNotNone(backend.redis)
            finally:
                reset_settings()

    @override_settings(RATELIMIT_REDIS={"host": "10.0.0.1", "port": 6379, "db": 0})
    def test_ignored_connection_options_are_warned_about_once(self):
        """host/port/db/password passed to the backend are unused: say so, once.

        A multi backend child's ``options`` (the docs' example) and
        RATELIMIT_BACKEND_CONFIG pass them; the backend connects to
        RATELIMIT_REDIS without a word. The connection stays as it is in 4.x.
        """
        from django_smart_ratelimit.backends import redis_backend

        with patch.object(redis_backend, "_warned_connection_options", set()):
            with patch.object(redis_backend, "logger") as logger:
                backend = self.RedisBackend(
                    host="10.0.0.9", port=6400, db=3, password="s3cret"
                )
                # Built again (another multi backend, a cleared cache): no repeat.
                self.RedisBackend(host="10.0.0.9", port=6400, db=3, password="s3cret")
                self.RedisBackend(host="10.0.0.8")
                self.RedisBackend(url="redis://10.0.0.7:6379/0", host="10.0.0.7")
                self.RedisBackend()

        kwargs = backend._pool.connection_kwargs
        self.assertEqual(
            (kwargs["host"], kwargs["port"], kwargs["db"]), ("10.0.0.1", 6379, 0)
        )
        self.assertEqual(logger.warning.call_count, 2)
        first = logger.warning.call_args_list[0]
        message = first.args[0] % first.args[1:]
        for part in (
            "host='10.0.0.9', port=6400, db=3, password=...",
            "RATELIMIT_REDIS: 10.0.0.1:6379/0",
            "{'url': 'redis://:<password>@10.0.0.9:6400/3'}",
            "5.0",
        ):
            self.assertIn(part, message)
        self.assertNotIn("s3cret", message)
        second = logger.warning.call_args_list[1]
        self.assertIn("host='10.0.0.8'", second.args[0] % second.args[1:])

    @override_settings(RATELIMIT_REDIS={"host": "10.0.0.1", "port": 6379, "db": 0})
    def test_options_equal_to_the_ones_in_use_are_not_warned_about(self):
        """Passing the server RATELIMIT_REDIS already names changes nothing."""
        from django_smart_ratelimit.backends import redis_backend

        with patch.object(redis_backend, "_warned_connection_options", set()):
            with patch.object(redis_backend, "logger") as logger:
                self.RedisBackend(host="10.0.0.1", port="6379", db=0)
                self.assertEqual(logger.warning.call_count, 0)
                self.RedisBackend(host="10.0.0.1", port=6380)
        message = logger.warning.call_args.args[0] % logger.warning.call_args.args[1:]
        self.assertIn("(port=6380)", message)
        self.assertNotIn("host=", message)

    @override_settings(RATELIMIT_REDIS={"url": "redis://10.9.9.9:6379/0"})
    def test_options_equal_to_the_url_in_use_are_not_warned_about(self):
        from django_smart_ratelimit.backends import redis_backend

        with patch.object(redis_backend, "_warned_connection_options", set()):
            with patch.object(redis_backend, "logger") as logger:
                self.RedisBackend(host="10.9.9.9", port=6379, db=0)
                self.assertEqual(logger.warning.call_count, 0)
                self.RedisBackend(host="10.9.9.9", db=4)
        message = logger.warning.call_args.args[0] % logger.warning.call_args.args[1:]
        self.assertIn("(db=4)", message)

    @override_settings(RATELIMIT_REDIS={"url": "redis://user:pw@redis.internal:6380/2"})
    def test_ignored_options_warning_names_the_url_without_credentials(self):
        from django_smart_ratelimit.backends import redis_backend

        with patch.object(redis_backend, "_warned_connection_options", set()):
            with patch.object(redis_backend, "logger") as logger:
                self.RedisBackend(port=6400)
        call = logger.warning.call_args
        message = call.args[0] % call.args[1:]
        self.assertIn("RATELIMIT_REDIS: redis://redis.internal:6380/2.", message)
        self.assertNotIn("user:pw", message)

    def test_redis_backend_initialization_no_redis_module(self):
        """Test Redis backend initialization when redis module is not available."""
        with patch("django_smart_ratelimit.backends.redis_backend.redis", None):
            with self.assertRaises(ImproperlyConfigured):
                self.RedisBackend()

    def test_redis_backend_reset(self):
        """Test Redis backend reset method."""
        backend = self.RedisBackend()
        backend.reset("test_key")

        self.mock_redis_client.delete.assert_called_once_with("test:ratelimit:test_key")

    @override_settings(RATELIMIT_KEY_PREFIX="custom:")
    def test_redis_backend_custom_key_prefix(self):
        """Test Redis backend with custom key prefix."""
        backend = self.RedisBackend()
        key = backend._make_key("test_key")

        self.assertEqual(key, "custom:test_key")

    @override_settings(RATELIMIT_FAIL_OPEN=False)
    def test_token_bucket_check_error_raises_backenderror(self):
        """Redis token_bucket_check should raise BackendError on script failure."""
        self.mock_redis_client.evalsha.side_effect = Exception("Boom")

        backend = self.RedisBackend()
        with self.assertRaises(BackendError):
            backend.token_bucket_check("tb_key", 10, 1.0, 10, 2)

    def test_token_bucket_info_error_returns_fallback(self):
        """On script error, token_bucket_info should return fallback state."""
        self.mock_redis_client.evalsha.side_effect = Exception("Script error")

        backend = self.RedisBackend()
        info = backend.token_bucket_info("tb_key", 10, 1.0)

        self.assertEqual(info.get("tokens_remaining"), 10)
        self.assertEqual(info.get("bucket_size"), 10)
        self.assertEqual(info.get("refill_rate"), 1.0)
        self.assertEqual(info.get("time_to_refill"), 0.0)
        self.assertIn("last_refill", info)


@unittest.skipUnless(REDIS_AVAILABLE, "redis package not installed")
class AsyncRedisBackendSettingsTests(TestCase):
    """Settings the async Redis backend reads at construction."""

    def test_fail_open_follows_the_global_setting(self):
        """RATELIMIT_FAIL_OPEN reaches the async backend (it always failed closed)."""
        from django_smart_ratelimit.backends.redis_backend import AsyncRedisBackend

        with override_settings(RATELIMIT_FAIL_OPEN=True):
            self.assertTrue(AsyncRedisBackend().fail_open)
            self.assertFalse(AsyncRedisBackend(fail_open=False).fail_open)
        self.assertFalse(AsyncRedisBackend().fail_open)


class RedisBackendScriptTests(TestCase):
    """Tests for Redis Lua scripts."""

    @classmethod
    def setUpClass(cls):
        """Skip if redis not installed."""
        super().setUpClass()
        try:
            import redis  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("redis package not installed")

    def setUp(self):
        """Set up test environment."""
        from django_smart_ratelimit import RedisBackend

        self.RedisBackend = RedisBackend

        self.redis_patcher = patch(
            "django_smart_ratelimit.backends.redis_backend.redis"
        )
        self.mock_redis_module = self.redis_patcher.start()

        # Create mock Redis client
        self.mock_redis_client = Mock()
        self.mock_redis_module.Redis.return_value = self.mock_redis_client
        self.mock_redis_module.RedisError = Exception
        self.mock_redis_module.ConnectionError = Exception
        self.mock_redis_client.ping.return_value = True
        self.mock_redis_client.script_load.return_value = "script_sha"

        self.addCleanup(self.redis_patcher.stop)

    def test_redis_backend_bytes_str_normalization(self):
        """Test Redis backend normalizes between bytes and str consistently."""
        with patch("django_smart_ratelimit.backends.redis_backend.redis") as mock_redis:
            mock_redis_client = Mock()
            mock_redis_client.ping.return_value = True
            mock_redis_client.script_load.return_value = "script_sha"
            mock_redis_client.get.return_value = b"42"  # Redis returns bytes
            mock_redis_client.setex.return_value = True
            mock_redis.Redis.return_value = mock_redis_client

            backend = self.RedisBackend()

            # Test get returns consistent type regardless of Redis bytes
            value = backend.get("test:key")

            # Should be normalized to expected type (likely string for counts)
            if value is not None:
                self.assertIsInstance(value, (str, int))

            # Test set handles both str and bytes input
            backend.set("test:str_key", "string_value", 60)
            backend.set("test:bytes_key", b"bytes_value", 60)

            # Both should succeed without type errors
            self.assertEqual(mock_redis_client.setex.call_count, 2)
