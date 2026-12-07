#!/usr/bin/env python3
"""PKCE OIDC token helper for AgentCore Gateway.

Prints a valid OIDC access token to stdout. Codex CLI's `[auth].command` and
Claude Code's `apiKeyHelper` both consume that shape directly.

Behavior on each invocation:
  1. Read cache. If access_token still valid, print and exit.
  2. Otherwise try to refresh. If refresh works, cache new tokens and print.
  3. Otherwise run full Authorization Code + PKCE against the IdP: open a
     browser, listen on localhost, exchange the code, cache, and print.

Requires: only the Python 3.9+ standard library.

Configuration via environment variables:
  AGENTCORE_OIDC_DISCOVERY_URL   (required)  Your IdP's /.well-known/openid-configuration URL.
  AGENTCORE_OIDC_CLIENT_ID       (required)  Public client_id — PKCE, no secret needed.
  AGENTCORE_OIDC_SCOPES          (optional)  Space-separated scopes. Default: "openid profile email".
  AGENTCORE_OIDC_CALLBACK_PORT   (optional)  Localhost port for the OAuth callback. Default: 8400.
                                             Must match the redirect_uri registered with your IdP:
                                             http://localhost:<PORT>/callback
  AGENTCORE_OIDC_CACHE_PATH      (optional)  Where to store cached tokens.
                                             Default: ~/.config/agentcore-gateway/tokens.json
                                             File is written with mode 0600.

Debugging: set AGENTCORE_OIDC_DEBUG=1 to enable verbose stderr logging.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

# Skew buffer: consider a token expired if it will expire within N seconds. Protects
# against clock skew between our machine and the IdP, and gives the caller a bit of
# headroom before their long-running request would otherwise 401 mid-flight.
EXPIRY_SKEW_SECONDS = 60

# Fail the PKCE flow if the user hasn't completed the browser step in this long.
BROWSER_TIMEOUT_SECONDS = 300


def _debug(msg: str) -> None:
    if os.environ.get("AGENTCORE_OIDC_DEBUG"):
        print(f"[oidc-token] {msg}", file=sys.stderr, flush=True)


def _die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


@dataclass
class Endpoints:
    authorization_endpoint: str
    token_endpoint: str


def _require_https(url: str, context: str) -> None:
    """Refuse anything except https://. Otherwise urlopen would follow file://,
    ftp://, or a custom scheme — and we're about to POST secrets to whatever URL
    this is. Bandit B310 covers this class of issue."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        _die(f"{context} must be an https URL (got scheme={parsed.scheme!r}): {url}")


def _fetch_discovery(url: str) -> Endpoints:
    _require_https(url, "AGENTCORE_OIDC_DISCOVERY_URL")
    _debug(f"discovering endpoints from {url}")
    try:
        # nosemgrep: dynamic-urllib-use-detected — scheme forced to https by _require_https above
        with urllib.request.urlopen(url, timeout=10) as resp:  # nosec B310 — scheme forced to https above
            body = json.loads(resp.read())
    except urllib.error.URLError as e:
        _die(f"could not fetch OIDC discovery document: {e}")
    except json.JSONDecodeError as e:
        _die(f"OIDC discovery document is not valid JSON: {e}")

    for k in ("authorization_endpoint", "token_endpoint"):
        if k not in body:
            _die(f"OIDC discovery document missing required field: {k}")

    # Discovery is fetched over https, but the *contents* aren't a trusted
    # constraint — a malicious response could set these to file:// URLs. Guard.
    _require_https(body["authorization_endpoint"], "authorization_endpoint from discovery")
    _require_https(body["token_endpoint"], "token_endpoint from discovery")

    return Endpoints(
        authorization_endpoint=body["authorization_endpoint"],
        token_endpoint=body["token_endpoint"],
    )


def _cache_path() -> Path:
    default = Path.home() / ".config" / "agentcore-gateway" / "tokens.json"
    return Path(os.environ.get("AGENTCORE_OIDC_CACHE_PATH", default))


def _load_cache() -> Optional[dict]:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        _debug(f"cache read failed, ignoring: {e}")
        return None


def _save_cache(tokens: dict) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write atomically then chmod so the token is never briefly world-readable.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(tokens))
    tmp.chmod(0o600)
    tmp.replace(path)
    _debug(f"cached tokens to {path}")


def _access_token_still_valid(cache: dict) -> bool:
    exp = cache.get("expires_at")
    if not exp:
        return False
    return exp > int(time.time()) + EXPIRY_SKEW_SECONDS


