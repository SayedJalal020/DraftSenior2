# CSUBot

A web-based AI campus assistant built for California State University, Bakersfield (CSUB), powered by locally hosted open-source large language models via [Ollama](https://ollama.com/).

---

## Overview

CSUBot is a senior project developed at CSUB. It provides a university-hosted chat interface backed by open-source LLMs running on campus HPC hardware — no prompts, fonts, or analytics leave campus. Answers are grounded strictly in campus facts maintained by staff (`knowledge/*.md` and a live FAQ table), not in unverified model memory.

---

## Architecture

Flask and Ollama both run on `hpc1.csub.edu`. Off-campus visitors reach CSUBot through `cs.csub.edu` (Odin), where a lightweight PHP reverse proxy forwards requests to `hpc1`.

```
Browser (anywhere)
    │
    ▼
https://cs.csub.edu/~ssayedmnasim/csubot/    Apache + odin/proxy.php on Odin
    │
    ▼
https://hpc1.csub.edu/ab-sayed/              NGINX on HPC1 (campus network)
    │  location /ab-sayed { proxy_pass http://127.0.0.1:5000; proxy_buffering off; }
    ▼
gunicorn on HPC1  127.0.0.1:5000             app.py, CSUBOT_PREFIX=/ab-sayed
    │  rag.py selects matching knowledge sections + annotates dates
    ▼
Ollama on HPC1  127.0.0.1:11435              GPUs 1-3, qwen3.5:9b
```

On campus, `https://hpc1.csub.edu/ab-sayed/` also works directly. See `odin/README.md` for proxy deployment details.

| Layer      | Technology                                                    |
|------------|---------------------------------------------------------------|
| Frontend   | Plain HTML / CSS / JavaScript (Light & Dark mode, WCAG 2.1 AA) |
| Backend    | Python · Flask · Gunicorn (`gthread`)                         |
| Retrieval  | `rag.py`: IDF lexical search + synonym, Spanish & hybrid typo matching |
| Database   | SQLite in `WAL` mode (`csubot.db`)                            |
| LLM        | Ollama · Qwen3.5 9B (`qwen3.5:9b`)                            |
| Proxies    | PHP reverse proxy on Odin, NGINX on HPC1                      |

---

## Features

- **Streaming chat with cancellation** — token-by-token NDJSON streaming with an instant **Stop** button (`AbortController`) that frees the server generation slot immediately
- **Grounded campus RAG + sources** — every answer is built from `knowledge/*.md` and staff FAQs, with the exact section titles and last-updated dates shown underneath. Up to three sections go into the prompt in rank order within an 850-token budget; a section that does not fit whole in what is left is shortened to its heading and the lines that fit (the lines that match the question first) and labelled `shortened`, instead of being left out
- **Deterministic safety & integrity guardrails** — crisis, self-harm, depression, sexual assault/harassment, and emergency messages bypass rate/slot limits and return verified contacts from `knowledge/safety.md` (in English and Spanish) without calling the LLM or storing anything; academic-dishonesty and unethical requests are refused cleanly, but only when the message asks for the thing (a command such as "write my essay", or request words such as "how do I", "can you", "for me" next to it): a message that is also a safety message, a question about reporting, an accusation, a policy or what is allowed, a statement about what someone else is doing, and a student's own coursework ("how do I write my essay introduction") are not refused by the rule and go on to the safety reply or the model. A safety message worded in a way the fixed patterns do not catch reaches the model, so every prompt carries a `SAFETY` rule placed before the refusal rule (such a message is never refused or declined) and, as its last lines, a short `SAFETY CONTACTS` block read from the "Crisis support" list in `knowledge/safety.md` (988, 911 and University Police, the Counseling Center); the block is not counted against the 850-token budget for knowledge sections. Every refusal, fixed or from the model, ends with the line "In an emergency call 911. In a crisis call or text 988." The no-storage rule applies to messages the fixed patterns match, not to a safety message answered by the model
- **Hybrid typo rescue, Spanish & multi-turn follow-ups** — `< 1 ms` fuzzy matching fixes common 4+-letter misspellings, and any question with a word the knowledge base does not recognize has its spelling corrected by the model before it is looked up and answered, which also rescues heavy texting shorthand (preserving CSUB acronyms like `GWAR`, `CAEN`, `CECE`, `FAFSA`, `myCSUB`); Spanish queries retrieve English facts and answer in Spanish; 3+ turn follow-ups retain earlier topic context
- **Pre-computed calendar annotations** — every full, compound, and cross-month date in retrieved context is annotated with `(passed)` or its weekday and day distance so the LLM never does calendar arithmetic
- **Staff feedback privacy** — common identifiers are removed and a campus model rewrites unanswered questions before any question text enters SQLite. Ratings initially record only the vote and day. A successful rewrite adds the general topic and scrubbed answer to negative feedback. Disabled, busy, skipped, or failed rewrites retain no new text. Staff queues hide text from older records whose rewrite status is unknown.
- **Role-based access & hybrid password reset** — `student` (chat), `staff` (knowledge editor, FAQs, analytics), and `admin` (account approval, role switching, password resets, staff audit log). Forgotten passwords send a 15-minute SHA-256-hashed reset link when SMTP is configured, or queue on `/admin` for a one-time temporary password that forces `/change-password` on sign-in
- **Staff version undo & Admin diff audit log** — file saves and restores check the editor’s revision, keep conflicting edits available to copy, and keep up to 30 prior versions on `/staff`, and `/admin` records every file and FAQ change with editor email, client IP, color-coded unified diff, editor filter tabs, and one-click **Revert**
- **First-party Analytics (`/analytics`)** — tracks daily/7-day/30-day unique active students (via 30-day expiring one-way HMAC tokens never tied to questions), 14-day answered vs. unanswered volume chart, top campus topics, helpfulness rate, average latency, and `503` busy hits
- **Hardened security & accessibility** — bcrypt (cost 12) with constant-time dummy-hash login checks, password-hash-bound session cookies, per-session CSRF tokens, per-request CSP nonces (`default-src 'self'`), local zero-CDN font stacks, Light/Dark theme toggle, keyboard skip links, `<main>` landmarks, and `<th scope="col">` tables

---

## Project Structure

```
├── app.py                   # Flask routes, auth, CSRF/CSP, audit log, analytics, chat stream
├── rag.py                   # IDF retrieval, synonyms, Spanish, hybrid typo check, safety, dates
├── openapi.json             # OpenAPI 3.0 description of every route (the tests check it against app.py)
├── knowledge/               # Campus facts, one Markdown file per topic (## sections)
│   └── safety.md            # Fixed bilingual replies for crisis, assault, and emergency messages
├── index.html               # Student chat interface
├── login.html, signup.html, pending.html
├── forgot.html, reset.html, change_password.html
├── privacy.html             # Privacy notice, cookie/IP disclosure, AI & emergency disclaimers
├── staff.html               # Knowledge Markdown editor, version restore, FAQs, feedback queues
├── admin.html               # Account management, reset queue, and staff diff/revert audit log
├── analytics.html           # Aggregate student usage, SVG daily chart, and topic breakdown
├── csubot.js                # Streaming chat client, markdown sanitizer, ratings, AbortController
├── session-history.js       # Per-sign-in tab history and shared logout cleanup
├── theme.js                 # Zero-flash Light / Dark mode toggle
├── csubot.css, panel.css    # Responsive light/dark stylesheets (WCAG 2.1 AA contrast)
├── add_user.py              # CLI account provisioning tool
├── run_hpc.sh               # Supervisor script for Ollama + Gunicorn on HPC1
├── ollama_hpc.sh            # Dedicated Ollama instance pinned to HPC1 GPUs 1-3
├── odin/                    # PHP reverse proxy for cs.csub.edu
├── tests/                   # Automated Python and Node.js unit/integration test suites
├── finetune/                # LoRA training scripts, 100-question & 76-question RAG benchmarks
│   └── benchmark-results/   # Saved answers and timings from the 8B and 9B experiment runs
├── requirements.txt
├── .gitignore               # Keeps the run-time files below, logs, and local environments out of commits
│
│   Created at runtime (all listed in .gitignore, with *.log, *.pid, .venv/ and runtime/):
├── csubot.db                # SQLite database (WAL mode, owner-only 0600)
├── backups/                 # Daily copies of csubot.db (newest 14 kept)
├── knowledge_history/       # Prior versions of knowledge files + changes.log
├── .csubot_secret           # Production Flask secret key on HPC1
└── .csubot_smtp             # Optional SMTP credentials for password-reset emails
```

---

## Setup

### Prerequisites

- Python 3.10 or newer; tested on Python 3.12. The pinned `requests` and `urllib3` do not install on Python 3.9 (see **Dependencies** under Security & Compliance Notes). If `python3` is older, create the environment with a newer interpreter, for example `python3.12 -m venv .venv`.
- [Ollama](https://ollama.com/) installed and running
- Model pulled: `ollama pull qwen3.5:9b` (override with `CSUBOT_MODEL`)

### Local Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Create an initial admin account (prompts for password without echoing)
.venv/bin/python add_user.py add admin@csub.edu admin

.venv/bin/python app.py
# → http://localhost:5001
```

### User Management CLI

```bash
.venv/bin/python add_user.py add <email> [password] [student|staff|admin]
.venv/bin/python add_user.py list
.venv/bin/python add_user.py delete <email>
.venv/bin/python add_user.py promote <email> <student|staff|admin>
.venv/bin/python add_user.py passwd <email> [new-password]
```

Omitting `[password]` prompts interactively so plaintext passwords never appear in `ps` or shell history on shared servers. Changing a user's password immediately invalidates any active session cookies for that account.

### Password Reset Configuration

Students click **Forgot password?** (`/forgot-password`) on the sign-in card:
- **Without SMTP configured (default):** Requests queue under **Password reset requests** on `/admin`. An admin clicks **Issue temp password** in the browser (displayed once via session flash, never in URLs), and the student is required to set a new private password on `/change-password` as soon as they sign in.
- **With SMTP configured:** Create `.csubot_smtp` (`chmod 600`, auto-loaded by `run_hpc.sh`) to email single-use, 15-minute `/reset-password?token=...` links (storing only the SHA-256 hash in SQLite, with automatic fallback to the `/admin` queue if SMTP is unreachable):

```bash
CSUBOT_SMTP_HOST=smtp.gmail.com
CSUBOT_SMTP_PORT=587
CSUBOT_SMTP_USER=your-bot-email@gmail.com
CSUBOT_SMTP_PASS="16-char-app-password"
CSUBOT_SMTP_FROM="CSUBot <your-bot-email@gmail.com>"
```

---

## Automated Tests & RAG Benchmarks

```bash
# 206 Python unit & integration tests (runs both unprefixed and under CSUBOT_PREFIX=/ab-sayed).
# The 6 live proxy TLS tests need `php` (with curl) and `openssl`, and are skipped without them.
.venv/bin/python -m unittest discover -s tests -v

# 23 frontend JavaScript tests (storage, CSRF, stream chunking, request ids, XSS link sanitizer, abort/retry)
node tests/test_csubot_js.mjs

# Retrieval & held-out routing benchmarks (no Ollama needed; runs in < 1s)
.venv/bin/python finetune/data/eval_retrieval.py     # 100/100 hit@3 (99/100 top-1)
.venv/bin/python finetune/data/eval_heldout.py       # 76/76 across paraphrase, typo, Spanish, follow-up, out-of-scope, safety, and date checks (a section counts only if it is in the prompt)

# Regrade the three archived model runs (no Ollama needed)
.venv/bin/python finetune/data/grade_answers.py finetune/benchmark-results/*.csv

# End-to-end LLM answer grading (requires running Ollama)
.venv/bin/python -u finetune/data/ask_rag.py --model qwen3.5:9b --output out.csv
.venv/bin/python finetune/data/grade_answers.py out.csv
```

---

## Configuration

| Environment Variable       | Local Default                     | HPC1 (`run_hpc.sh`)                     |
|----------------------------|-----------------------------------|-----------------------------------------|
| `CSUBOT_PREFIX`            | *(empty)*                         | `/ab-sayed`                             |
| `CSUBOT_SECRET`            | dev fallback                      | from `.csubot_secret` (required)        |
| `CSUBOT_MODEL`             | `qwen3.5:9b`                      | `qwen3.5:9b`                            |
| `CSUBOT_OLLAMA`            | `http://127.0.0.1:11434`          | `http://127.0.0.1:11435` (`ollama_hpc.sh`) |
| `CSUBOT_BIND` / `PORT`     | `0.0.0.0` / `5001`                | always `127.0.0.1` / `5000` (behind NGINX) |
| `CSUBOT_NUM_CTX`           | `2048`                            | `2048`                                  |
| `CSUBOT_MAX_ANSWER_TOKENS` | `700`                             | `700`                                   |
| `CSUBOT_CHAT_SLOTS`        | `5`                               | `5`                                     |
| `CSUBOT_API_RATE_LIMIT`    | `60` (chat requests per API key)  | `60`                                    |
| `CSUBOT_API_RATE_WINDOW`   | `3600` (seconds the limit covers) | `3600`                                  |
| `CSUBOT_LOG_UNANSWERED`    | `1`                               | `1`                                     |
| `CSUBOT_LLM_SCRUB`         | `1` (background topic anonymizer) | `1`                                     |
| `CSUBOT_SPELL_FIX`         | `1` (fix spelling, then answer)   | `1`                                     |
| `CSUBOT_TRUSTED_PROXIES`   | `127.0.0.1,::1,136.168.201.110`   | same                                    |
| `CSUBOT_SIGNUP_DOMAINS`    | *(empty: any email domain)*       | `csub.edu` unless already set           |
| `CSUBOT_DB`                | `csubot.db`                       | `csubot.db`                             |
| `CSUBOT_GPUS` / `PARALLEL` | *(Ollama defaults)*               | `1,2,3` / `1` (`ollama_hpc.sh`)         |

---

## HTTP Endpoints

- **Public:** `GET /health`, `GET /privacy`, `GET|POST /login`, `GET|POST /signup`, `GET|POST /forgot-password`, `GET|POST /reset-password`, `GET /csubot.css`, `GET /panel.css`, `GET /csubot.js`, `GET /theme.js`, `GET /session-history.js`
- **Authenticated:** `GET /`, `POST /chat`, `POST /feedback`, `GET /pending`, `GET|POST /change-password`, `POST /logout`
- **Staff & Admin:** `GET /staff`, `GET /analytics`, `POST /staff/save-file`, `POST /staff/restore-file`, `POST /staff/faq/add|update|delete`, `POST /staff/unanswered/dismiss`, `POST /staff/feedback/dismiss`
- **Admin only:** `GET /admin`, `GET /admin/health`, `POST /admin/approve|deny|ban|unban|role|reset-password|reset-dismiss`, `POST /admin/audit/revert`, `POST /admin/api-keys/create|revoke`

`GET /health` answers `{"status":"ok"}` and nothing else. The model name and the address a request is seen as coming from are on `GET /admin/health`, which answers a signed-in admin only: `{"status":"ok","model":"...","client_ip":"..."}`. Anyone else is redirected (to the sign-in page when signed out).

Parameters, bodies, and responses for each route are in `openapi.json`.

### API keys for outside programs

An admin creates a key under **API keys** on `/admin`. The key is shown once, in that page; only its SHA-256 is stored, so a lost key is replaced, not recovered. **Revoke** stops a key at once. A key opens `POST /chat` and nothing else, and needs no cookie or CSRF token:

```bash
curl -N https://cs.csub.edu/~ssayedmnasim/csubot/chat \
  -H "Authorization: Bearer $CSUBOT_API_KEY" -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "When does the library close on Friday?"}]}'
```

- The key is read from the `Authorization` header only, never from the URL or the body. Keep it out of web pages, repositories, and anything under `public_html`.
- A wrong or revoked key with no signed-in session gets `401` (`invalid_api_key`).
- Each key has its own allowance, `CSUBOT_API_RATE_LIMIT` requests per `CSUBOT_API_RATE_WINDOW` seconds, then `429` (`rate_limited`). The count is kept in SQLite, so it holds across Gunicorn workers. Signed-in accounts keep their own limit of 200 an hour.

- **Errors:** every JSON error is `{"error": "<text>", "code": "<name>", "status": <HTTP status>, "request_id": "<id>"}`. `/chat`, `/feedback`, `/health`, and any request with a JSON content type get this shape for every error, including 404, 405, 413, and 500.
- **Request identifiers:** every response carries `X-Request-ID`. The Odin proxy creates it and HPC1 keeps it, so one value names a request on both servers; it is also in each error body and in the Flask log line (`WARNING [<id>] in app: ...`).
- **`/chat` input:** 1 to 100 messages, each with role `user` (up to 2000 characters) or `assistant` (up to 16000). Anything else, including a `system` role, refuses the whole request (`400` or `413`); nothing is silently dropped or shortened.

---

## Deployment

### 1. HPC1 (Flask + Ollama)

```bash
ssh sayed@hpc1.csub.edu
cd ~/SeniorProject2
git status            # preserve any live staff edits in knowledge/ before pulling
git pull
.venv/bin/pip install -r requirements.txt   # after a pull that changes requirements.txt; .venv must use Python 3.10+
./run_hpc.sh          # run inside tmux; starts Ollama on GPUs 1-3 + Gunicorn
```

### 2. Odin (`cs.csub.edu` public reverse proxy)

Whenever files in `odin/` change, copy them to `~/public_html/csubot/` on Odin:

```bash
git pull
php -l odin/proxy.php && cp odin/proxy.php odin/config.php odin/.htaccess ~/public_html/csubot/
curl -s https://cs.csub.edu/~ssayedmnasim/csubot/health
```

The `curl` should print `{"status":"ok"}`. To check the forwarded address, sign in as an admin through the same public address and open `/admin/health`: `client_ip` should be your device's public IP address (not Odin's IP), and `model` the model in use.

---

## Security & Compliance Notes

- **Authentication & sessions:** Passwords use `bcrypt` (cost 12, max 72 UTF-8 bytes). Sessions use `HttpOnly`, `SameSite=Lax`, `Secure` (in production) signed cookies bound to an HMAC tag of `password_hash`, so password resets immediately revoke active sessions.
- **Brute-force & signup rate limits:** 15-minute login lockout (`5` per email+IP, `20` per IP, `50` per email; expired IP records are automatically purged), `10`/hr signup limit per IP, `5`/hr reset limit per IP, and `200`/hr chat limit per account.
- **CSP & XSS defense:** Every HTML response carries `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and a strict `'self'` `Content-Security-Policy` with per-request script nonces. Model output is HTML-escaped before building `http(s)`/`mailto`/`tel` links.
- **Sign-up limited by email domain:** `CSUBOT_SIGNUP_DOMAINS` is a comma-separated list of the email domains that may request an account at `/signup` (letter case is ignored). Any other address is refused with a message that names the allowed domains, and no account is created. The match is exact: `csub.edu` does not cover `mail.csub.edu`, which would have to be listed itself. When the setting is empty or unset, any domain may sign up. `run_hpc.sh` sets it to `csub.edu` unless it is already set; an empty value turns the limit off. Sign-in is not limited by domain, so accounts that already exist and accounts created with `add_user.py` are not checked. Every new account still needs admin approval. The application does not restrict access by IP address.
- **Dependencies:** `requirements.txt` pins `flask` 3.1.3, `requests` 2.33.0, and `urllib3` 2.8.0, the lowest releases that fix PYSEC-2026-2151 (`flask`), PYSEC-2026-1872 and PYSEC-2026-2275 (`requests`), and PYSEC-2026-141, -142, -4175, -4176, -4177 (`urllib3`). `urllib3` is installed for `requests`, which accepts every release from 1.26 on, so it has a pin of its own. `gunicorn` 22.0.0 and `bcrypt` 4.1.3 are unchanged. Supported Python: `requests` 2.33.0 and `urllib3` 2.8.0 declare Python 3.10 or newer, and `pip` refuses them on Python 3.9. The pins were installed and both test suites were run on Python 3.12 only; 3.10, 3.11, and versions after 3.12 were not tried. Recheck with `pip-audit -r requirements.txt`, run with the Python version of the server, because advisories are published over time.
- **Odin to HPC1 is HTTPS only:** `odin/proxy.php` uses only `https://` upstreams and always checks HPC1's certificate and host name. There is no plain-HTTP fallback and no setting that skips the check; `run_hpc.sh` keeps gunicorn on loopback behind NGINX.
- **Known campus infrastructure constraints:**
  - All `cs.csub.edu/~user/` pages share one browser origin; full isolation from other student `public_html` directories requires a dedicated hostname (e.g. `csubot.csub.edu`). Each sign-in has a separate tab-history key. Signed-out pages discard saved chat, and every logout form clears it.
  - Update `knowledge/safety.md` with CSUB's verified Title IX phone number and office location before campus-wide launch.

---

## Team

Senior Project — California State University, Bakersfield  
Department of Computer & Electrical Engineering and Computer Science

---

## License

For academic use. Contact the CSUB CEE/CS department for details.
