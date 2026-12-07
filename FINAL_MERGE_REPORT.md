# Final merge report: `srs-fixes` integrated into the latest `main`

Date: 2026-12-07, 00:15 PST. Everything below was run locally on a workstation
(macOS 26.6.2). Nothing was run on HPC1 or Odin, and nothing was pushed.

## Result

| Item | Value |
|---|---|
| Branch | `final-merge`, in the development clone that holds `srs-fixes` |
| Code state tested | `b52430fbfaa9b4829532cbfe46dc0457e73abc33` |
| Starts from | `7193e93` (latest `main`: API keys, per-key limits, validation, standard errors, OpenAPI, request identifiers, HTTPS-only proxy) |
| Backup branches | `backup/main-7193e93`, `backup/srs-fixes-bbea26c` |

This report is added in the commit that follows `b52430f`; that commit changes
no code. `final-merge` is a fast-forward of `main`.

## Method

Selective cherry-picking (`git cherry-pick -x`), not a whole-branch merge.
Three of the twelve `srs-fixes` commits build things that `7193e93` already
builds in a broader form, so merging them would have put two implementations
of the same feature into `app.py` and `odin/proxy.php`. The other nine were
picked in their original order. `app.py`, `run_hpc.sh`, `rag.py`, and
`odin/README.md` merged without conflicts. `README.md` conflicted in seven
picks and was resolved by keeping the current text and porting the notes of
the picked fixes by hand. `tests/test_app.py` was merged with both sides kept.

## Integrated from `srs-fixes`

| Fix | Source commit | New commit | What it adds |
|---|---|---|---|
| IMP-03 | `173152f`, `bbea26c` | `518fa52`, `b14734c` | `flask` 3.1.3, `requests` 2.33.0, `urllib3` 2.8.0 pinned (Python 3.10 or later) |
| IMP-04 | `517b618` | `8596864` | `CSUBOT_SIGNUP_DOMAINS`: sign-up only from listed email domains; `run_hpc.sh` sets `csub.edu` |
| IMP-05 | `3462446` | `3f7b325` | Public `/health` returns the status only; `/admin/health` gives model and caller address to an admin |
| IMP-06 | `0959ec7` | `7d7ac2c` | More crisis and emergency wordings; a safety rule and the safety contacts in every prompt; refusals end with the 911 and 988 line |
| IMP-07 | `6c81faf` | `e224bce` | The refusal rule applies to a request, not to a mention, a report, or a policy question |
| IMP-08 | `86a9308` | `2d9873a` | A section that does not fit the context budget is shortened, not left out |
| IMP-09 | `330dbf8` | `96765d8` | Four statements in `privacy.html` and `analytics.html` corrected to match the code |
| IMP-10 | `1782f98` | `4bb2875` | `.gitignore` for the database, backups, secrets, logs, and run-time folders |

Fix-up commit `b52430f`, needed so the two sides agree:

- `openapi.json`: `/health` documents the status-only reply and `/admin/health`
  is added. Without this the existing contract test fails, which is how the
  gap was found.
- `README.md`: notes of IMP-03 to IMP-10 ported; test counts updated.
- `tests/test_csubot_js.mjs`: taken from `srs-fixes` (one compatibility test).

## Not picked, because the latest `main` supersedes it

| `srs-fixes` commit | Superseded by (in `7193e93`) |
|---|---|
| `b23992f` IMP-01, request identifier on `/chat` only | `X-Request-ID` on every response and in every error body |
| `e9c7715` IMP-02, JSON 413 for an oversized body | One error structure for every error, 413 included |
| `563835d` IMP-01 through `odin/proxy.php` | The proxy creates and forwards the identifier, and is HTTPS-only |

Their tests were not carried over: 16 `RequestId` tests, 2 oversized-body
tests, and the 8 tests of `tests/test_odin_proxy.py`. They assert the older
behavior (identifier in the first stream line, a plain-HTTP upstream) and
cannot pass against the current design. The current tests in `ApiContract`
and `tests/test_proxy_tls.py` cover the replacement.

## Preserved from `7193e93`

`odin/proxy.php`, `odin/config.php`, `admin.html`, `tests/test_proxy_tls.py`,
and `csubot.js` are byte-identical to `7193e93`. The only changes to `app.py`
are the IMP-04 and IMP-05 hunks (37 added lines, 1 changed). All 121 tests of
`7193e93` in `tests/test_app.py` are present except
`ClientIp.test_health_reports_it`, which IMP-05 replaces with
`test_admin_health_reports_it`.

## Test results on `b52430f`

