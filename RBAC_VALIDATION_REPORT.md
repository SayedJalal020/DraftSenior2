# RBAC validation report (FR-15)

**Result: no authorization gap was found, so no application code was changed
for this.** The only addition is a test class, `AccessMatrix`, in
`tests/test_app.py`.

Run locally through Flask's test client (Python 3.9.6, Flask 3.0.3). Not run on
Odin or HPC1. The FR-15 text is not in this repository, so the access rules
below are the ones the code and README describe.

## How it was checked

Access is decided in `app.py` by three wrappers: `login_required`,
`approved_required(roles)`, and `api_key_or_session` (for `/chat`). On every
request they read the account's role and status from the database, so the
session cookie carries no role to tamper with.

`AccessMatrix` walks the app's own route table, so a route added later is
covered or the test fails. For each role-protected route it sends, from each
kind of visitor, a request that would change something if it got through:

- sent straight to the server, as a form post and again as JSON, with no page
  or button involved;
- carrying that visitor's own valid CSRF token, so the access check is what
  has to refuse it, not the CSRF check;
- followed by a comparison of everything stored: every database table, every
  knowledge file, and every kept file version.

## Access rules verified

| Routes | Signed out | Pending, denied, banned | Student | Staff | Admin | API key |
|---|---|---|---|---|---|---|
| Public pages, sign-in, sign-up, password reset, static files (15) | yes | yes | yes | yes | yes | yes |
| `GET /`, `POST /feedback` | no | no | yes | yes | yes | no |
| `POST /chat` | no | no | yes | yes | yes | yes |
| `/staff`, `/analytics`, `POST /staff/*` (9) | no | no | no | yes | yes | no |
| `/admin`, `POST /admin/*` (11) | no | no | no | no | yes | no |

## Results

| Test | What it shows | Result |
|---|---|---|
| `test_every_route_refuses_everyone_it_is_not_for_and_stores_nothing` | 382 requests (191 visitor and route pairs, form and JSON) were all refused; stored data was identical after each pair; none reached the model | pass |
| `test_each_role_can_use_what_it_is_for` | The 39 allowed pairs were not refused | pass |
| `test_routes_that_only_need_a_sign_in_go_by_account_status` | `/pending`, `/logout`, `/change-password`: signed-out visitors refused; pending, denied, and banned accounts cannot change a password | pass |
| `test_denied_and_banned_accounts_cannot_sign_in_again` | A new sign-in is refused for denied and banned accounts | pass |
| `test_a_changed_role_applies_to_the_next_request` | Demoting a signed-in staff member or admin takes effect on their next request | pass |
| `test_admin_accounts_and_the_admin_role_are_out_of_reach` | Direct requests cannot ban, deny, demote, or reset an admin, and cannot make anyone an admin | pass |

Refused requests by kind of visitor, out of 23 role-protected routes:

| Visitor | Routes refused |
|---|---|
| Signed out | 23 |
| Session from before a password change | 23 |
| Pending | 23 |
| Denied (signed in before being denied) | 23 |
| Banned (signed in before being banned) | 23 |
| Approved, but must replace a temporary password | 23 |
| API key holder | 22 (all but `/chat`) |
| Student | 20 (all staff and admin routes) |
| Staff | 11 (all admin routes) |

Refusals had the expected form: a redirect to the sign-in, status, or
change-password page, or to the visitor's own home page, with no result
message; or a 401 or 403 in the standard error shape with the matching code
(`unauthorized`, `account_not_approved`, `password_change_required`,
`forbidden`).

**Control.** With the access check removed from `/admin/ban` in memory, the
matrix test failed at once (`student: POST /admin/ban` was let through), so it
does detect a missing check.

**Full suite.** `python -m unittest discover -s tests`: 161 passed, 0 skipped,
including the whole suite again under `CSUBOT_PREFIX=/ab-sayed`.
`node tests/test_csubot_js.mjs`: 22 of 22 passed.

Existing tests that already covered parts of this and still pass:
`test_student_cannot_open_staff_or_admin_pages`,
`test_staff_cannot_use_admin_actions`, `test_pending_user_cannot_chat`,
`test_banned_user_cannot_sign_in`, `test_signup_cannot_ask_for_admin`,
`test_password_change_revokes_existing_session`, `test_student_cannot_save`,
`test_a_student_cannot_dismiss`, `test_key_opens_chat_only`.

## Fixes

None were needed in application code.

One failure came up while writing the tests and was a mistake in the test, not
the app: the allowed-routes test revoked the API key before trying it on
`/chat`, and the revoked key was correctly refused. The test now revokes last.

## Observations (not access gaps, left unchanged)

- When an admin tries to ban or deny another admin by direct request, nothing
  changes, but the page still says "Account banned." or "Account denied."
- `POST /admin/reset-dismiss` accepts any user id. It only deletes a pending
  password-reset request, and only an admin can call it.
- Pending, denied, and banned accounts with an open session can still view
  their status page and sign out. That is intended.

## Not covered

- The same requests through NGINX on HPC1 or the Odin proxy.
- `add_user.py`: anyone who can run it on HPC1 as the app's user can create an
  admin. That is by design and is a server-access matter, not a web one.
- The shared-origin limit on `cs.csub.edu` described in the README.
- CSRF and sign-in lockout, which have their own tests (`Csrf`, `Lockout`).
