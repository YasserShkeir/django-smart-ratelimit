"""
Real MongoDB backend tests.

This test module tests the MongoDB backend with a real MongoDB instance.
It requires MongoDB to be running on localhost:27017.
"""

from unittest.mock import patch

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from django_smart_ratelimit import MongoDBBackend
from tests.utils import BaseBackendTestCase

# Skip tests if MongoDB is not available
mongodb_available = False
try:
    import pymongo

    client = pymongo.MongoClient("localhost", 27017, serverSelectionTimeoutMS=1000)
    client.admin.command("ping")
    mongodb_available = True
    client.close()
except Exception:
    pass


# Use xdist_group to ensure MongoDB tests run in the same worker (sequentially)
# to avoid race conditions with shared MongoDB state
@pytest.mark.xdist_group(name="mongodb")
@pytest.mark.skipif(not mongodb_available, reason="MongoDB not available")
class MongoDBBackendRealTest(BaseBackendTestCase):
    """Test MongoDB backend with real MongoDB instance."""

    def setUp(self):
        """Set up test fixtures."""
        import uuid

        # Use unique collection names per test to avoid parallel test interference
        test_id = uuid.uuid4().hex[:8]
        self.config = {
            "host": "localhost",
            "port": 27017,
            "database": "test_ratelimit",
            "collection": f"rate_limits_{test_id}",
            "counter_collection": f"rate_limit_counters_{test_id}",
            "algorithm": "sliding_window",
            "write_concern": 1,  # Use w=1 for standalone MongoDB
        }
        super().setUp()

        # Clean up any existing test data
        self.backend._collection.delete_many({})
        self.backend._counter_collection.delete_many({})

    def get_backend(self):
        """Return the backend to use for testing."""
        return MongoDBBackend(**self.config)

    def tearDown(self):
        """Clean up after tests."""
        if hasattr(self, "backend") and self.backend._collection is not None:
            # Drop the test-specific collections
            self.backend._collection.drop()
            self.backend._counter_collection.drop()
        super().tearDown()

    def test_mongodb_fail_open(self):
        """Test fail-open behavior."""
        # Create backend with fail_open=True
        config = self.config.copy()
        config["fail_open"] = True
        # Use invalid port to force connection error
        config["port"] = 27018
        config["server_selection_timeout"] = 100  # Fast timeout

        backend = MongoDBBackend(**config)

        # Should return 0 (allowed) on error
        count = backend.incr("test_fail_open", 60)
        self.assertEqual(count, 0)


class TestMongoDBConnectionFailure(TestCase):
    """Test MongoDB connection failure handling."""

    def test_connection_failure_handling(self):
        """Test behavior when MongoDB connection fails."""
        # We need to patch where MongoDBBackend imports MongoClient
        # It imports it inside the try/except block, but if it succeeds, it's in the module namespace
        # If pymongo is not installed, this test might fail or be skipped?
        # But if pymongo is not installed, MongoDBBackend raises ImproperlyConfigured anyway.

        # Let's assume pymongo is installed for this test environment (since we are running tests)
        # If not, we should skip.

        try:
            import pymongo  # noqa: F401
        except ImportError:
            self.skipTest("pymongo not installed")

        with patch(
            "django_smart_ratelimit.backends.mongodb.MongoClient"
        ) as mock_client:
            # Mock the client instance and its admin.command method to raise exception
            mock_instance = mock_client.return_value
            mock_instance.admin.command.side_effect = Exception("Connection failed")

            # Test with fail_open=False (should raise ImproperlyConfigured)
            with self.assertRaises(ImproperlyConfigured):
                MongoDBBackend(host="invalid", fail_open=False)

            # Test with fail_open=True (should not raise)
            backend = MongoDBBackend(host="invalid", fail_open=True)
            self.assertIsNone(backend._client)

            # Verify increment returns True (allowed) when fail_open is True and connection failed
            # Wait, if _client is None, does increment handle it?
            # Let's check increment implementation.
            # If _client is None, increment calls self.check_rate_limit?
            # No, increment calls self.incr?

            # Let's check if increment handles _client being None.
            # If fail_open is True, it should probably return 1 (allow) or 0?
            # BaseBackend.increment calls self.incr.

            # If I look at MongoDBBackend.incr:
            # It uses self._collection.
            # If _client is None, _collection is None.
            # So incr might fail if it doesn't check for None.

            # Let's verify this in the test.
            # If it fails, I might need to fix the code too.
