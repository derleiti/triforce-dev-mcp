# TriForce contributor role

The Dev MCP endpoint `/v1/mcp/triforce` keeps the existing owner path: WordPress administrators with `manage_options`, or the configured Google owner, still receive full access after consent.

A second role, `contributor`, is granted only when a WordPress user has the dedicated capability `triforce_contributor`. Ordinary editors do not receive this capability automatically. Administrators stay on the owner path even if the capability is also present.

## Grant and revoke

On the WordPress host, assign or remove the capability for one user. Do not add it to the editor role.

```bash
wp user add-cap USERNAME triforce_contributor
wp user remove-cap USERNAME triforce_contributor
```

The capability is re-checked on every Dev request and token refresh, with the existing positive 30-second cache. Removing it blocks further contributor calls within that window. Promoting a contributor to administrator does not upgrade an existing grant; the user must sign in again to receive owner access.

## Project roots

Contributor file, code and git reads are denied until roots are configured:

```bash
TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS=/home/zombie/workspace/triforce:/home/zombie/workspace/ai-coder
```

Paths are resolved with symlinks and `..`. User paths are normalized and checked against the configured roots before `Path()` is constructed; a later resolve still rejects symlink escapes. Secret files such as `.env`, `wp-config.php`, keys, credential stores and `.git` internals stay blocked even inside an allowed root. Search, tree, grep, status, diff and log apply that same policy to every path, including renames.

Contributor file, code, tree and search reads return only content that is committed in the git repository for that path. Untracked and ignored files are invisible to `code_read`, `file_read` (including list/find/size), tree, search/grep and git status. A configured root without a git repository is denied. If the root is a subdirectory of a repository, tracking is decided by that repository. If the root contains several repositories, each file is checked against its own repository, including nested repositories and submodules. Linked worktrees are accepted when their `.git` file resolves to a repository. A tracked path is refused when the working tree has replaced it with a symlink or a directory.

Content reads return the committed `HEAD` blob, not uncommitted working-tree edits. That is the safer default: a local edit can put a secret into a tracked file before anyone commits it. `git diff` still shows working-tree changes, but only for paths that remain tracked regular files and pass the name policy. Untracked and ignored files stay out of status and diff.

The name policy `contributor_path_blocked` remains a second layer on every contributor read path. The shared owner/guest denylist is unchanged. The contributor policy is case-insensitive and also blocks:

- backup and editor copies such as `wp-config.php.bak`, `wp-config.php~`, `wp-config.php.old`, `#wp-config.php#` and `wp-config-backup.php`
- generic credential configs named `config.php`, `configuration.php`, `settings.php`, `database.php` and `db.php`, including their backup copies
- env copies such as `env.txt`, and every `*.env` or `*.env.*` name except `.env.example`, `.env.sample`, `.env.template` and the same suffixes on another basename, for example `triforce.env.example`
- `wpconfig.php` as well as `wp-config.php`
- database files and dumps such as `db.sql`, `dump.sql`, `*.sql.gz` and `*.sqlite`
- backup directories such as `backup`, `backups` and `backup-db`

`.env.example`, `wp-config-sample.php`, ordinary source files, `schema.sql` and SQL files under `migrations/` stay readable. Blocking every file named `config.php` is deliberate: a live WordPress or PHP tree inside an allowed root often stores database credentials there, and a contributor should not receive that file. The cost is that a non-secret `config.php` is also hidden from contributors.

Contributor `git diff` compares against `HEAD`, including staged changes, and follows rename pairs from `git status`. If either side of a still-visible rename matches the policy, both sides stay hidden. Name checks cannot see a secret that was committed under an unrelated filename such as `notes.txt`, and they do not inspect archive or dump contents. Untracked secrets are hidden by the git-tracking rule even when the name policy would miss them.

## Allowed contributor tools

`wp_list_posts`, `wp_list_drafts`, `wp_create_draft`, `wp_create_page`, `wp_update_post`, `code_read`, `code_tree`, `code_search`, `code_grep`, `file_read`, `file_tree`, `git` (status, diff, log, branch listing), `search`, `crawl`, `chat`, `models`, `current_time`.

`wp_create_page` always creates a draft. `wp_update_post` can change only draft or pending posts/pages and cannot publish them. `wp_publish_post` and `wp_delete_post` are denied. Crawl uses the existing SSRF checks and cannot open private networks for contributors. Contributor search and grep run in a subprocess with a time limit, file/byte budgets and a query-length cap, so a catastrophic regular expression cannot stall the API event loop. Git calls disable pagers, fsmonitor, hooks, external diff and textconv.

## Deployment order

1. Deploy the TriForce backend first. Old WordPress plugins omit `role`; a successful admin check still means owner, so existing owner grants keep working.
2. Then install the updated `triforce-owner.php` MU plugin. Until that plugin is live, only administrators can sign in.
3. Configure `TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS` before giving a collaborator the capability.
4. Do not install the new plugin in front of an old backend: the old backend treats every successful Dev login as full access.

## Rollback

1. Remove `triforce_contributor` from collaborator accounts, or restore the previous MU plugin first so new contributor logins stop.
2. Restore the previous backend revision and restart the service.
3. Existing owner grants without a stored role continue to work on the old backend. Contributor grants become unusable once the plugin no longer issues or confirms the capability.
