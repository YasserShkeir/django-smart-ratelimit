"""
CIDR-based allow/deny list implementations for django-smart-ratelimit.

This module provides classes for managing IP allowlists and denylists using CIDR notation.
It supports IPv4 and IPv6 addresses, file-based configuration, and URL-based feeds.

IMPORTANT SECURITY NOTE ON X-Forwarded-For:
The `extract_client_ip` function respects X-Forwarded-For (and CF-Connecting-IP /
X-Real-IP) headers to support proxies and CDNs. These headers are client-controlled and
can be spoofed unless a trusted proxy overwrites them. This library does not yet validate
proxy trust, so when CIDR allow/deny lists drive access control you MUST ensure these
headers are set only by a trusted reverse proxy (and stripped from inbound client
requests at the edge). If your app is exposed directly (no header-sanitizing proxy in
front), a client can spoof its IP to match an allow-list entry or evade a deny-list
entry. See the deployment docs for the recommended proxy configuration.

Examples:
    Basic IP list for allow/deny:

        from django_smart_ratelimit.policy import IPList

        internal_ips = IPList(['10.0.0.0/8', '192.168.1.0/24'])
        if internal_ips.contains('10.0.0.5'):
            # Skip rate limiting
            pass

    File-backed IP list with auto-refresh:

        from django_smart_ratelimit.policy import FileBackedIPList

        blocklist = FileBackedIPList('/etc/ratelimit/blocklist.txt', refresh_interval=300)
        if blocklist.contains(client_ip):
            # Force block this IP
            return HttpResponse(status=429)

    URL-based threat intelligence feed:

        from django_smart_ratelimit.policy import URLBackedIPList

        threat_feed = URLBackedIPList(
            'https://example.com/threats/blocklist.txt',
            refresh_interval=3600,
            http_timeout=10
        )
        if threat_feed.contains(client_ip):
            # Block based on threat intel
            return HttpResponse(status=429)

    Using parse_ip_list for flexible input:

        from django_smart_ratelimit.policy import parse_ip_list, check_lists

        allow_list = parse_ip_list('file:///etc/ratelimit/allowlist.txt')
        deny_list = parse_ip_list(['10.0.0.0/8', '203.0.113.0/24'])

        should_skip, reason = check_lists(request, allow_list, deny_list)
        if should_skip:
            # Skip rate limiting
            pass
        elif reason == 'deny_list':
            # Force block
            return HttpResponse(status=429)
"""

import ipaddress
import logging
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple, Union

from django.http import HttpRequest

logger = logging.getLogger(__name__)

# Maximum number of bytes to read from a URL-backed feed response. Bounds memory
# use against an oversized or hostile feed (defense in depth).
_MAX_URL_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB


def _fail_closed_enabled() -> bool:
    """Return whether deny-list sources should fail closed on initial-load failure.

    Reads ``RATELIMIT_POLICY_FAIL_CLOSED`` from Django settings (default
    ``False`` for backward compatibility). When ``True``, a deny list whose
    source could not be loaded at all (its initial load failed, leaving the
    list empty) causes :func:`check_lists` to deny the request rather than
    silently allowing everyone.
    """
    from django.conf import settings

    return bool(getattr(settings, "RATELIMIT_POLICY_FAIL_CLOSED", False))


