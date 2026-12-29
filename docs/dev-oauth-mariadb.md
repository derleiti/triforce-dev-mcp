# TriForce Dev OAuth on MariaDB

This is a staged migration. SQLite stays active until TF_OAUTH_BACKEND=mariadb
is configured for every worker. Never operate both stores concurrently.
WordPress owns sign-in, MFA, current roles and the ticket table. TriForce
uses the same MariaDB instance with its own database and account. A browser
with an existing WordPress session can reuse it. Consent, client binding,
PKCE, token families and revocation remain separate per authorization.
Separate browser cookie stores may require another login.

## Before the maintenance window

1. Rehearse on a copy. Securely back up and restore-test WordPress files,
   the database, service configuration, previous code, dependencies and the
   SQLite store. Preserve unrelated local changes. Keep backups off the web root.
2. Install requirements.txt in a staged environment. Configure a dedicated
   local socket directory accessible to both MariaDB and TriForce. The current
   Docker setup requires a planned socket mount. Keep port 3306 private.
3. Create database triforce_oauth. Run
   `python -m scripts.migrate_dev_oauth --print-schema` from the repo root
   and apply that DDL in the new database as a provisioner. Grant only SELECT,
   INSERT, UPDATE, DELETE on triforce_oauth.grants to a dedicated local user.
   Apply scripts/triforce_wp_tickets.sql to the WordPress database after
   checking the site prefix. The WordPress account needs CRUD on that table.
4. Set TF_OAUTH_SOCKET (absolute socket path), TF_OAUTH_DATABASE,
   TF_OAUTH_USER, TF_OAUTH_PASSWORD_FILE and TF_OAUTH_KEY_FILE. Store the
   password and a fresh Fernet.generate_key() value in separate private files
   outside Git, shared by all workers. Back up the key separately. Losing it
   requires new authorizations. Test socket access as the service user.

## Cutover and rollback

Use an independent console. Drain traffic and stop all OAuth writers.
Create a consistent SQLite backup using the SQLite backup API. With the
service credentials run `python -m scripts.migrate_dev_oauth /path/to/snapshot`.
It rejects nonempty destinations and verifies every active record before
commit. Deploy only the updated TriForce owner plugin and backend, activate
TF_OAUTH_BACKEND=mariadb, and start all workers behind maintenance mode.
Check discovery, login, consent, refresh, revocation and denial after role
removal using a test account. Confirm no secrets in logs. Resume traffic only
after success. Do not retry a failed cutover against a populated destination.

Before reopening, roll back to the saved code, configuration and original
SQLite snapshot if necessary. After accepting writes never restore stale
grants or revoked sessions. Drain again and reconcile or require fresh login.
Keep the new database for investigation. No automatic fallback occurs on
MariaDB connection failure.

New WordPress tickets have an absolute 90-day lifetime. Short-lived login
proofs still use transients. Legacy tickets rely on their original transient
until expiry or reauthorization. Missing tickets cannot be regenerated from a
refresh token. Remove the legacy lookup after the transition window.
Schedule batched daily cleanup in each database using the respective owner,
deleting rows where expires <= UNIX_TIMESTAMP() in batches of 1000 from
grants and the prefixed triforce_tickets table. Expiry is enforced on reads.

## Verification

Run the OAuth and contributor tests with TRIFORCE_CONTRIBUTOR_PROJECT_ROOTS
empty at process startup. Offline tests default to isolated SQLite.
For MariaDB use only a disposable socket with a tf_test schema and tf_test
user, the schema above, test-only secret files and TF_OAUTH_DISPOSABLE_TEST_SOCKET.
The fixture clears tf_test.grants between tests.

    python -m pytest tests/test_oauth_*.py tests/test_dev_mariadb.py tests/test_dev_contributor_role.py
    php tests/triforce-admin.php

For the optional PHP database test provision the WordPress table in the
disposable tf_test schema and set TF_WP_DISPOSABLE_SOCKET for a local,
network-disabled, ephemeral MariaDB with socket-only test root access.
PHP uses stub WordPress functions, including a simulated transient reset.
This is not a browser or production integration test.
