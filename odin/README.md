# Odin: the public address for CSUBot

Public URL: **https://cs.csub.edu/~ssayedmnasim/csubot/**

The app itself runs on HPC1. `hpc1.csub.edu` only answers on the campus
network, so Odin's web server is the door for everyone else. `proxy.php` in
`~/public_html/csubot/` forwards every request to HPC1 and sends the answer
back, so the browser only ever talks to `cs.csub.edu`.

```
Browser (anywhere)
    → https://cs.csub.edu/~ssayedmnasim/csubot/   Apache + proxy.php on Odin
    → https://hpc1.csub.edu/ab-sayed/             NGINX on HPC1
    → gunicorn on HPC1 :5000                      CSUBOT_PREFIX=/ab-sayed
    → Ollama on HPC1 127.0.0.1:11435
```

Nothing has to be started on Odin. Apache runs `proxy.php` on each request.

## Files

| File | Job |
|---|---|
| `proxy.php` | The reverse proxy |
| `config.php` | Where HPC1 is (`upstreams`, `https://` only) and the Flask prefix |
| `.htaccess` | Sends every path under `csubot/` to `proxy.php`, blocks `config.php` |

## Deploy a change

On Odin, from your copy of this repository:

```bash
git pull
php -l odin/proxy.php && cp odin/proxy.php odin/config.php odin/.htaccess ~/public_html/csubot/
curl -s https://cs.csub.edu/~ssayedmnasim/csubot/health
```

`php -l` checks the syntax first, so a broken file is never copied over the
live one (if Odin has no `php` command, run the `cp` alone). The `curl` should
print `{"status":"ok"}`. That public reply holds nothing else; the model name and
the address Flask sees for you are on `/admin/health`, for a signed-in admin.

## What proxy.php does

- Tries each address in `config.php` `upstreams` and uses the first whose
  `/health` answers (remembered for 30 seconds). There is one,
  `https://hpc1.csub.edu`, which goes through NGINX on HPC1.
- Talks to HPC1 over HTTPS only. An address that does not start with
  `https://` is skipped, and HPC1's certificate must be trusted and issued
  for that host name. Neither check can be turned off, and there is no
  plain-HTTP fallback: if the check fails, the "CSUBot is offline" page is
  shown. (`run_hpc.sh` keeps gunicorn, which is plain HTTP, on loopback.)
- Rewrites `/ab-sayed` to `/~ssayedmnasim/csubot` in redirects, the session
  cookie path, and page bodies, so links and the login cookie work on
  `cs.csub.edu`.
- Streams `/chat` so the answer appears word by word. `/chat` always returns
  HTTP 200 here; if HPC1 answered with an error it becomes one line,
  `{"error": "...", "code": "...", "status": 401, "request_id": "..."}`,
  which the chat page understands. The proxy's own JSON errors (body too
  large, HPC1 unreachable) have the same four fields.
- Passes an outside program's `Authorization: Bearer <key>` header on to
  HPC1 and stores it nowhere. A request with that header gets the real HTTP
  status from `/chat` (401, 429, ...), not the 200-plus-error-line the chat
  page gets.
- Gives each request an `X-Request-ID`, returns it to the browser, and sends
  it to HPC1, where Flask uses the same value in its log and error bodies. An
  `X-Request-ID` sent by the browser is dropped.
- Sets `X-Forwarded-For` to the visitor's address and drops any
  `X-Forwarded-*`, `X-Real-IP` or `Forwarded` header the browser sent. Flask
  uses that address for the login lockout, and only
  believes it because the request comes from Odin (`CSUBOT_TRUSTED_PROXIES` in
  `app.py`).

## Known limits

- Every `cs.csub.edu/~user/` page shares one browser origin with CSUBot. A
  page in another student's `public_html` can therefore act as a signed-in
  CSUBot visitor who opens it. Only a hostname of its own for CSUBot fixes
  that; it needs the system administrator.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "CSUBot is offline" page | On Odin run `curl -sS https://hpc1.csub.edu/ab-sayed/health`. No answer or HTTP 502: gunicorn is down on HPC1 — `./run_hpc.sh` there. A certificate error: HPC1's certificate has expired or does not match; it has to be renewed on HPC1 (the proxy will not skip the check) |
| Chat says HPC1 returned HTTP 504 | The model took over 120 seconds to start answering — check `./ollama_hpc.sh status` and `./ollama_hpc.sh log` on HPC1 |
| An API key works on HPC1 but gets 401 through Odin | Apache is not handing the `Authorization` header to PHP. Add `CGIPassAuth On` to `.htaccess` (or `SetEnvIf Authorization "(.+)" HTTP_AUTHORIZATION=$1` on an older Apache) |
| Chat says "Security check failed" | The page is older than the session (signed in again in another tab) — reload the page |
| Login works, chat errors 404 | Model name mismatch — `ollama list`, then check `CSUBOT_MODEL` in `run_hpc.sh` |
| `/admin/health` (signed in as an admin) shows Odin's address as `client_ip` | Add that address to `CSUBOT_TRUSTED_PROXIES` on HPC1 (see the main README) |
