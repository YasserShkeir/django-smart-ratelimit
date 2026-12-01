# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 4.x     | :white_check_mark: |
| < 4.0   | :x:                |

Fixes go into the latest 4.x release. Upgrading within 4.x needs no code
changes; see [Upgrading](docs/upgrading.md).

## Reporting a Vulnerability

Please **don't** open a public issue. Report it privately on GitHub:
[open a security advisory](https://github.com/YasserShkeir/django-smart-ratelimit/security/advisories/new).

Include the version, the backend and settings involved, steps to reproduce or a
proof of concept, and what an attacker gains. You'll get a reply within 7 days,
and we'll agree on disclosure timing with you once a fix is ready.

## Scope

In scope, for example:

- Getting past a limit: making requests that are not counted, or that land on
  another client's key
- Spending another user's or tenant's quota
- Crashing the limiter or a backend with crafted input
- Leaking data through headers, logs or metrics

Out of scope:

- Setups the docs and checks already warn about, such as trusting
  `X-Forwarded-For` without `RATELIMIT_TRUSTED_PROXIES` (the
  `django_smart_ratelimit.W001` deploy check flags it)
- Vulnerabilities in Redis, Django or other dependencies (report those to the
  project concerned)
- Volumetric DDoS: a rate limiter in the app does not replace one at the edge
