# Accessibility

django-smart-ratelimit is a server-side library, and most of it has no user
interface. This page covers the parts people see or read: the staff dashboard,
the responses the library sends, its commands and its documentation.

Last reviewed: 12 December 2026.

## Commitment

The HTML this project ships aims to meet WCAG 2.2 level AA. An accessibility
problem is treated as a bug.

## What is covered

| Part | State |
| --- | --- |
| Staff dashboard (`dashboard/`) | Audited with AccessLint against the WCAG 2.2 level A and AA rules: no violations. It is plain HTML and CSS with no JavaScript, and every control works with the keyboard. This applies from 4.14.1; see "Known limitations". |
| 429 responses | The library sends the status code, the `Retry-After` and `X-RateLimit-*` headers, and a plain-text body, or JSON when the client asks for it. If you render your own template for the 429 page, its accessibility is yours to check. |
| Management commands | Plain text through Django's own styling, so `--no-color` and `--force-color` work. |
| Documentation | Built with Material for MkDocs: a light theme, keyboard navigation and search. Seven pages (home, decorator, configuration, backends, algorithms, DRF, django-modern-rest) were audited with AccessLint for text contrast and for links that only colour sets apart: no violations. Links in text are underlined. The theme's navigation markup puts `aria-expanded` on `nav` elements, which is not allowed there (two violations on each page). |

## Supported environments

The dashboard needs only a browser that renders HTML and CSS. It was checked
in Chrome. It does not need JavaScript and it follows the browser's zoom and
text size.

## Known limitations

- The checks above are automated. Nobody has tested the dashboard or the
  documentation with a screen reader yet.
- In 4.14.0 and earlier, the dashboard's "Window" dropdown has no label, the
  form submits as soon as the value changes, and the help text has a contrast
  of 3.54:1 (4.5:1 is the minimum). All three are fixed in 4.14.1.
- The dashboard is in English only.
- The documentation theme's navigation issue, above, is not fixed.
- Only the seven documentation pages named above were audited, and only by an
  automated tool. The site has no dark theme.

## Reporting a barrier

Open an issue at
https://github.com/YasserShkeir/django-smart-ratelimit/issues/new and say what
you were trying to do, what happened, and which browser or assistive technology
you use.
