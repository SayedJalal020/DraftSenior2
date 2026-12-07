# Implementation report: IR-04, FR-03, IR-01, SN-02

The SRS is not in this repository, so each item was implemented against its
one-line description in the request. None has been checked against the SRS
acceptance criteria.

## Modified files

| File | Change |
|---|---|
| `app.py` | `request_id()`, `api_error()` / `error_body()`, a handler for Flask's own errors, strict `/chat` and `/feedback` validation, request ID in log lines |
| `odin/proxy.php` | Creates and forwards `X-Request-ID`; its own JSON errors use the standard shape |
| `openapi.json` (new) | OpenAPI 3.0.3 description of all 40 route/method pairs |
| `tests/test_app.py` | 3 tests that expected the old lenient `/chat` removed; 11 tests added |
| `README.md`, `odin/README.md` | Error shape, request IDs, `/chat` limits, test count |

No dependencies added. `csubot.js` and the HTML pages are unchanged.

## Requirements

**IR-04, standard error responses.** Every JSON error is now
`{"error", "code", "status", "request_id"}`. `error` is still a plain string,
which is what `csubot.js` reads. This covers the app's own checks (400, 401,
403, 413, 429, 503), errors Flask raises itself (404, 405, 413, 500), failure
lines inside a `/chat` stream, and the Odin proxy's own errors. Browser page
requests keep their HTML error pages and redirects.

**FR-03, strict request validation.** `/chat` used to repair bad input: it
dropped `system` messages, turned unknown roles into `user`, skipped non-object
items, and cut long text and long histories. It now refuses the whole request:

| Input | Response |
|---|---|
| Not JSON, not an object, `messages` missing, not a list, or empty | 400 `invalid_request` |
| An item that is not an object, or `content` that is not a string | 400 `invalid_message` |
| `role` missing or anything other than `user` / `assistant` | 400 `invalid_role` |
| A `user` message over 2000 characters, or an `assistant` message over 16000 | 413 `message_too_long` |
| More than 100 messages | 413 `too_many_messages` |

`/feedback` now also refuses a non-string or over-length `question` / `answer`.

**IR-01, OpenAPI documentation.** `openapi.json` documents every route with its
parameters, bodies, responses, the error schema, and the session and CSRF rules.
A test compares it with the app's route table in both directions and checks its
limits against the constants in `app.py`, so it fails if the two drift apart.

**SN-02, request identifiers.** There were none anywhere in the code, so this
was built, not just verified. Every response now carries `X-Request-ID`. The
same value is in each error body and in each Flask log line
(`WARNING [<id>] in app: ...`). Odin creates the ID and HPC1 keeps it, so one
value names a request on both servers.

## Test results (local, macOS, Python 3.9.6, Flask 3.0.3, PHP 8.6.0, Node 26.7)

| Command | Result |
|---|---|
| `python -m unittest discover -s tests` before any change | 128 passed |
| Same, after the changes (includes the suite re-run under `CSUBOT_PREFIX=/ab-sayed`) | 136 passed |
| `node tests/test_csubot_js.mjs` | 22 of 22 passed |
| `php -l odin/proxy.php` | No syntax errors |
| `finetune/data/eval_retrieval.py` | hit@3 100/100, top-1 99/100 (unchanged) |

`proxy.php` has no automated tests. It was checked by hand with PHP's built-in
server in front of a local Flask instance: the ID in Odin's response header
matched the `request_id` in Flask's error body, a browser-sent `X-Request-ID`
was replaced, only one such header was returned, and the signed-out `/chat`,
oversized-body, and Flask-down cases returned the standard shape.

## Remaining limitations

- **Not run on Odin or HPC1.** The proxy was exercised under PHP's built-in
  server, not Apache. NGINX on HPC1 is assumed to pass `X-Request-ID` through,
  which is its default; that was not confirmed.
- **Assistant messages have a 16000-character limit, not 2000.** The chat page
  sends CSUBot's earlier answers back as history, and an answer can exceed 2000
  characters, so a 2000 limit would break follow-up questions. An accepted
  earlier answer is still cut to 2000 characters before it reaches the model,
  as before.
- **Clients that relied on the old leniency will now get 400 or 413.** The chat
  page and `finetune/data/test_csubot.py` send only valid input.
- **Request IDs are only in application log lines** (warnings and errors).
  `run_hpc.sh` does not turn on a gunicorn access log, so there is no log line
  per successful request. The chat page does not show the ID to the user.
- **Who may set the ID.** Flask keeps a well-formed `X-Request-ID` from any
  trusted proxy address. On HPC1 every request arrives from NGINX on loopback,
  so a campus visitor who goes to `hpc1.csub.edu` directly can choose their own
  ID. The format is restricted to 8-64 letters, digits, `.`, `_`, `-`.
- **`openapi.json` is a file in the repository, not a served route**, and was
  not run through an external OpenAPI validator (none is installed).
- **Existing issue seen during the proxy check, not changed:** on PHP 8.5 or
  newer with `display_errors` on, the existing `curl_close()` calls in
  `proxy.php` print a deprecation notice into the response body. Check the PHP
  version and `display_errors` setting on Odin.