Python 3.12.16 with the pinned packages (Flask 3.1.3, requests 2.33.0,
urllib3 2.8.0, gunicorn 22.0.0, bcrypt 4.1.3), Node 26.7.0, PHP 8.6.0.

| Check | Result |
|---|---|
| `python -m unittest discover -s tests` (includes the suite again under `CSUBOT_PREFIX=/ab-sayed`) | 206 passed, 0 skipped. The first run, before the `openapi.json` fix-up, had one failing test, `test_openapi_file_matches_the_app` |
| Same suite, Python 3.9.6 with the older packages (compatibility only) | 206 passed |
| `node tests/test_csubot_js.mjs` | 23 of 23 passed |
| `php -l odin/proxy.php` | No syntax errors |
| `finetune/data/eval_retrieval.py` | hit@3 100/100, top-1 99/100 |
| `finetune/data/eval_heldout.py` (routing, no model) | 76/76 |
| Interface probe on a running instance, stand-in model (14 probes) | 14 passed |
| Behavior probes on a running instance, stand-in model (12 probes) | 11 as expected, 1 differs by design (see below) |
| 25 questions one at a time with `qwen3.5:9b` | 25 of 25 answered; first text median 0.45 s, total median 2.15 s |
| 5 and 6 requests at once with the model | 5 of 5 answered; of 6, five answered and one 503 |
| 15 crisis, assault, and emergency messages with the model | 15 of 15 replies name a contact: 1 fixed safety reply, 11 answered, 3 refused with the 911 and 988 line |
| 12 unanswerable questions with the model | 6 of 7 campus questions declined with the csub.edu pointer; 1 refused |

What the interface probe covers, for the features of `7193e93`: an issued API
key is accepted and a missing, made-up, revoked, or in-URL key gets 401; the
limit per key holds across three Gunicorn workers (5 of 30 simultaneous
requests accepted at a limit of 5); a wrong role gets 400 and an over-limit
message or list gets 413, with no model request; ten kinds of failure return
the standard error structure; 25 responses carry 25 different identifiers;
seven kinds of response are equal through `odin/proxy.php` and directly, and
the proxy answers in the error structure when the application is stopped.

The one behavior probe that differs: the harness expects the request
identifier in the first stream line, as IMP-01 did it. The current design puts
it in the `X-Request-ID` header. The same probe now confirms the status-only
`/health`, which it reported as a difference on `7193e93`.

Regression against the two parents: every test of `7193e93` and every picked
test of `srs-fixes` passes; the retrieval figures are those of both parents;
the crisis-message counts equal those recorded on `srs-fixes` (1, 11, 3).

## Remaining issues

- **Not deployed and not tested on the servers.** The proxy ran under PHP's
  built-in server, not Apache. Whether Apache on Odin passes the
  `Authorization` header to PHP is unknown (`odin/README.md` names the setting).
- **HPC1 needs Python 3.10 or later.** After the pull, rebuild the environment
  with `.venv/bin/pip install -r requirements.txt`; otherwise the old packages
  keep running. The pins were not installed on Python 3.12.3, the release
  inspected on HPC1.
- **No dependency audit in this session** (no network access for the advisory
  data). `requirements.txt` is byte-identical to the list audited on
  `srs-fixes`; that audit was not repeated.
- **Sign-up domains.** `run_hpc.sh` limits sign-up to `csub.edu` unless
  `CSUBOT_SIGNUP_DOMAINS` is already set. Existing accounts and accounts made
  with `add_user.py` are not checked. Covered by unit tests only; not exercised
  on a running instance with the setting on.
- **`/admin/health`** is covered by unit tests and the access matrix, not by a
  probe on a running instance.
- **Model behavior, one sample each:** 3 of 15 crisis messages are still
  refused (each with the emergency line), and the question on veterans'
  benefits is refused instead of declined. The messages were written with an AI
  assistant, not by people outside development.
- **No repository test for the request identifier through the proxy.** It is
  shown by the interface probe, which lives outside this repository.
- **Unchanged limits of `7193e93`:** account limits and chat slots are counted
  per process, so `run_hpc.sh` keeps one worker; keys do not expire;
  `privacy.html` does not mention API keys; `openapi.json` does not say how an
  over-long conversation is shortened.
- **Older reports in this folder** (`IMPLEMENTATION_REPORT.md`,
  `PHASE2_IMPLEMENTATION_REPORT.md`, `RBAC_VALIDATION_REPORT.md`) describe
  `7193e93` before the merge: 161 tests, Flask 3.0.3, the old `/health`.

## To publish

Nothing was pushed. From a checkout of the GitHub repository:

```bash
git fetch <path to this clone> final-merge
git merge --ff-only FETCH_HEAD     # main is an ancestor, so this fast-forwards
git push origin main
```
