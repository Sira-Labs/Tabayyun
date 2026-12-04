"""The web edge's security headers (spec 015): `deploy/caddy/Caddyfile` must keep them."""

from __future__ import annotations

import re
from pathlib import Path

CADDYFILE = Path(__file__).resolve().parents[2] / "deploy" / "caddy" / "Caddyfile"

REQUIRED = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
CSP_DIRECTIVES = {
    "default-src": "'self'",
    "script-src": "'self'",
    "style-src": "'self'",
    "object-src": "'none'",
    "base-uri": "'none'",
    "frame-ancestors": "'none'",
}


# What the page of a share link is served with besides (spec 041): its URL holds the token.
SHARE_PAGE = {
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
    "Cache-Control": "no-store",
}


def block(opener: str) -> str:
    """The body of the one block of the Caddyfile that `opener` (e.g. `header {`) opens."""
    found = re.findall(
        rf"^\t{re.escape(opener)}\n(.*?)^\t\}}\s*$", CADDYFILE.read_text(), flags=re.MULTILINE | re.DOTALL
    )
    assert len(found) == 1, opener
    return str(found[0])


def pairs(body: str) -> list[tuple[str, str]]:
    """`Name "value"` lines of a header block."""
    return re.findall(r'^\s+([A-Z][A-Za-z-]+) "([^"]*)"\s*$', body, flags=re.MULTILINE)


def headers() -> dict[str, str]:
    """The headers of every page but a share link's: the site's `header` block without a
    matcher and the one for every path but `/share/*`."""
    found = pairs(block("header {")) + pairs(block("header @notshare {"))
    assert len(found) == len(dict(found)), "a header is set twice"
    return dict(found)


def test_required_headers_are_set():
    found = headers()
    for name, value in REQUIRED.items():
        assert found.get(name) == value, name


def test_csp_is_strict():
    csp = dict(
        (part.split(" ", 1) + [""])[:2]
        for part in (p.strip() for p in headers()["Content-Security-Policy"].split(";"))
    )
    for directive, value in CSP_DIRECTIVES.items():
        assert csp.get(directive) == value, directive
    assert all("'unsafe-inline'" not in v and "'unsafe-eval'" not in v for v in csp.values())


def test_permissions_policy_denies_device_access():
    policy = headers()["Permissions-Policy"]
    for feature in ("camera", "microphone", "geolocation", "payment", "usb"):
        assert f"{feature}=()" in policy


def test_the_share_page_is_not_referred_indexed_or_cached():
    """`/share/*` (spec 041): the three headers, for that path only. Its `Referrer-Policy`
    takes the place of the site's, which is set for every other path: two matchers that
    exclude each other, so the header is never sent twice and no order decides."""
    text = CADDYFILE.read_text()
    assert re.search(r"^\t@share path /share/\*\s*$", text, flags=re.MULTILINE)
    assert re.search(r"^\t@notshare not path /share/\*\s*$", text, flags=re.MULTILINE)
    share = pairs(block("header @share {"))
    assert dict(share) == SHARE_PAGE and len(share) == len(SHARE_PAGE)
    assert pairs(block("header @notshare {")) == [("Referrer-Policy", REQUIRED["Referrer-Policy"])]
    # Deferred, so that it replaces the api's own value on a proxied response (spec 015).
    assert re.search(r"^\s+defer\s*$", block("header @notshare {"), flags=re.MULTILINE)
    # The block without a matcher, which is on every response, sets none of the three.
    assert not set(SHARE_PAGE) & set(dict(pairs(block("header {"))))
    # Each matcher is defined once and used once.
    assert len(re.findall(r"@share\b", text)) == 2
    assert len(re.findall(r"@notshare\b", text)) == 2


def test_server_header_is_removed():
    assert re.search(r"^\s+-Server\s*$", CADDYFILE.read_text(), flags=re.MULTILINE)


def test_the_edge_sets_the_client_ip():
    """Per-IP rate limits key on `X-Real-IP`: the edge must overwrite a client's own value, and
    trust `X-Forwarded-For` only from the proxies named, reading it from the right."""
    text = CADDYFILE.read_text()
    trust = r"^\s+trusted_proxies static \{\$TABAYYUN_TRUSTED_PROXIES:private_ranges\}\s*$"
    assert re.search(r"^\s+header_up X-Real-IP \{client_ip\}\s*$", text, flags=re.MULTILINE)
    assert re.search(trust, text, flags=re.MULTILINE)
    assert re.search(r"^\s+trusted_proxies_strict\s*$", text, flags=re.MULTILINE)


def test_compose_trusts_no_proxy_by_default():
    """In the compose bundle Caddy faces the clients itself: a private-range client must not be able
    to name another address."""
    compose = (CADDYFILE.parents[1] / "compose.yaml").read_text()
    assert "TABAYYUN_TRUSTED_PROXIES: ${TABAYYUN_TRUSTED_PROXIES:-127.0.0.1/32}" in compose
