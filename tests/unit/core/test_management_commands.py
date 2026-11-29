"""Expanded tests for management commands."""

import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings


class RateLimitHealthCommandTests(TestCase):
    """Tests for ratelimit_health command behavior."""

    @override_settings(INSTALLED_APPS=["django_smart_ratelimit"])
    def test_health_command_runs(self):
        """Test that the health command runs and produces output."""
        out = StringIO()
        call_command("ratelimit_health", stdout=out)
        # Expect some output
        self.assertTrue(out.getvalue())

    def test_health_reports_unhealthy_when_store_unreachable_with_fail_open(self):
        """Unreachable store must report unhealthy even when fail_open is True.

        get_count() honors fail_open and masks store errors by returning a
        default value, so the health check must rely on health_check() which
        probes connectivity directly and does not fail open.
        """

        class _FailOpenBackend:
            """Backend that fails open.

            get_count masks errors while health_check reports the real
            connectivity failure.
            """

            fail_open = True

            def get_count(self, key, period=60):
                # Simulates a fail-open default: the underlying store raised,
                # but the error was masked and a default value is returned.
                return 0

            def health_check(self):
                return {"status": "unhealthy", "error": "store unreachable"}

        backend = _FailOpenBackend()

        with mock.patch(
            "django_smart_ratelimit.management.commands."
            "ratelimit_health.get_backend",
            return_value=backend,
        ):
            out = StringIO()
            from django.core.management.base import CommandError

            with self.assertRaises(CommandError):  # unhealthy exits non-zero
                call_command("ratelimit_health", "--json", stdout=out)

        result = json.loads(out.getvalue())
        self.assertFalse(result["healthy"])
        self.assertEqual(result["error"], "store unreachable")


class CommandFixesTests(TestCase):
    """Audit F10 and F11: quota admin, alerts dry run, rule reload, health."""

    def test_quota_admin_shows_the_limit_read_only(self):
        """The admin offered to edit the limit, but the next request wrote the
        decorator's limit back, so the edit was never enforced.
        """
        from django_smart_ratelimit.admin import QuotaAdmin

        self.assertIn("limit", QuotaAdmin.readonly_fields)
        self.assertNotIn("limit", QuotaAdmin.list_editable)

    @override_settings(RATELIMIT_ALERT_THRESHOLD=5)
    def test_alerts_dry_run_uses_the_threshold_setting(self):
        """The dry run ignored RATELIMIT_ALERT_THRESHOLD ("nothing to do")."""
        out = StringIO()
        call_command("ratelimit_alerts", "--dry-run", stdout=out)
        self.assertIn("offender(s) >= 5 blocked", out.getvalue())

    def test_rule_reload_reaches_other_workers(self):
        """Invalidation reached only its own process, so other workers kept
        their rules until the TTL ran out; ratelimit_reload_rules reached no
        web worker at all.
        """
        from django_smart_ratelimit.rules import RuleEngine

        worker = RuleEngine(cache_timeout=3600)
        with mock.patch.object(worker, "_load_rules", return_value=[]) as load:
            worker.get_rules_for_request(mock.Mock(path="/", method="GET"))
            call_command("ratelimit_reload_rules", stdout=StringIO())
            worker._next_shared_check = 0.0  # a second has passed
            worker.get_rules_for_request(mock.Mock(path="/", method="GET"))
            worker.get_rules_for_request(mock.Mock(path="/", method="GET"))
        self.assertEqual(load.call_count, 2)

    def test_health_exits_non_zero_when_unhealthy(self):
        """The command always exited 0, so probes never failed."""
        from django.core.management.base import CommandError

        backend = mock.Mock(spec=["health_check"])
        backend.health_check.return_value = {"status": "unhealthy", "error": "down"}
        with mock.patch(
            "django_smart_ratelimit.management.commands.ratelimit_health.get_backend",
            return_value=backend,
        ):
            with self.assertRaises(CommandError):
                call_command("ratelimit_health", stdout=StringIO())
            backend.health_check.return_value = {"status": "healthy"}
            call_command("ratelimit_health", stdout=StringIO())
