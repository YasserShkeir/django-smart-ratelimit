"""Tests for the StatsD exporter (django_smart_ratelimit.statsd)."""

from django.test import override_settings

from django_smart_ratelimit.statsd import StatsDClient, StatsDMetrics

# ---------------------------------------------------------------------------
# StatsD exporter
# ---------------------------------------------------------------------------


class _FakeStatsD:
    def __init__(self):
        self.calls = []

    def incr(self, metric, value=1, tags=None):
        self.calls.append(("c", metric, value, tags))

    def timing(self, metric, ms, tags=None):
        self.calls.append(("ms", metric, ms, tags))

    def gauge(self, metric, value, tags=None):
        self.calls.append(("g", metric, value, tags))


def test_statsd_line_format():
    client = StatsDClient(prefix="django_ratelimit")
    line = client.format_metric("requests", 3, "c", {"backend": "redis"})
    assert line == "django_ratelimit.requests:3|c|#backend:redis"
    assert client.format_metric("x", 1, "c") == "django_ratelimit.x:1|c"


def test_statsd_record_request_emits_counter_and_timing():
    fake = _FakeStatsD()
    metrics = StatsDMetrics(client=fake)
    assert metrics.enabled is True

    metrics.record_request("ip:1.2.3.4", "redis", allowed=True, duration_seconds=0.01)
    metrics.record_request("ip:1.2.3.4", "redis", allowed=False, duration_seconds=0.02)

    units = [c[0] for c in fake.calls]
    assert units.count("c") == 3  # allowed:1 + denied(counter+denied_total):2
    assert units.count("ms") == 2
    # A denied request emits both the result=denied counter and requests_denied.
    names = [c[1] for c in fake.calls if c[0] == "c"]
    assert "requests_denied" in names


def test_statsd_disabled_without_config_is_noop():
    StatsDMetrics.reset()
    with override_settings(RATELIMIT_STATSD={"ENABLED": False}):
        metrics = StatsDMetrics()
        assert metrics.enabled is False
        # No client -> calls are no-ops and never raise.
        metrics.record_request("k", "memory", allowed=True, duration_seconds=0.0)
        metrics.set_active_keys("memory", 5)
    StatsDMetrics.reset()


def test_statsd_half_open_state_is_one():
    """The state value "half_open" exported as closed (0)."""
    fake = _FakeStatsD()
    StatsDMetrics(client=fake).set_circuit_breaker_state("redis", "half_open")
    assert fake.calls[-1][:3] == ("g", "circuit_breaker_state", 1)
