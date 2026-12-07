# Phase 2 implementation report: API keys and per-key rate limits

Everything below was run locally (macOS, Python 3.9.6, Flask 3.0.3, Gunicorn
22.0.0, PHP 8.6.0). Nothing has been run on Odin or HPC1, and no real model was
used: unit tests use the fake model, and the Gunicorn run pointed at a model
address with nothing listening. The SRS is not in this repository, so the work
follows the requirement descriptions in the request and has not been checked
against the SRS acceptance criteria.

## Requirements satisfied

| Requirement | How | Evidence |
|---|---|---|
| FR-16 / SN-03: programs reach `/chat` with an API key | `Authorization: Bearer <key>` is accepted on `POST /chat` with no cookie or CSRF token | `test_valid_key_answers_without_a_session_or_csrf_token` |
| Session sign-in is preserved | No key: the same session, CSRF, status, and role checks as before | `test_session_sign_in_is_unchanged`; the rest of the suite |
| Admins create and revoke keys | `POST /admin/api-keys/create` and `/revoke`, admin role and CSRF token required | `test_only_an_admin_with_the_csrf_token_manages_keys` |
| Secure random keys | `csubot_` + `secrets.token_urlsafe(32)` (256 random bits) | `test_admin_creates_a_key_shown_once_and_stored_only_as_a_hash` |
| Only hashes stored | `api_keys.key_hash` holds the SHA-256; the test searches the database files for the key | same test; Gunicorn run: 0 keys in a full database dump |
| Header only, never the URL | The key is read from `Authorization` and nowhere else | `test_missing_invalid_and_revoked_keys_get_401` (URL, body, `X-API-Key`, `Basic` all refused) |
| 401 in the standard shape for missing, invalid, or revoked keys | `invalid_api_key` for a wrong or revoked key, `unauthorized` for none | same test |
| Keys kept out of logs, pages, and public folders | Shown once in the response to the create request; not put in a URL, the session cookie, or a log line | `test_key_stays_out_of_the_log`; Gunicorn run: no key in the access log, error log, or PHP log |
| FR-05 / SN-04: a limit for each key | Each key has its own bucket in the existing `is_rate_limited()` | `test_each_key_has_its_own_limit` |
| Configurable | `CSUBOT_API_RATE_LIMIT` (default 60) per `CSUBOT_API_RATE_WINDOW` seconds (default 3600) | `test_limit_holds_across_worker_processes` sets both through the environment |
| 429 in the standard shape | `rate_limited` | `test_each_key_has_its_own_limit` |
| Works across Gunicorn workers | The per-key count is kept in SQLite and taken under a write lock | `test_limit_holds_across_worker_processes`; Gunicorn run below |
| Account limits preserved | Signed-in accounts still use the in-process limiter, unchanged | `test_each_key_has_its_own_limit`; existing `test_rate_limit*` |

## Files modified

| File | Change |
|---|---|
| `app.py` | `api_keys` and `rate_events` tables; `bearer_key()`, `current_api_key()`, `api_key_or_session`; `shared=True` mode of `is_rate_limited()`; two admin routes; `/chat` uses them |
| `admin.html` | "API keys" section: a create form and the list with Revoke buttons |
| `odin/proxy.php` | Passes `Authorization` to HPC1; a request with a Bearer key gets real HTTP status codes from `/chat` |
| `openapi.json` | Bearer scheme on `/chat`, `invalid_api_key`, the limits, the two admin routes |
| `tests/test_app.py` | `ApiKeys` class, 10 tests |
| `README.md`, `odin/README.md` | Usage, configuration, troubleshooting |

No new dependencies.

## Implementation summary

- **Sign-in order on `/chat`.** A valid key authenticates the request by itself.
  Otherwise the request goes through the unchanged session path. A wrong key
  never locks out a signed-in person, and never lifts the CSRF rule for them.
- **CSRF.** A request with a valid key skips the CSRF check, because a browser
  cannot be tricked into sending that header. Session requests are unchanged.
- **Scope of a key.** `/chat` only. It is refused on `/feedback`, every page,
  and every staff and admin route.
- **Creating a key.** The key is returned in the page that answers the create
  request and is not stored, so it cannot be shown again.
- **Revoking.** Sets `revoked_at`; the next request with that key gets 401.
- **Rate limit.** Same sliding window as the existing limiter. For keys the
  history is in SQLite, read and written inside one `BEGIN IMMEDIATE`
  transaction, so two workers cannot both count before either records.
- **Analytics.** A key's questions count in the daily totals but not as an
  active student.

## Actual test results