class IPList:
    """
    In-memory CIDR-based IP list for checking if an IP is in a set of networks.

    This class efficiently stores and checks IP addresses and CIDR ranges using
    Python's ipaddress module. Single IP addresses are automatically promoted
    to /32 (IPv4) or /128 (IPv6) CIDR notation.

    Args:
        cidrs: List of CIDR strings (e.g., ['10.0.0.0/8', '192.168.0.0/16', '203.0.113.42'])

    Raises:
        ValueError: If any CIDR string is invalid

    Examples:
        >>> allowed = IPList(['10.0.0.0/8', '192.168.1.0/24', '203.0.113.42'])
        >>> allowed.contains('10.0.0.5')
        True
        >>> allowed.contains('192.168.1.100')
        True
        >>> allowed.contains('203.0.113.42')
        True
        >>> allowed.contains('8.8.8.8')
        False
    """

    #: True when a backing source (file/URL) could not be loaded AT ALL on its
    #: initial load, leaving the list empty. Plain in-memory ``IPList`` instances
    #: are always considered loaded. Used by :func:`check_lists` to fail closed
    #: for deny lists when ``RATELIMIT_POLICY_FAIL_CLOSED`` is enabled.
    load_failed: bool = False

    def __init__(self, cidrs: List[str]) -> None:
        """Initialize IPList with CIDR ranges."""
        self.networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []

        for cidr in cidrs:
            try:
                # Handle single IPs by converting to /32 or /128
                if "/" not in cidr:
                    try:
                        ip = ipaddress.ip_address(cidr)
                        if isinstance(ip, ipaddress.IPv4Address):
                            cidr = f"{cidr}/32"
                        else:
                            cidr = f"{cidr}/128"
                    except ValueError as e:
                        raise ValueError(f"Invalid IP address: {cidr}") from e

                network = ipaddress.ip_network(cidr, strict=False)
                self.networks.append(network)
            except ValueError as e:
                raise ValueError(
                    f"Invalid CIDR notation: {cidr}. "
                    f"Expected format like '10.0.0.0/8' or '192.168.1.1'. "
                    f"Error: {e}"
                ) from e

    def contains(self, ip: str) -> bool:
        """
        Check if an IP address is in any of the networks.

        Args:
            ip: IP address string (e.g., '192.168.1.100')

        Returns:
            True if IP is in any network, False otherwise
        """
        try:
            ip_obj = ipaddress.ip_address(ip)
        except ValueError:
            # Invalid IP format
            logger.debug(f"Invalid IP address format: {ip}")
            return False

        # Match the address as presented, but also normalize an IPv4-mapped
        # IPv6 address (e.g. ``::ffff:1.2.3.4``) to its IPv4 form. Without this,
        # a deny/allow entry written as ``1.2.3.4`` would be silently bypassed
        # when the client address arrives in mapped form (and vice versa).
        candidates = [ip_obj]
        mapped = getattr(ip_obj, "ipv4_mapped", None)
        if mapped is not None:
            candidates.append(mapped)

        for candidate in candidates:
            for network in self.networks:
                if candidate.version == network.version and candidate in network:
                    return True
        return False


def _parse_networks(
    cidrs: List[str],
) -> List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]:
    """Validate CIDRs (a bare IP becomes /32 or /128); ValueError if any is bad."""
    networks = []
    for cidr in cidrs:
        if "/" not in cidr:
            try:
                ip = ipaddress.ip_address(cidr)
            except ValueError as e:
                raise ValueError(f"Invalid IP address: {cidr}") from e
            cidr = (
                f"{cidr}/32" if isinstance(ip, ipaddress.IPv4Address) else f"{cidr}/128"
            )
        networks.append(ipaddress.ip_network(cidr, strict=False))
    return networks


# First retry delay after a failed reload; it doubles up to refresh_interval.
_RETRY_BASE_SECONDS = 5.0


