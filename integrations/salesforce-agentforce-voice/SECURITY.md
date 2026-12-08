# Security

## Design

- **Secrets stay on the host.** The RS256 private key (`keys/`) and `.env` are git-ignored and excluded from
  the Docker image; mount the key read-only at run time. Only the public certificate goes to Salesforce.
- **Short-lived credentials.** A new JWT (default 180 s) is minted for every Salesforce connection.
- **Inbound access.** The Exotel Voicebot URL carries no credentials. Restrict it with
  `ALLOWED_EXOTEL_ACCOUNT_SIDS` (checked before the WebSocket upgrade and again on `start`) and an account
  in the URL path. Serve only over TLS.
- **Admin endpoints** (`/metrics`, `/calls`, `/outcome`, `/dashboard`) require `ADMIN_TOKEN` (constant-time
  compare). `/health`, `/ready`, `/passthru` and `/sip-connect` are open by design (Exotel and load
  balancers call them) and return no caller data.
- **Untrusted input.** Frames from either side are parsed defensively; malformed frames are dropped and
  counted. Peer-supplied ids are sanitised before they reach logs, file paths or Redis keys; metric labels
  are bounded. Caller numbers are masked in logs by default (`LOG_MASK_NUMBERS`).
- **Container** runs as a non-root user.

## Scans (run before each release)

Run them yourself with `uvx bandit -q -r . -x ./.venv`, `uvx pip-audit -r requirements.txt`, `gitleaks dir .`.

| Tool | Scope | Result at release |
|---|---|---|
| bandit | Python static analysis | 0 issues (bind-all on the server and fixed-argument test subprocesses are annotated) |
| semgrep `p/python`, `p/secrets` | 188 rules | 0 findings |
| pip-audit | Pinned dependencies | 0 known vulnerabilities (PyJWT upgraded 2.10.1 → 2.15.0) |
| gitleaks | Repository | 0 leaks in tracked files |

## Reporting a vulnerability

Do not open a public issue. Email the maintainers listed in the repository with steps to reproduce.