def _pkce_pair() -> tuple[str, str]:
    """Return (verifier, S256 challenge). Verifier is 43-128 chars of URL-safe base64."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    return verifier, challenge


def _post_form(url: str, data: dict) -> dict:
    """POST application/x-www-form-urlencoded, return parsed JSON body."""
    _require_https(url, "token endpoint")
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        # nosemgrep: dynamic-urllib-use-detected — scheme forced to https by _require_https above
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310 — scheme forced to https above
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        # IdP returned a structured error — surface its message.
        err_body = e.read().decode(errors="replace")
        try:
            err = json.loads(err_body)
            _die(f"IdP token endpoint returned {e.code}: {err.get('error_description') or err.get('error') or err_body}")
        except json.JSONDecodeError:
            _die(f"IdP token endpoint returned {e.code}: {err_body}")
    except urllib.error.URLError as e:
        _die(f"could not reach IdP token endpoint: {e}")


def _refresh(endpoints: Endpoints, client_id: str, refresh_token: str) -> Optional[dict]:
    """Attempt to refresh using the cached refresh_token. Returns new cache dict or None."""
    _debug("attempting silent refresh")
    try:
        resp = _post_form(
            endpoints.token_endpoint,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
        )
    except SystemExit:
        # _die was called — refresh token likely expired. Fall through to full flow.
        _debug("refresh failed, will do full PKCE flow")
        return None

    # Some IdPs (Auth0, Cognito with rotation) rotate the refresh token on use.
    # Preserve the old one if the new response doesn't include one.
    return _build_cache_entry(resp, fallback_refresh=refresh_token)


def _build_cache_entry(resp: dict, fallback_refresh: Optional[str] = None) -> dict:
    now = int(time.time())
    expires_in = int(resp.get("expires_in", 3600))
    return {
        "access_token": resp["access_token"],
        "refresh_token": resp.get("refresh_token") or fallback_refresh,
        "expires_at": now + expires_in,
        "token_type": resp.get("token_type", "Bearer"),
    }


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """One-shot HTTP handler that captures the OAuth callback."""

    # Set by the outer flow before starting the server.
    expected_state: str = ""
    result: dict = {}  # {"code": ..., "error": ...}

    def do_GET(self) -> None:  # noqa: N802 (stdlib callback signature)
        parsed = urlparse(self.path)
        if parsed.path != "/callback":
            self.send_error(404)
            return

        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        _CallbackHandler.result = params

        # Constant-time state comparison — prevents CSRF and log correlation attacks.
        state_ok = secrets.compare_digest(
            params.get("state", ""), _CallbackHandler.expected_state
        )
        if not state_ok:
            _CallbackHandler.result = {"error": "state mismatch — possible CSRF"}
            self.send_response(400)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"State parameter mismatch. See helper stderr for details.")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if "error" in params:
            self.wfile.write(
                f"<html><body><h2>Sign-in failed</h2><pre>{params.get('error_description') or params['error']}</pre></body></html>".encode()
            )
        else:
            self.wfile.write(
                b"<html><body><h2>Sign-in complete</h2><p>You can close this tab.</p></body></html>"
            )

    def log_message(self, *args) -> None:  # noqa: D401,N802
        # Silence the default stderr access log unless debugging.
        if os.environ.get("AGENTCORE_OIDC_DEBUG"):
            super().log_message(*args)


def _run_pkce_flow(endpoints: Endpoints, client_id: str, scopes: str, port: int) -> dict:
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)

    redirect_uri = f"http://localhost:{port}/callback"
    auth_url = endpoints.authorization_endpoint + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })

    # Bind before opening the browser so a bind failure surfaces immediately.
    try:
        server = http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)
    except OSError as e:
        _die(
            f"could not bind to 127.0.0.1:{port} — {e}\n"
            f"       Another process may be using this port. Set AGENTCORE_OIDC_CALLBACK_PORT to a free port\n"
            f"       AND update your IdP's redirect_uri to match: http://localhost:<PORT>/callback"
        )

    _CallbackHandler.expected_state = state
    _CallbackHandler.result = {}

    # Print the URL first — webbrowser.open often returns True even on headless
    # (SSH without $DISPLAY, some CloudShell-ish environments), so users would
    # otherwise be stuck watching "Opening browser…" with no way to complete auth.
    # Print, then also try to auto-open the browser as a convenience.
    print(f"Sign in at:\n  {auth_url}\n(waiting for callback on {redirect_uri})",
          file=sys.stderr, flush=True)
    _debug(f"authorize URL: {auth_url}")
    try:
        webbrowser.open(auth_url, new=2)
    except Exception as e:
        _debug(f"webbrowser.open raised (ignored — user can still click the URL above): {e}")

    server.timeout = BROWSER_TIMEOUT_SECONDS
    deadline = time.monotonic() + BROWSER_TIMEOUT_SECONDS
    while not _CallbackHandler.result:
        if time.monotonic() > deadline:
            server.server_close()
            _die("timed out waiting for browser sign-in")
        server.handle_request()
    server.server_close()

    result = _CallbackHandler.result
    if "error" in result:
        _die(f"authorization failed: {result.get('error_description') or result['error']}")

    code = result.get("code")
    if not code:
        _die("authorization response missing 'code' parameter")

    _debug("exchanging code for tokens")
    resp = _post_form(
        endpoints.token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )

    return _build_cache_entry(resp)


def main() -> None:
    discovery_url = os.environ.get("AGENTCORE_OIDC_DISCOVERY_URL")
    client_id = os.environ.get("AGENTCORE_OIDC_CLIENT_ID")
    if not discovery_url or not client_id:
        _die(
            "AGENTCORE_OIDC_DISCOVERY_URL and AGENTCORE_OIDC_CLIENT_ID are required.\n"
            "       See auth-helper/README.md for the two-line setup."
        )

    scopes = os.environ.get("AGENTCORE_OIDC_SCOPES", "openid profile email")
    port = int(os.environ.get("AGENTCORE_OIDC_CALLBACK_PORT", "8400"))

    endpoints = _fetch_discovery(discovery_url)

    # 1. Cache hit + still valid → just print.
    cache = _load_cache()
    if cache and _access_token_still_valid(cache):
        _debug("using cached access token")
        print(cache["access_token"])
        return

    # 2. Cache has a refresh token → try silent refresh.
    if cache and cache.get("refresh_token"):
        refreshed = _refresh(endpoints, client_id, cache["refresh_token"])
        if refreshed:
            _save_cache(refreshed)
            _debug("refreshed silently")
            print(refreshed["access_token"])
            return

    # 3. Full PKCE flow.
    tokens = _run_pkce_flow(endpoints, client_id, scopes, port)
    _save_cache(tokens)
    print(tokens["access_token"])


if __name__ == "__main__":
    main()
