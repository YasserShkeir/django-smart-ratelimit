"""The package's public import surface: top-level re-exports and __all__."""

# ---------------------------------------------------------------------------
# Top-level re-exports: the feature helpers (rules, tiers, analytics, geo,
# tenants, GraphQL, StatsD) import from the package root.
# ---------------------------------------------------------------------------


def test_feature_helpers_are_top_level_exports():
    import django_smart_ratelimit as d

    expected = [
        # dynamic rules
        "RuleEngine",
        "rule_engine",
        "get_rule_engine",
        # tiers / groups / overrides / api keys
        "get_user_tier",
        "tier_key",
        "create_user_override",
        "get_tier_from_groups",
        "group_key",
        "extract_api_key",
        "api_key_key",
        "get_api_key_tier",
        # analytics
        "get_traffic_summary",
        "get_top_offenders",
        "get_offender_detail",
        "find_alertable_offenders",
        "send_offender_alerts",
        # geo / tenant / graphql
        "geo_key",
        "get_rate_for_country",
        "GeoProvider",
        "extract_tenant",
        "tenant_key",
        "resolve_tenant_rate",
        "GrapheneRateLimitMiddleware",
        "estimate_query_complexity",
        # statsd
        "StatsDClient",
        "StatsDMetrics",
        "get_statsd_metrics",
    ]
    missing = [s for s in expected if not hasattr(d, s)]
    assert missing == [], f"not re-exported: {missing}"
    # every name is also advertised in __all__
    not_in_all = [s for s in expected if s not in d.__all__]
    assert not_in_all == [], f"missing from __all__: {not_in_all}"


def test_reexports_are_the_same_objects_as_submodules():
    import django_smart_ratelimit as d
    from django_smart_ratelimit import analytics, geo, tenants, tiers

    assert d.geo_key is geo.geo_key
    assert d.tenant_key is tenants.tenant_key
    assert d.tier_key is tiers.tier_key
    assert d.get_traffic_summary is analytics.get_traffic_summary


def test_no_dangling_all_names():
    import django_smart_ratelimit as d

    dangling = [n for n in d.__all__ if not hasattr(d, n)]
    assert dangling == [], f"__all__ lists names that don't resolve: {dangling}"
