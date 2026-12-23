# TriForce admin role

The Dev MCP endpoint `/v1/mcp/triforce` keeps the superadmin path: WordPress administrators with `manage_options`, or the configured Google owner, still receive full access after consent, including zombie-pc.

A second role, `admin`, is granted when a non-administrator WordPress user has `triforce_contributor` or the alias capability `triforce_admin`. Ordinary editors do not receive either capability automatically. WordPress administrators stay on the superadmin path even if a capability is also present. Legacy grants stored as `owner` or `contributor` still resolve to `superadmin` or `admin`.

## Grant and revoke

On the WordPress host, assign or remove the capability for one user. Do not add it to the editor role.

```bash
wp user add-cap USERNAME triforce_contributor
wp user add-cap USERNAME triforce_admin
wp user remove-cap USERNAME triforce_contributor
wp user remove-cap USERNAME triforce_admin
```

The capability is re-checked on every Dev request and token refresh, with the existing positive 30-second cache. Removing it blocks further admin calls within that window. Promoting an admin to administrator does not upgrade an existing grant; the user must sign in again to receive superadmin access.

## Project roots

Contributor file, code and git reads are denied until roots are configured:

```bash
TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS=/home/zombie/workspace/triforce:/home/zombie/workspace/ai-coder
```

Paths are resolved with symlinks and `..`. User paths are normalized and checked against the configured roots before `Path()` is constructed; a later resolve still rejects symlink escapes. Secret files such as `.env`, `wp-config.php`, keys, credential stores and `.git` internals stay blocked even inside an allowed root. Search, tree, grep, status, diff and log apply that same policy to every path, including renames.

A configured root without a git repository is denied. If the root is a subdirectory of a repository, tracking is decided by that repository. If the root contains several repositories, each file is checked against its own repository, including nested repositories and submodules. Linked worktrees are accepted when their `.git` file resolves to a repository. A tracked path is refused when the working tree has replaced it with a symlink or a directory.

Admin reads return the working tree of a tracked file, and of an untracked file that git does not ignore, so an edit can be read back. Ignored files stay hidden even when their name looks harmless. `git diff` shows working-tree changes only for paths that pass the name and path guard.

The name policy `contributor_path_blocked` remains a second layer on every contributor read path. The shared owner/guest denylist is unchanged. The contributor policy is case-insensitive and also blocks:

- backup and editor copies such as `wp-config.php.bak`, `wp-config.php~`, `wp-config.php.old`, `#wp-config.php#` and `wp-config-backup.php`
- generic credential configs named `config.php`, `configuration.php`, `settings.php`, `database.php` and `db.php`, including their backup copies
- env copies such as `env.txt`, and every `*.env` or `*.env.*` name except `.env.example`, `.env.sample`, `.env.template` and the same suffixes on another basename, for example `triforce.env.example`
- `wpconfig.php` as well as `wp-config.php`
- database files and dumps such as `db.sql`, `dump.sql`, `*.sql.gz` and `*.sqlite`
- backup directories such as `backup`, `backups` and `backup-db`

`.env.example`, `wp-config-sample.php`, ordinary source files, `schema.sql` and SQL files under `migrations/` stay readable. Blocking every file named `config.php` is deliberate: a live WordPress or PHP tree inside an allowed root often stores database credentials there, and a contributor should not receive that file. The cost is that a non-secret `config.php` is also hidden from contributors.

Admin `git diff` compares against `HEAD`, including staged changes, and follows rename pairs from `git status`. If either side of a still-visible rename matches the policy, both sides stay hidden. Name checks cannot see a secret that was committed under an unrelated filename such as `notes.txt`. Ignored files stay hidden even when the name policy would miss them.

## Allowed admin tools

WordPress `wp_*`, Flarum `flarum_*`, bug reports `bug_report*`, project files and git inside `TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS` (`file_read`, `file_tree`, `file_ops`, `file_edit`, `code_read`, `code_tree`, `code_search`, `code_grep`, `code_edit`, `directory_create`, `git` with status, diff, log, branch, add and commit), plus `search`, `crawl`, `browser_*`, `chat`, `models`, `current_time`, `status`, `memory_*`, `notify_*`, `log_viewer`, `workspace_*`, `mcp_analytics`, `feature_experience_store`, `future_labs_review`, `mercatai_*` except `mercatai_agent`, `group_chat_list`, `group_chat_read`, `group_chat_message`, `group_chat_create`, `cloudflare_dns_list`, `cloudflare_dns_get`, `mail_inbox`, `mail_read`, `mail_mark_seen`.

Blocked for admin: `remote_*`, `task_runner`, `flstudio`, every `aihelper_*` tool, agent and mesh dispatch tools, `shell`, `binary_exec`, host and container control, `vault_*`, `config_set`, `mail_send`, `cloudflare_dns_delete`, `ollama_pull`, `ollama_delete`, and any tool that is not on the allowlist.

Admin file access uses the working tree of tracked files and of untracked files that are not ignored. Ignored files, secret names, path traversal and symlink escapes stay blocked for reads and writes. `git log` returns the recent commit subjects even when a commit also touched a blocked path. `git diff` shows uncommitted changes only for paths that pass the same guard. Search lists git paths once per repository instead of starting git for every file. Crawl and admin browser navigation use the existing SSRF checks and cannot open private networks, including `10.10.0.2`. `log_viewer` redacts lines that name secret paths or credential markers.

## Deployment order

1. Deploy the TriForce backend first. Old WordPress plugins omit `role` or still return `owner`/`contributor`; a successful administrator check still means superadmin, so existing owner grants keep working.
2. Then install the updated `triforce-owner.php` MU plugin. Until that plugin is live, only administrators can sign in.
3. Configure `TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS` before giving a collaborator `triforce_contributor` or `triforce_admin`.
4. Do not install the new plugin in front of an old backend: the old backend treats every successful Dev login as full access.

## Rollback

1. Remove `triforce_contributor` from collaborator accounts, or restore the previous MU plugin first so new contributor logins stop.
2. Restore the previous backend revision and restart the service.
3. Existing owner grants without a stored role continue to work on the old backend. Contributor grants become unusable once the plugin no longer issues or confirms the capability.
