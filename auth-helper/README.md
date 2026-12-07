# `oidc-token.py` — PKCE OIDC token helper

Prints a valid OIDC access token to stdout, doing whatever it takes to get one:
serves from a local cache when it can, refreshes silently when it must, prompts
the user through a browser sign-in when it has to.

Codex CLI's `[auth].command` and Claude Code's `apiKeyHelper` both accept a
command that prints a token to stdout, so this script drops in as either.

**No shared secrets on the device.** PKCE means the only IdP-side artifact
you distribute is a public `client_id`. Cached refresh tokens are bound to
the individual signed-in user and are revocable by an IdP admin at any time.

**Standard library only.** No `pip install` step. Python 3.9+.

## Prerequisites

You need a Native App / Public Client registered with your IdP:

- **Redirect URI:** `http://localhost:8400/callback` (change the port via env
  var if 8400 is taken — but the redirect URI you register in the IdP has to
  match exactly).
- **Grant type:** Authorization Code with PKCE.
- **Client authentication:** none / public.
- **Refresh tokens:** enabled (so the user only sees the browser once per
  refresh-token lifetime, typically 30–90 days).

The bundled `cloudformation/cognito-minimal.yaml` deploys a Cognito user pool
+ PKCE app client that's already correctly configured. If you're bringing
your own IdP (Okta, Entra ID, Auth0, or another OIDC provider), register a
Native App / Public Client following your IdP's own docs — the four
requirements listed above are what to configure regardless of provider.

## Configuration

Set two required environment variables. Everything else has sane defaults.

| Variable | Required | Default | Purpose |
| :--- | :---: | :--- | :--- |
| `AGENTCORE_OIDC_DISCOVERY_URL` | ✅ | — | Your IdP's `.well-known/openid-configuration` URL |
| `AGENTCORE_OIDC_CLIENT_ID` | ✅ | — | Public client_id from your IdP app registration |
| `AGENTCORE_OIDC_SCOPES` |   | `openid profile email` | Space-separated OAuth scopes to request |
| `AGENTCORE_OIDC_CALLBACK_PORT` |   | `8400` | Localhost port for the OAuth callback listener |
| `AGENTCORE_OIDC_CACHE_PATH` |   | `~/.config/agentcore-gateway/tokens.json` | Where to cache the access + refresh tokens (mode 0600) |
| `AGENTCORE_OIDC_DEBUG` |   | unset | Set to `1` for verbose stderr logging |

## Wiring into Codex CLI

In `~/.codex/config.toml`:

```toml
model = "openai.gpt-5.4"
model_provider = "agentcore-gateway"

[model_providers.agentcore-gateway]
name     = "AgentCore Gateway"
base_url = "https://<gateway-id>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/inference/v1"
wire_api = "responses"

[model_providers.agentcore-gateway.auth]
command             = "/path/to/oidc-token.py"
refresh_interval_ms = 300000
```

The env vars need to be visible to `codex` when it invokes the command. Set
them in your shell profile (`~/.bashrc`, `~/.zshrc`) or in whatever launches
your `codex` sessions.

## Wiring into Claude Code

In `~/.claude/settings.json`:

```json
{
  "apiKeyHelper": "/path/to/oidc-token.py",
  "env": {
    "ANTHROPIC_BASE_URL": "https://<gateway-id>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/inference",
    "ANTHROPIC_MODEL": "anthropic.claude-opus-4-8",
    "ANTHROPIC_SMALL_FAST_MODEL": "anthropic.claude-haiku-4-5",
    "ANTHROPIC_CUSTOM_HEADERS": "anthropic-version: bedrock-2023-05-31",
    "ANTHROPIC_BETAS": ""
  }
}
```

Note the base URL ends at `/inference`, NOT `/inference/v1` — Claude Code
appends `/v1/messages` itself.

## First run

The first time you run `codex` (or `claude`), a browser tab opens with your
IdP's sign-in page. Complete sign-in (SSO, MFA, whatever your IdP requires),
the tab shows "Sign-in complete", and your CLI proceeds. Tokens are cached;
future invocations reuse them silently until the refresh token itself
expires (30–90 days).

## Behavior in detail

Each invocation the script:

1. Reads the token cache. If the access token is still valid (with 60s clock-skew
   buffer), prints it and exits — fast path, no network.
2. If the access token is expired but there's a refresh token: calls the IdP's
   token endpoint with `grant_type=refresh_token`. On success, updates the cache
   (including any rotated refresh token) and prints the new access token.
3. If there's no cache or the refresh fails: runs a full PKCE Authorization Code
   flow — binds a one-shot HTTP server on `127.0.0.1:<port>`, opens the browser
   to the authorize URL, receives the callback, exchanges the code for tokens,
   caches, and prints.

Failure modes are surfaced on stderr with actionable messages:
- IdP unreachable / discovery URL wrong → exits 1 with a URL error
- Redirect URI port already in use → exits 1 with instructions to pick a new port
- User closes the browser or waits > 5 min → exits 1 with a timeout message
- IdP returns an error response → the IdP's `error_description` is surfaced verbatim

Set `AGENTCORE_OIDC_DEBUG=1` for verbose stderr logs (never logs the tokens themselves).

## Manual testing

```bash
export AGENTCORE_OIDC_DISCOVERY_URL="https://cognito-idp.us-east-1.amazonaws.com/<POOL_ID>/.well-known/openid-configuration"
export AGENTCORE_OIDC_CLIENT_ID="<your-app-client-id>"
export AGENTCORE_OIDC_DEBUG=1

# First run: opens browser, caches tokens, prints the access_token to stdout.
python3 auth-helper/oidc-token.py | head -c 40; echo "..."

# Second run: uses cache, no browser, prints immediately.
python3 auth-helper/oidc-token.py | head -c 40; echo "..."

# Force a refresh path: delete the cached access_token expiry.
python3 -c "
import json, pathlib
p = pathlib.Path.home() / '.config/agentcore-gateway/tokens.json'
d = json.loads(p.read_text())
d['expires_at'] = 0
p.write_text(json.dumps(d))
"
python3 auth-helper/oidc-token.py | head -c 40; echo "..."  # silent refresh, then print
```

## Security notes

- The refresh token is written with mode **0600** (owner read/write only) and
  never written to stderr or log destinations. Even with `AGENTCORE_OIDC_DEBUG=1`,
  token values are never printed.
- The `state` parameter is 24 random bytes (URL-safe base64), verified with
  `secrets.compare_digest` on callback — prevents CSRF and log-correlation attacks.
- The callback listener binds to `127.0.0.1` only, never `0.0.0.0`.
- The listener is single-request. It stops accepting connections after the first
  valid callback.
- PKCE always uses `S256` — plaintext code challenges are never sent.

## Why not use `aws-oidc-auth`?

That helper (from `sample-openai-on-aws`) produces AWS IAM temporary credentials
via `sts:AssumeRoleWithWebIdentity`. Its output shape is wrong for our use case
— AgentCore Gateway with a `CUSTOM_JWT` authorizer wants the raw OIDC bearer
token, not AWS credentials. Different purpose, different output.
