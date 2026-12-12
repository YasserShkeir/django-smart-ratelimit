"""RATELIMIT_IPV4_MASK / RATELIMIT_IPV6_MASK: one counter per client network.

Every IPv6 address had its own counter, so a client could rotate addresses
inside its /64 and get a fresh limit each time. With the masks, the network
address replaces the client address in IP keys (as in django-ratelimit). The
defaults (32 and 128) leave every key exactly as it was.
"""

from unittest import mock

import pytest

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from django_smart_ratelimit import rate_limit
from django_smart_ratelimit.auth_utils import extract_user_identifier
from django_smart_ratelimit.backends import clear_backend_cache
from django_smart_ratelimit.config import get_settings
from django_smart_ratelimit.key_functions import generate_key, get_ip_key
from django_smart_ratelimit.middleware import default_key_function
from django_smart_ratelimit.utils import is_exempt_request

MEMORY = "django_smart_ratelimit.backends.memory.MemoryBackend"
SAME_64 = [
    "2001:db8:1:2::1",
    "2001:db8:1:2::2",
    "2001:db8:1:2:aaaa::3",
    "2001:db8:1:2:ffff:ffff:ffff:4",
]


class _User:
    def __init__(self, pk=None):
        self.is_authenticated = pk is not None
        self.id = self.pk = pk


def _req(ip, user=None):
    request = RequestFactory().get("/")
    request.META["REMOTE_ADDR"] = ip
    request.user = user or _User()
    return request


@pytest.fixture(autouse=True)
def _remote_addr_only():
    # The test addresses come from REMOTE_ADDR only.
    with override_settings(RATELIMIT_TRUST_FORWARDED_HEADERS=False):
        yield


@pytest.mark.parametrize(
    "ip",
    [
        "203.0.113.7",
        "2001:DB8::1",
        "2001:0db8:0000::0001",
        "::ffff:203.0.113.7",
        "fe80::1%eth0",
        "not-an-ip",
    ],
)
def test_default_masks_leave_keys_unchanged(ip):
    """Byte for byte: not even normalised, so no counter starts again."""
    assert generate_key("ip", _req(ip)) == f"ip:{ip}"
    assert generate_key("user_or_ip", _req(ip)) == f"ip:{ip}"
    assert default_key_function(_req(ip)) == f"middleware:{ip}"


def test_default_masks_do_not_parse_the_address():
    """With the defaults, a request pays for no address parsing."""
    with mock.patch(
        "django_smart_ratelimit.key_functions.ipaddress.ip_address",
        side_effect=AssertionError("parsed"),
    ):
        assert get_ip_key(_req("2001:db8::1")) == "ip:2001:db8::1"


@override_settings(RATELIMIT_IPV6_MASK=64)
def test_ipv6_mask_keys_a_client_network():
    keys = {generate_key("ip", _req(ip)) for ip in SAME_64}
    assert keys == {"ip:2001:db8:1:2::"}
    assert generate_key("ip", _req("2001:db8:1:3::1")) == "ip:2001:db8:1:3::"
    # The IPv4 mask is still 32: IPv4 keys are unchanged.
    assert generate_key("ip", _req("203.0.113.7")) == "ip:203.0.113.7"


@override_settings(RATELIMIT_IPV4_MASK=24)
def test_ipv4_mask_keys_a_client_network():
    assert generate_key("ip", _req("203.0.113.7")) == "ip:203.0.113.0"
    assert generate_key("ip", _req("203.0.113.250")) == "ip:203.0.113.0"
    assert generate_key("ip", _req("203.0.114.7")) == "ip:203.0.114.0"
    # The IPv6 mask is still 128: IPv6 keys are unchanged, case included.
    assert generate_key("ip", _req("2001:DB8::1")) == "ip:2001:DB8::1"


