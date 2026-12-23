# TriForce Dev MCP migration

| Connector | URL | Identity |
|---|---|---|
| AILinuX Workspace MCP | https://api.ailinux.me/v1/mcp | Guest, Helper pairing or existing restricted workspace client |
| TriForce Dev MCP | https://api.ailinux.me/v1/mcp/triforce | Browser sign-in and explicit full-access consent |

**Every WordPress administrator on ailinux.me with manage_options can delegate full Dev access, including shell and remote administration.** Review administrator accounts and enforce MFA before rollout. A separate contributor role is documented in `docs/TRIFORCE_CONTRIBUTOR.md`. WordPress owns authentication. The MU plugin issues a one-time proof and a separate opaque status handle. TriForce checks the role on every Dev request and token exchange. Losing the role or the transient blocks subsequent requests. A previously started operation can continue. WordPress status handles expire after 90 days at the latest and can disappear earlier on cache eviction.

Google sign-in requires a signed, verified admin@ailinux.me identity and a matching subject. Set TRIFORCE_GOOGLE_SUB to pin the subject explicitly or use the existing google_sub in config/users.json. Without a binding only a hosted ailinux.me Google Workspace account qualifies. Check the client ID in GOOGLE_CLIENT_ID and authorize the JavaScript origin https://api.ailinux.me in Google Identity Services. No Google password or client secret is needed.

## Rollout

1. Preserve the running Git revision, WP plugin directory and service configuration in restricted backup storage. Keep an independent administrative session for rollback. Inventory all legacy Basic clients, scheduled jobs and old service tokens.
2. Install docker/wordpress/html/wp-content/mu-plugins/triforce-owner.php on ailinux.me. Allow WordPress admin-post and the three POST-only REST endpoints under /wp-json/triforce/v1/. Disable caching and body logging for these and OAuth routes. Keep TLS and Origin headers intact. Rate-limit sign-in, registration and token routes at the edge.
3. Deploy the backend including app/routes/triforce.html. Route authorization and Dev traffic to one host. Workers share ~/.local/state/triforce-dev-oauth/owner.sqlite3 under the service account. Keep the directory private (0700) and persistent. Independent hosts cannot share these grants. Avoid network filesystems for SQLite.
4. Configure the connector as a public OAuth client using registration, PKCE S256 and scope mcp. Only exact HTTPS callbacks are allowed. MCP_OAUTH_REDIRECT_URIS replaces defaults if configured. Default callbacks cover ChatGPT, Claude and Meta. A raw loopback URL, an arbitrary client ID or a client requiring a static secret will not work. The setup scripts configure the URL only. Validate client callback support before switching any CLI.
5. Check browser HTML, anonymous POST 401 with resource metadata, registration, both sign-ins, deny, approve, initialize, tools/list, refresh and revoke with a real provider. Verify a non-admin is denied, role removal blocks the next call and Workspace cannot obtain shell. Retire old connector registrations and remove MCP_OAUTH_USER, MCP_OAUTH_PASS and MCP_BASIC_BASE64_KEY from live configuration and provisioners once migrated. Revoke legacy credentials separately where used by non-MCP services.
6. Roll back by restoring the prior backend revision, plugin state and restricted service configuration, then restarting the affected service. Reconnect legacy clients as needed. Quarantine the new grant store if rolling back for a security incident.

## Lifecycle

Dev POST is stateless and supports JSON and streamed replies. GET with HTML Accept serves the product page. OAuth discovery, registration, consent and revocation are protocol routes. Client-specific legacy transports and /v1/mcp/service are retired. Workspace transport aliases remain for Helper compatibility.

The authorization code is single-use for 60 seconds. Each grant issues a 15-minute bearer token and a rotating refresh token with a 90-day inactivity limit. Reuse of a spent refresh token invalidates that family. To disconnect, submit the refresh token to POST /revoke as a form field named token from the client. Never put tokens in URLs or support logs. The database stores hashes of OAuth credentials and the separate WordPress role-check handle. Protect it as sensitive state.

Run php tests/triforce-admin.php for the isolated WordPress contract and pytest tests/test_oauth_consent_pkce.py for the browser and MCP contract. Production validation additionally requires the real WP site, Google origin and connector callback.

## WordPress dashboard migration

Update the settings bridge and Nova frontend together with the MU plugin. The dashboard uses a separate 30-second proof bound to the exact method and body. Redemption requires the administrator role and manage_options. Only the listed AI provider keys are editable, one at a time. The dashboard returns key names and configured status only. Keep other settings in the existing TriStar administration interface. Ensure the WordPress PHP worker pool can handle a callback while the dashboard request waits. Test both dashboards before cutover.

Once both new logins and recovery have been tested, save the AILinuX settings to discard old mcp_user and mcp_pass options. Check wp-config and deployment configuration for retired NOVA_MCP_USER and NOVA_MCP_PASS definitions. Preserve unrelated secrets. The legacy names remain on the redaction list for imports. Changing a WordPress password does not rotate existing Dev grants. Revoke a grant separately if required.
