# Fast guarded Web releases

Full Web regression and browser syntax checks run in GitHub Actions. A successful push run of the exact approved main SHA is required before VPS stage. A PR-only success, pending/failed run, GitHub API failure or wrong SHA blocks deployment; no silent bypass or fallback to skipping checks.

Run the root-owned guarded helper with the exact current main SHA and `stage`. Stage already runs preflight, so a separate preflight is optional for diagnostics. No public Nginx changes or other service control.

The first release using this helper installs an immutable Python dependency runtime under `/srv/clipcutter-web/runtimes/<fingerprint>`. Later releases reuse it if requirements, host Python executable/version, architecture and OS identity are unchanged. The runtime is root-owned and non-writable by the service. Each release points to its runtime via .venv. Never delete a runtime referenced by any retained release; do not remove legacy release-local environments. Failed or unsafe runtimes block rather than being silently overwritten. A requirements/host identity change creates a new runtime. Host pip consistency and dependency imports are still checked; SQLite backup, exact remote-main verification, service restart, health identity, access checks and code rollback remain.

Existing VPS installations require a one-time reviewed replacement of `/usr/local/sbin/clipcutter-web-deploy` with the helper from the exact approved main SHA, preserving the old root-owned helper in the private backup directory. The helper continues to require byte-for-byte equality with the approved repository file. No automatic VPS update is performed by GitHub.