class _RefreshingIPList(IPList):
    """Lazy, backed-off reloading shared by the file- and URL-backed lists.

    A failed reload used to leave ``last_refresh`` unchanged, so every lookup
    reloaded again: for a URL, a blocking fetch of up to ``http_timeout`` while
    holding the list's lock. Failures now back off (5 s, doubling, up to
    ``refresh_interval``), and while one caller reloads, the others keep using
    the current list.
    """

    refresh_interval: float
    last_refresh: float
    load_failed: bool
    _ever_loaded: bool
    _lock: threading.RLock
    _next_attempt: float = 0.0
    _failures: int = 0

    def force_refresh(self) -> None:  # pragma: no cover - subclasses override
        """Reload the list now."""
        raise NotImplementedError

    def _install(
        self, networks: List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]
    ) -> None:
        with self._lock:
            self.networks = networks
            self.last_refresh = time.time()
            self._ever_loaded = True
            # A successful (re)load clears any prior initial-load failure.
            self.load_failed = False
        self._refresh_finished(True)

    def _refresh_finished(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self._failures = 0
                self._next_attempt = 0.0
                return
            self._failures += 1
            delay = min(
                float(self.refresh_interval),
                _RETRY_BASE_SECONDS * 2 ** min(self._failures - 1, 30),
            )
            self._next_attempt = time.time() + delay

    def _check_refresh(self) -> None:
        """Reload if the interval has passed and no retry is pending."""
        now = time.time()
        with self._lock:
            if now - self.last_refresh <= self.refresh_interval:
                return
            if now < self._next_attempt:
                return
            # Claim this reload so concurrent lookups do not start their own.
            self._next_attempt = now + self.refresh_interval
        self.force_refresh()

    def contains(self, ip: str) -> bool:
        """
        Check if an IP address is in any of the networks.

        Performs a lazy refresh check before lookup.

        Args:
            ip: IP address string

        Returns:
            True if IP is in any network, False otherwise
        """
        self._check_refresh()
        return super().contains(ip)


class FileBackedIPList(_RefreshingIPList):
    """
    File-backed CIDR-based IP list with automatic refresh capability.

    This class reads IP ranges from a file and periodically refreshes the list
    from disk. The refresh is lazy (only checked on lookup after the interval
    has passed) and thread-safe.

    File format:
        - One CIDR range or IP per line
        - Comments starting with '#' are ignored
        - Blank lines are ignored
        - Examples: 10.0.0.0/8, 192.168.1.0/24, 203.0.113.42

    Args:
        path: File path to read CIDRs from
        refresh_interval: Seconds between file refreshes (default: 300)

    Note:
        A missing file (or invalid CIDR content) on the initial load is logged
        as an error and leaves the list empty rather than raising — so a
        transiently-unavailable file does not crash application startup. When
        this happens ``load_failed`` is set to True; for a deny list this means
        :func:`check_lists` will fail closed if ``RATELIMIT_POLICY_FAIL_CLOSED``
        is enabled. Use ``force_refresh()`` to reload (a successful reload
        clears ``load_failed``), and check ``networks`` if you need to confirm
        entries were loaded.

    Examples:
        >>> blocklist = FileBackedIPList('/etc/ratelimit/blocklist.txt', refresh_interval=300)
        >>> if blocklist.contains('10.0.0.5'):
        ...     # Handle blocked IP
        ...     pass

        >>> blocklist.force_refresh()  # Explicitly reload from disk
    """

    def __init__(self, path: str, refresh_interval: int = 300) -> None:
        """Initialize FileBackedIPList."""
        self.path = path
        self.refresh_interval = refresh_interval
        self.last_refresh = 0.0
        self._lock = threading.RLock()
        self.networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        # Becomes True once any load (initial or refresh) succeeds; used to tell
        # an initial-load failure apart from a transient refresh failure.
        self._ever_loaded = False
        # True only while the *initial* load has not yet succeeded. A later
        # successful refresh clears it; a transient refresh failure that keeps
        # last-good does NOT set it.
        self.load_failed = False

        # Load initial list
        self.force_refresh()
        if not self._ever_loaded:
            self.load_failed = True
            logger.error(
                "Deny/allow-list source %s failed its initial load; list is empty. "
                "Enable RATELIMIT_POLICY_FAIL_CLOSED to deny on this condition.",
                self.path,
            )

    def _read_file(self) -> List[str]:
        """
        Read and parse CIDR list from file.

        Returns:
            List of valid CIDR strings

        Raises:
            FileNotFoundError: If file does not exist
            ValueError: If file cannot be read
        """
        try:
            path_obj = Path(self.path)
            if not path_obj.exists():
                raise FileNotFoundError(f"IP list file not found: {self.path}")

            cidrs = []
            with open(path_obj, "r", encoding="utf-8") as f:
                for line_num, line in enumerate(f, 1):
                    # Strip whitespace and skip empty lines/comments
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    cidrs.append(line)

            return cidrs
        except FileNotFoundError:
            raise
        except Exception as e:
            raise ValueError(f"Failed to read IP list file {self.path}: {e}") from e

    def force_refresh(self) -> None:
        """Force an immediate refresh of the IP list from disk."""
        try:
            networks = _parse_networks(self._read_file())
        except FileNotFoundError:
            logger.warning(
                f"IP list file {self.path} not found, keeping last loaded list"
            )
            self._refresh_finished(False)
            return
        except ValueError as e:
            logger.error(f"Invalid CIDR in {self.path}: {e}, keeping last loaded list")
            self._refresh_finished(False)
            return
        self._install(networks)
        logger.debug(f"Refreshed IP list from {self.path}: {len(networks)} networks")


class URLBackedIPList(_RefreshingIPList):
    """
    URL-backed CIDR-based IP list with automatic refresh capability.

    This class fetches IP ranges from a URL (e.g., a threat intelligence feed)
    and periodically refreshes the list. The refresh is lazy (only checked on
    lookup after the interval has passed) and thread-safe.

    Expected response format:
        - Newline-separated CIDR ranges or IP addresses
        - Comments starting with '#' are ignored
        - Blank lines are ignored

    Args:
        url: URL to fetch IP list from (must start with http:// or https://)
        refresh_interval: Seconds between URL fetches (default: 3600)
        http_timeout: Seconds to wait for HTTP response (default: 10)

    Raises:
        ValueError: If URL is invalid or contains invalid CIDRs

    Examples:
        >>> threat_feed = URLBackedIPList(
        ...     'https://example.com/threats/blocklist.txt',
        ...     refresh_interval=3600,
        ...     http_timeout=10
        ... )
        >>> if threat_feed.contains('203.0.113.5'):
        ...     # Handle threat IP
        ...     pass
    """

    def __init__(
        self,
        url: str,
        refresh_interval: int = 3600,
        http_timeout: int = 10,
    ) -> None:
        """Initialize URLBackedIPList."""
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"URL must start with http:// or https://: {url}")

        if url.startswith("http://"):
            logger.warning(
                "URL-backed IP list feed %s uses plain http:// (no TLS); the feed "
                "can be tampered with in transit. Use https:// for integrity.",
                url,
            )

        self.url = url
        self.refresh_interval = refresh_interval
        self.http_timeout = http_timeout
        self.last_refresh = 0.0
        self._lock = threading.RLock()
        self.networks: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        # Becomes True once any load (initial or refresh) succeeds; used to tell
        # an initial-load failure apart from a transient refresh failure.
        self._ever_loaded = False
        # True only while the *initial* load has not yet succeeded. A later
        # successful refresh clears it; a transient refresh failure that keeps
        # last-good does NOT set it.
        self.load_failed = False

        # Load initial list
        self.force_refresh()
        if not self._ever_loaded:
            self.load_failed = True
            logger.error(
                "Deny/allow-list source %s failed its initial load; list is empty. "
                "Enable RATELIMIT_POLICY_FAIL_CLOSED to deny on this condition.",
                self.url,
            )

    def _fetch_url(self) -> List[str]:
        """
        Fetch and parse CIDR list from URL.

        Returns:
            List of valid CIDR strings

        Raises:
            ValueError: If URL fetch fails or response is invalid
        """
        try:
            request = urllib.request.Request(self.url)
            request.add_header("User-Agent", "django-smart-ratelimit/3.0.0")

            with urllib.request.urlopen(  # nosec B310 - URL is opt-in by caller via source=
                request, timeout=self.http_timeout
            ) as response:
                # Cap the read to bound memory against an oversized/hostile feed.
                # Read one extra byte so we can detect (and reject) truncation.
                raw = response.read(_MAX_URL_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_URL_RESPONSE_BYTES:
                    raise ValueError(
                        f"IP list from {self.url} exceeds the "
                        f"{_MAX_URL_RESPONSE_BYTES}-byte limit; refusing to load"
                    )
                content = raw.decode("utf-8")

            cidrs = []
            for line in content.splitlines():
                # Strip whitespace and skip empty lines/comments
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                cidrs.append(line)

            return cidrs
        except (urllib.error.URLError, urllib.error.HTTPError) as e:
            raise ValueError(f"Failed to fetch IP list from {self.url}: {e}") from e
        except Exception as e:
            raise ValueError(f"Error fetching IP list from {self.url}: {e}") from e

    def force_refresh(self) -> None:
        """Force an immediate refresh of the IP list from the URL."""
        # Fetched outside the lock: lookups keep using the current list.
        try:
            networks = _parse_networks(self._fetch_url())
        except ValueError as e:
            logger.error(
                f"Failed to refresh IP list from {self.url}: {e}, "
                f"keeping last loaded list"
            )
            self._refresh_finished(False)
            return
        self._install(networks)
        logger.debug(f"Refreshed IP list from {self.url}: {len(networks)} networks")


def parse_ip_list(source: Union[str, List[str], IPList, None]) -> Optional[IPList]:
    """
    Parse various input formats into an IPList instance.

    Supports:
        - None -> returns None
        - IPList instance -> returns as-is
        - List[str] -> wraps in IPList
        - str starting with 'file://' -> wraps in FileBackedIPList
        - str that is an existing file path -> wraps in FileBackedIPList
        - str starting with 'http://' or 'https://' -> wraps in URLBackedIPList
        - str single CIDR/IP -> wraps in IPList

    Args:
        source: Input source (various formats)

    Returns:
        IPList instance or None

    Examples:
        >>> allow = parse_ip_list(['10.0.0.0/8', '192.168.0.0/16'])
        >>> allow = parse_ip_list('file:///etc/ratelimit/allowlist.txt')
        >>> allow = parse_ip_list('https://example.com/ips.txt')
        >>> allow = parse_ip_list('203.0.113.42')
        >>> allow = parse_ip_list(None)  # Returns None
    """
    if source is None:
        return None

    if isinstance(source, IPList):
        return source

    if isinstance(source, list):
        return IPList(source)

    if isinstance(source, str):
        # File-backed list
        if source.startswith("file://"):
            path = source[7:]  # Remove 'file://' prefix
            return FileBackedIPList(path)

        # Check if it's an existing file path
        if Path(source).exists():
            return FileBackedIPList(source)

        # URL-backed list
        if source.startswith(("http://", "https://")):
            return URLBackedIPList(source)

        # Single CIDR/IP
        return IPList([source])

    # Unsupported type, return None
    logger.warning(f"Unsupported IP list source type: {type(source)}")
    return None


# Cache of parsed trusted-proxy IPLists, keyed by the raw setting value so a
# changed RATELIMIT_TRUSTED_PROXIES (e.g. via override_settings) re-parses.
_TRUSTED_PROXY_CACHE: dict = {}

# Forwarded headers consulted in the legacy (trust-everything) path, in order.
_FORWARDED_HEADERS = (
    "HTTP_CF_CONNECTING_IP",  # Cloudflare
    "HTTP_X_FORWARDED_FOR",  # Standard proxy header
    "HTTP_X_REAL_IP",  # Nginx
)


def _get_trusted_proxies() -> Optional[IPList]:
    """Return the configured trusted-proxy IPList, or None if not configured."""
    from django.conf import settings

    raw = getattr(settings, "RATELIMIT_TRUSTED_PROXIES", None)
    if not raw:
        return None
    key = tuple(raw)
    cached = _TRUSTED_PROXY_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        ip_list = IPList(list(raw))
    except ValueError as exc:
        logger.warning(
            "Invalid RATELIMIT_TRUSTED_PROXIES (%s); ignoring proxy trust config",
            exc,
        )
        return None
    _TRUSTED_PROXY_CACHE[key] = ip_list
    return ip_list


def _client_from_trusted_chain(request: HttpRequest, trusted: IPList) -> str:
    """Pick the real client IP when the request came from a trusted proxy.

    The X-Forwarded-For chain is ``client, proxy1, proxy2, ...`` (left to
    right). Walking from the right and returning the first address that is not
    a trusted proxy yields the real client even when several proxies are
    chained, and prevents a client from spoofing the value by prepending fake
    entries.
    """
    xff = (request.META.get("HTTP_X_FORWARDED_FOR") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for addr in reversed(parts):
            if not trusted.contains(addr):
                return addr
        if parts:
            # Every hop was a trusted proxy — the left-most entry is the client.
            return parts[0]
    for header in ("HTTP_CF_CONNECTING_IP", "HTTP_X_REAL_IP"):
        value = (request.META.get(header) or "").strip()
        if value:
            return value
    return ""


def get_client_ip(request: HttpRequest) -> str:
    """
    Extract the client IP from a Django request, honoring proxy-trust config.

    Behavior:

    - If ``RATELIMIT_TRUSTED_PROXIES`` is set (a list of IP/CIDR strings),
      forwarded headers are honored ONLY when ``REMOTE_ADDR`` is one of those
      trusted proxies; the client IP is the right-most non-trusted entry of the
      ``X-Forwarded-For`` chain. Requests that did not arrive via a trusted
      proxy fall back to ``REMOTE_ADDR``. This is the secure configuration.
    - Else if ``RATELIMIT_TRUST_FORWARDED_HEADERS`` is False, ``REMOTE_ADDR`` is
      used directly (forwarded headers ignored).
    - Otherwise (the default, backward-compatible behavior), the first present
      forwarded header (CF-Connecting-IP, then the left-most X-Forwarded-For,
      then X-Real-IP) is trusted, falling back to ``REMOTE_ADDR``.

    SECURITY: forwarded headers are client-controlled and spoofable unless a
    trusted proxy overwrites them. Configure ``RATELIMIT_TRUSTED_PROXIES`` (or
    set ``RATELIMIT_TRUST_FORWARDED_HEADERS = False``) whenever IP-based limits
    or CIDR allow/deny lists are security-relevant.

    Args:
        request: Django HTTP request object

    Returns:
        Client IP address string, or "unknown" if none could be determined.
    """
    from django.conf import settings

    remote_addr = (request.META.get("REMOTE_ADDR") or "").strip()

    # If trusted-proxy mode is requested at all, stay in it even when the value
    # is unparseable: forwarded headers are honored ONLY for a request arriving
    # from a VALID trusted proxy, and everything else (including a misconfigured
    # proxy list) uses REMOTE_ADDR. A configuration typo therefore fails SECURE
    # rather than silently reverting to trusting client-supplied headers.
    if getattr(settings, "RATELIMIT_TRUSTED_PROXIES", None):
        trusted = _get_trusted_proxies()
        if trusted is not None and remote_addr and trusted.contains(remote_addr):
            client = _client_from_trusted_chain(request, trusted)
            if client:
                return client
        return remote_addr or "unknown"

    if not getattr(settings, "RATELIMIT_TRUST_FORWARDED_HEADERS", True):
        return remote_addr or "unknown"

    # Legacy/default behavior: trust the first present forwarded header.
    for header in _FORWARDED_HEADERS + ("REMOTE_ADDR",):
        value = (request.META.get(header) or "").strip()
        if value and value != "unknown":
            if "," in value:
                value = value.split(",")[0].strip()
            if value:
                return value
    return "unknown"


def extract_client_ip(request: HttpRequest) -> str:
    """
    Extract client IP address from a Django request.

    Thin wrapper around :func:`get_client_ip` kept for backwards compatibility.
    Proxy-header trust is configurable — see :func:`get_client_ip`.

    Args:
        request: Django HTTP request object

    Returns:
        Client IP address string or "unknown" if unable to extract

    Examples:
        >>> ip = extract_client_ip(request)
        >>> if blocklist.contains(ip):
        ...     # Handle blocked IP
        ...     pass
    """
    ip = get_client_ip(request)
    if ip:
        return ip

    return "unknown"


def check_lists(
    request: HttpRequest,
    allow_list: Optional[IPList] = None,
    deny_list: Optional[IPList] = None,
) -> Tuple[bool, str]:
    """
    Check if request IP is in allow/deny lists.

    Checks precedence:
        0. If ``RATELIMIT_POLICY_FAIL_CLOSED`` is True and the deny_list source
           failed its INITIAL load (the list is empty because it could not be
           loaded at all) -> returns (False, "deny_list") [fail closed]
        1. If IP is in deny_list -> returns (False, "deny_list") [force block]
        2. If IP is in allow_list -> returns (True, "allow_list") [skip rate limiting]
        3. Otherwise -> returns (False, "") [continue normal rate limiting]

    Fail-closed behavior:
        By default a deny list whose source cannot be loaded at all (e.g. a
        missing file or unreachable feed on the initial load) is empty and
        therefore allows everyone — a fail-OPEN posture. Set
        ``RATELIMIT_POLICY_FAIL_CLOSED = True`` to instead deny requests while
        the deny-list source is unavailable. A transient refresh failure that
        keeps the last-good list does NOT trigger fail-closed.

    Args:
        request: Django HTTP request object
        allow_list: IPList of IPs to allow (bypass rate limiting)
        deny_list: IPList of IPs to deny (force block)

    Returns:
        Tuple of (should_skip_rate_limit, reason):
            - (True, "allow_list") if IP should skip rate limiting
            - (False, "deny_list") if IP should be force-blocked
            - (False, "") if neither list matches (normal rate limiting applies)

    Examples:
        >>> allow = IPList(['10.0.0.0/8'])
        >>> deny = IPList(['10.0.0.5'])
        >>> should_skip, reason = check_lists(request, allow, deny)
        >>> if reason == 'deny_list':
        ...     return HttpResponse('Blocked', status=429)
        >>> elif should_skip:
        ...     # Skip rate limiting
        ...     pass
        >>> else:
        ...     # Apply normal rate limiting
        ...     pass
    """
    client_ip = extract_client_ip(request)

    # Fail closed: if the deny-list source could not be loaded at all on its
    # initial load, an empty deny list would otherwise silently allow everyone.
    if (
        deny_list is not None
        and getattr(deny_list, "load_failed", False)
        and _fail_closed_enabled()
    ):
        logger.error(
            "Deny-list source unavailable and RATELIMIT_POLICY_FAIL_CLOSED is "
            "enabled; denying request from %s",
            client_ip,
        )
        return (False, "deny_list")

    # Deny takes precedence
    if deny_list and deny_list.contains(client_ip):
        return (False, "deny_list")

    # Then check allow list
    if allow_list and allow_list.contains(client_ip):
        return (True, "allow_list")

    # Neither list matched
    return (False, "")
