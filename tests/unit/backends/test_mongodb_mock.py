"""Tests for MongoDB backend using mocks."""

import unittest
from unittest.mock import MagicMock, patch

import pytest

from django_smart_ratelimit.exceptions import BackendError

try:
    import pymongo

    from django_smart_ratelimit.backends.mongodb import MongoDBBackend

    PYMONGO_AVAILABLE = True
except ImportError:
    PYMONGO_AVAILABLE = False


@pytest.mark.skipif(not PYMONGO_AVAILABLE, reason="pymongo not installed")
class TestMongoDBBackendMock(unittest.TestCase):
    """Tests for MongoDB backend using mocks."""

    def setUp(self):
        self.patcher = patch("django_smart_ratelimit.backends.mongodb.MongoClient")
        self.MockMongoClient = self.patcher.start()

        # Setup default mock behavior
        self.mock_client = MagicMock()
        self.MockMongoClient.return_value = self.mock_client
        self.mock_db = MagicMock()
        self.mock_client.__getitem__.return_value = self.mock_db
        self.mock_collection = MagicMock()
        self.mock_counter_collection = MagicMock()

        # The backend accesses db[collection] and db[counter_collection]
        def get_collection(name):
            if name == "rate_limit_counters":
                return self.mock_counter_collection
            return self.mock_collection

        self.mock_db.__getitem__.side_effect = get_collection

    def tearDown(self):
        self.patcher.stop()

    def test_fixed_window_retries_on_duplicate_key_error(self):
        """Concurrent first-hit DuplicateKeyError is retried, not propagated."""
        backend = MongoDBBackend(host="localhost", port=27017, algorithm="fixed_window")

        # First call simulates losing the concurrent insert race; the retry
        # then finds the document created by the winner and increments it.
        self.mock_counter_collection.find_one_and_update.side_effect = [
            pymongo.errors.DuplicateKeyError("E11000 duplicate key"),
            {"count": 2},
        ]

        count = backend.incr("user:1", 60)

        self.assertEqual(count, 2)
        self.assertEqual(self.mock_counter_collection.find_one_and_update.call_count, 2)

    def test_fixed_window_reraises_persistent_duplicate_key_error(self):
        """A persistent DuplicateKeyError surfaces via backend error handling."""
        backend = MongoDBBackend(host="localhost", port=27017, algorithm="fixed_window")

        # Every attempt raises: the retry loop exhausts (3 attempts) and
        # re-raises, which incr() funnels into _handle_backend_error.
        self.mock_counter_collection.find_one_and_update.side_effect = (
            pymongo.errors.DuplicateKeyError("E11000 duplicate key")
        )

        # With fail_open=False (default), incr() surfaces the exhausted error
        # as a BackendError rather than masking a persistent failure.
        with self.assertRaises(BackendError):
            backend.incr("user:1", 60)

        self.assertEqual(self.mock_counter_collection.find_one_and_update.call_count, 3)

    def _server_without_update_pipelines(self):
        """Answer find_one_and_update as MongoDB before 4.2 does.

        It has no update pipelines, so it refuses the token bucket's update;
        an ordinary update (a fixed-window count) works.
        """
        counts = {}

        def find_one_and_update(filter_, update, **_kwargs):
            if isinstance(update, list):
                raise pymongo.errors.OperationFailure(
                    "The dollar ($) prefixed field '$set' in '0.$set' is not "
                    "valid for storage.",
                    code=52,
                )
            key = (filter_["key"], filter_.get("window_start"))
            counts[key] = counts.get(key, 0) + update["$inc"]["count"]
            return {"_id": key, "count": counts[key]}

        self.mock_counter_collection.find_one_and_update.side_effect = (
            find_one_and_update
        )
        return self.mock_counter_collection.find_one_and_update

    def test_token_bucket_refused_by_the_server_is_not_implemented(self):
        """A server that refuses the update pipeline: NotImplementedError.

        The error went to _handle_backend_error, so with fail-open every
        request was allowed. NotImplementedError makes the caller count in
        windows instead, whatever fail-open says, and the update is not sent
        again until TOKEN_BUCKET_RETRY_INTERVAL has passed.
        """
        backend = MongoDBBackend(host="localhost", port=27017, fail_open=True)
        update = self._server_without_update_pipelines()

        with self.assertLogs("django_smart_ratelimit.backends.mongodb", "WARNING"):
            with self.assertRaises(NotImplementedError):
                backend.token_bucket_check("tb:old", 5, 0, 5, 1)
        self.assertEqual(update.call_count, 1)

        with self.assertRaises(NotImplementedError):
            backend.token_bucket_check("tb:old", 5, 0, 5, 1)
        self.assertEqual(update.call_count, 1)  # no round trip meanwhile

        backend._token_bucket_retry_at = 0.0  # the interval has passed
        with self.assertLogs("django_smart_ratelimit.backends.mongodb", "WARNING"):
            with self.assertRaises(NotImplementedError):
                backend.token_bucket_check("tb:old", 5, 0, 5, 1)
        self.assertEqual(update.call_count, 2)

    def test_token_bucket_view_counts_in_windows_on_an_old_server(self):
        """@rate_limit(algorithm="token_bucket") on MongoDB < 4.2, fail-open.

        4.13 counted it in windows (rate=2/m: two requests). The update
        pipeline's refusal used to be handled as a backend error, so with
        RATELIMIT_FAIL_OPEN every request was allowed.
        """
        from django.http import HttpResponse
        from django.test import RequestFactory

        from django_smart_ratelimit import rate_limit

        backend = MongoDBBackend(
            host="localhost", port=27017, fail_open=True, algorithm="fixed_window"
        )
        self._server_without_update_pipelines()

        @rate_limit(
            key="ip",
            rate="2/m",
            algorithm="token_bucket",
            algorithm_config={"bucket_size": 5, "refill_rate": 0},
        )
        def view(_request):
            return HttpResponse("ok")

        factory = RequestFactory()
        with patch(
            "django_smart_ratelimit.decorator.get_backend", return_value=backend
        ):
            codes = [
                view(factory.get("/", REMOTE_ADDR="192.0.2.80")).status_code
                for _ in range(3)
            ]
        self.assertEqual(codes, [200, 200, 429])

    def test_token_bucket_write_concern_error_is_a_backend_error(self):
        """An error after the server ran the update is a backend error."""
        backend = MongoDBBackend(host="localhost", port=27017, fail_open=False)
        self.mock_counter_collection.find_one_and_update.side_effect = (
            pymongo.errors.WriteConcernError("waiting for replication timed out")
        )
        with self.assertRaises(BackendError):
            backend.token_bucket_check("tb:wc", 5, 0, 5, 1)
        self.assertEqual(backend._token_bucket_retry_at, 0.0)