@pytest.mark.parametrize(
    "masks, expected",
    [
        ({"RATELIMIT_IPV4_MASK": 24}, "ip:203.0.113.0"),
        ({"RATELIMIT_IPV6_MASK": 64}, "ip:::ffff:203.0.113.7"),
    ],
    ids=["ipv4-mask", "ipv6-mask-only"],
)
def test_ipv4_mapped_address_takes_the_ipv4_mask(masks, expected):
    """An IPv4 client on a dual-stack socket is an IPv4 client.

    Under the IPv6 mask, every such client would share the network ``::``.
    """
    with override_settings(**masks):
        assert generate_key("ip", _req("::ffff:203.0.113.7")) == expected


@override_settings(RATELIMIT_IPV4_MASK=16, RATELIMIT_IPV6_MASK=48)
def test_a_value_that_is_not_an_address_is_kept():
    assert generate_key("ip", _req("")) == "ip:unknown"
    assert generate_key("ip", _req("not-an-ip")) == "ip:not-an-ip"


@override_settings(RATELIMIT_IPV6_MASK=64)
def test_every_ip_key_is_masked():
    anon, signed_in = _req(SAME_64[1]), _req(SAME_64[1], _User(5))
    assert generate_key("user_or_ip", anon) == "ip:2001:db8:1:2::"
    assert generate_key("user_or_ip", signed_in) == "user:5"
    assert generate_key("user", anon) == "ip:2001:db8:1:2::"
    assert default_key_function(anon) == "middleware:2001:db8:1:2::"
    assert extract_user_identifier(anon) == "ip:2001:db8:1:2::"


@override_settings(RATELIMIT_IPV6_MASK=64)
def test_drf_throttle_identity_is_masked():
    pytest.importorskip("rest_framework")
    from django_smart_ratelimit.integrations.drf import (
        AnonRateLimitThrottle,
        SmartRateLimitThrottle,
        UserRateLimitThrottle,
    )

    request = _req(SAME_64[2])
    for throttle in (SmartRateLimitThrottle, AnonRateLimitThrottle):
        assert throttle().get_cache_key(request, None) == "ip:2001:db8:1:2::"
    assert UserRateLimitThrottle().get_cache_key(request, None) == "ip:2001:db8:1:2::"


@override_settings(RATELIMIT_IPV6_MASK=64)
def test_exemptions_match_the_client_address_not_its_network():
    assert is_exempt_request(_req("2001:db8:1:2::5"), exempt_ips=["2001:db8:1:2::5"])
    assert not is_exempt_request(
        _req("2001:db8:1:2::6"), exempt_ips=["2001:db8:1:2::5"]
    )


@override_settings(
    RATELIMIT_IPV6_MASK=64,
    RATELIMIT_BACKEND=MEMORY,
)
def test_rotating_addresses_in_one_network_share_the_limit():
    clear_backend_cache()
    try:

        @rate_limit(key="ip", rate="2/m")
        def view(_request):
            return HttpResponse("ok")

        codes = [view(_req(ip)).status_code for ip in SAME_64]
        assert codes == [200, 200, 429, 429]
        assert view(_req("2001:db8:1:3::1")).status_code == 200
    finally:
        clear_backend_cache()


@pytest.mark.parametrize(
    "name, value",
    [
        ("RATELIMIT_IPV4_MASK", 33),
        ("RATELIMIT_IPV4_MASK", -1),
        ("RATELIMIT_IPV6_MASK", 129),
        ("RATELIMIT_IPV6_MASK", "64"),
        ("RATELIMIT_IPV6_MASK", 64.0),
        ("RATELIMIT_IPV6_MASK", True),
        ("RATELIMIT_IPV6_MASK", None),
    ],
)
def test_invalid_mask_is_improperly_configured(name, value):
    with override_settings(**{name: value}):
        with pytest.raises(ImproperlyConfigured, match=name):
            get_settings()


@pytest.mark.parametrize(
    "masks", [{"RATELIMIT_IPV4_MASK": 0}, {"RATELIMIT_IPV6_MASK": 128}]
)
def test_valid_mask_bounds(masks):
    with override_settings(**masks):
        settings = get_settings()
    assert (settings.ipv4_mask, settings.ipv6_mask) == (
        masks.get("RATELIMIT_IPV4_MASK", 32),
        masks.get("RATELIMIT_IPV6_MASK", 128),
    )
