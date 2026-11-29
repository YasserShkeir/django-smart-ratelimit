"""Management command: reload the dynamic rate-limit rule cache.

Invalidating the cache forces the next request to reload rules from the database.
The cache is normally invalidated automatically on rule save/delete and expires
after ``RATELIMIT_RULE_CACHE_TIMEOUT`` seconds; this command is for forcing a
reload manually (e.g. after a bulk DB import that bypassed model signals). It
reaches the web workers through Django's default cache, so that cache must be
shared (not the per-process LocMemCache).
"""

from typing import Any

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    """Invalidate the dynamic rate-limit rule cache."""

    help = "Reload (invalidate the cache of) dynamic rate-limit rules."

    def handle(self, *args: Any, **options: Any) -> None:
        """Invalidate the rule cache and report the active rule count."""
        from django_smart_ratelimit.models import RateLimitRule
        from django_smart_ratelimit.rules import rule_engine

        rule_engine.invalidate_cache()
        active = RateLimitRule.objects.filter(is_active=True).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Rate-limit rule cache reloaded ({active} active rule(s))."
            )
        )
        # The reload reaches other processes through Django's default cache.
        # A per-process cache cannot carry it, so web workers keep their rules
        # until RATELIMIT_RULE_CACHE_TIMEOUT runs out.
        from django.conf import settings

        backend = settings.CACHES.get("default", {}).get("BACKEND", "")
        if backend.endswith(("LocMemCache", "DummyCache")):
            self.stdout.write(
                self.style.WARNING(
                    "The default cache is per-process, so running web workers "
                    "reload only when RATELIMIT_RULE_CACHE_TIMEOUT expires. "
                    "Use a shared cache (Redis, Memcached, database) to reach "
                    "them."
                )
            )