| Run | Result |
|---|---|
| `python -m unittest tests.test_app.ApiKeys` | 10 passed |
| `python -m unittest discover -s tests`, clean environment (includes the suite re-run under `CSUBOT_PREFIX=/ab-sayed`) | 161 passed, 0 skipped |
| `node tests/test_csubot_js.mjs` | 22 of 22 passed |

The 161 include tests added by later work in the same tree (access matrix,
proxy TLS).

Required cases and the tests that cover them:

| Case | Test |
|---|---|
| Valid key | `test_valid_key_answers_without_a_session_or_csrf_token` |
| Invalid key, missing key without a session, revoked key | `test_missing_invalid_and_revoked_keys_get_401` |
| Rate-limit enforcement, independent limits per key | `test_each_key_has_its_own_limit`, `test_limit_window_slides` |
| Enforcement across workers | `test_limit_holds_across_worker_processes` |
| Existing session sign-in | `test_session_sign_in_is_unchanged` |

`test_limit_holds_across_worker_processes` starts four separate processes on
one database, 10 attempts each, limit 6: 6 are allowed in total. Its control
runs the in-process limiter the same way and gets 24, which is what a
per-process counter would give.

**Manual run with real Gunicorn workers** (`--workers 3 --threads 8`,
`CSUBOT_API_RATE_LIMIT=5`, not part of the suite):

| Check | Result |
|---|---|
| 30 simultaneous requests with one key | 5 x 200, 25 x 429 |
| Which workers served them (access log) | three PIDs: 11, 9, and 10 requests |
| 30 simultaneous requests with a second key, straight after | 5 x 200, 25 x 429 |
| Exhausted key through `proxy.php` | HTTP 429, `rate_limited`, standard body |
| Wrong key through `proxy.php` | HTTP 401, `invalid_api_key`, standard body |
| No key and no session through `proxy.php` | HTTP 200 with a 401 error line (chat page behaviour, unchanged) |
| Revoked key | 401 |
| Wrong key, no key, key in the URL, straight to Gunicorn | 401, 401, 401 |

In that run the 200 responses carried a "could not connect to AI engine" line,
because no model was running. They show the limiter and sign-in, not answers.
`proxy.php` ran under PHP's built-in server, not Apache.

## Deployment instructions

Nothing is committed yet. After committing and pushing:

**HPC1**

1. `git pull` in `~/SeniorProject2`.
2. To change the allowance, `export CSUBOT_API_RATE_LIMIT=...` and
   `CSUBOT_API_RATE_WINDOW=...` before starting, or add them beside the other
   exports at the top of `run_hpc.sh`.
3. `./run_hpc.sh` inside tmux. The two new tables are created on start; there
   is no migration step.
4. Sign in as an admin, open `/admin`, create a key under **API keys**, and
   copy it then. It is not shown again.
5. Check it on HPC1:
   `curl -N https://hpc1.csub.edu/ab-sayed/chat -H "Authorization: Bearer <key>" -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'`

**Odin**

6. `git pull`, then
   `php -l odin/proxy.php && cp odin/proxy.php odin/config.php ~/public_html/csubot/`.
   `config.php` also changed (HTTPS-only upstream); see `odin/README.md`.
7. Repeat the `curl` against `https://cs.csub.edu/~ssayedmnasim/csubot/chat`.
   If a key that works on HPC1 gets 401 `unauthorized` here, Apache is not
   passing the `Authorization` header to PHP: add `CGIPassAuth On` to
   `~/public_html/csubot/.htaccess`.

## Remaining limitations

- **Not validated on Odin or HPC1.** Whether Odin's Apache passes the
  `Authorization` header to PHP is unknown; `.htaccess` is not in this
  repository.
- **No answer from a real model was tested** with a key.
- **Only per-key limits are shared across workers.** Account limits and the
  chat slot counter are still per process, so `run_hpc.sh` must keep
  `--workers 1`.
- **One allowance for all keys.** There is no per-key setting, and a change
  needs a restart.
- **Keys do not expire**, and there is no last-used time. Who created a key and
  when it was revoked are recorded; who revoked it is not.
- **Wrong-key attempts are not rate limited.** Each costs one indexed lookup;
  guessing a 256-bit key is not feasible.
- **Crisis and emergency messages bypass the limit**, as they do for accounts.
  They get fixed text and do not use the model.
- **If SQLite stays locked for over 5 seconds** the limiter raises and the
  request gets a 500. It does not fail open.
- **Keys are hashed with plain SHA-256**, without a salt or a slow hash. That
  is sound for long random keys and would not be for passwords.
