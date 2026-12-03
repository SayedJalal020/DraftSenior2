"""
CSUBot CLI user provisioning tool.

Usage:
  python3 add_user.py add <email> [password] [student|staff|admin]
  python3 add_user.py list
  python3 add_user.py delete <email>
  python3 add_user.py promote <email> <student|staff|admin>
  python3 add_user.py passwd <email> [new-password]

Omitting <password> prompts interactively without echoing it to the terminal.
"""

import getpass
import os
import re
import sqlite3
import sys

# Allow CLI execution on HPC1 even when CSUBOT_PREFIX is set in the shell
# without CSUBOT_SECRET exported yet (this script never issues session cookies).
os.environ.setdefault('CSUBOT_SECRET', 'cli-provisioning-placeholder')

from app import ACCOUNT_ROLES, _hash_password, get_db, init_db, validate_password  # noqa: E402

ROLES_LIST = ('student', 'staff', 'admin')


def valid_email(email):
    return re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email) is not None


def require_valid_password(password):
    err = validate_password(password)
    if err:
        print(f'Error: {err}')
        sys.exit(1)


def prompt_password():
    first = getpass.getpass('Password: ')
    second = getpass.getpass('Confirm password: ')
    if first != second:
        print('Error: Passwords do not match.')
        sys.exit(1)
    return first


def add_user(email, password, role='student'):
    if not valid_email(email):
        print(f"Error: '{email}' is not a valid email address.")
        sys.exit(1)
    require_valid_password(password)

    role = role.lower()
    if role not in ACCOUNT_ROLES:
        print(f"Error: role must be one of {', '.join(ROLES_LIST)}.")
        sys.exit(1)

    try:
        with get_db() as db:
            db.execute(
                'INSERT INTO users (email, password_hash, role, status) VALUES (?, ?, ?, ?)',
                (email.strip().lower(), _hash_password(password), role, 'approved'),
            )
        print(f"User '{email}' added as approved {role}.")
    except sqlite3.IntegrityError:
        print(f"Error: Email '{email}' already exists.")
        sys.exit(1)


def list_users():
    with get_db() as db:
        users = db.execute(
            'SELECT id, email, role, status, created_at FROM users ORDER BY created_at'
        ).fetchall()
    if not users:
        print('No users found.')
        return
    print(f"\n{'ID':<5} {'Email':<35} {'Role':<10} {'Status':<12} {'Created'}")
    print('-' * 80)
    for u in users:
        print(f"{u['id']:<5} {u['email']:<35} {u['role']:<10} {u['status']:<12} {u['created_at']}")


def delete_user(email):
    with get_db() as db:
        res = db.execute('DELETE FROM users WHERE LOWER(email) = ?', (email.strip().lower(),))
    if res.rowcount:
        print(f"User '{email}' deleted.")
    else:
        print(f"Error: User '{email}' not found.")


def promote_user(email, role):
    role = role.lower()
    if role not in ACCOUNT_ROLES:
        print(f"Error: role must be one of {', '.join(ROLES_LIST)}.")
        sys.exit(1)
    with get_db() as db:
        res = db.execute(
            'UPDATE users SET role = ?, status = ? WHERE LOWER(email) = ?',
            (role, 'approved', email.strip().lower()),
        )
    if res.rowcount:
        print(f"User '{email}' is now an approved {role}.")
    else:
        print(f"Error: User '{email}' not found.")


def set_password(email, password):
    require_valid_password(password)
    addr = email.strip().lower()
    with get_db() as db:
        res = db.execute(
            'UPDATE users SET password_hash = ?, must_change_password = 0 WHERE LOWER(email) = ?',
            (_hash_password(password), addr),
        )
        db.execute('DELETE FROM login_attempts WHERE LOWER(email) = ?', (addr,))
    if res.rowcount:
        print(f"Password changed for '{email}'.")
    else:
        print(f"Error: User '{email}' not found.")
        sys.exit(1)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1].lower()
    init_db()

    if cmd == 'add':
        if len(sys.argv) == 3:
            add_user(sys.argv[2], prompt_password(), 'student')
        elif len(sys.argv) == 4 and sys.argv[3].lower() in ACCOUNT_ROLES:
            add_user(sys.argv[2], prompt_password(), sys.argv[3])
        elif len(sys.argv) in (4, 5):
            add_user(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) == 5 else 'student')
        else:
            print('Usage: python3 add_user.py add <email> [password] [student|staff|admin]')
            sys.exit(1)
    elif cmd == 'list':
        list_users()
    elif cmd == 'delete':
        if len(sys.argv) != 3:
            print('Usage: python3 add_user.py delete <email>')
            sys.exit(1)
        delete_user(sys.argv[2])
    elif cmd == 'promote':
        if len(sys.argv) != 4:
            print('Usage: python3 add_user.py promote <email> <student|staff|admin>')
            sys.exit(1)
        promote_user(sys.argv[2], sys.argv[3])
    elif cmd == 'passwd':
        if len(sys.argv) == 3:
            set_password(sys.argv[2], prompt_password())
        elif len(sys.argv) == 4:
            set_password(sys.argv[2], sys.argv[3])
        else:
            print('Usage: python3 add_user.py passwd <email> [new-password]')
            sys.exit(1)
    else:
        print(f'Unknown command: {cmd}')
        print(__doc__)
        sys.exit(1)


if __name__ == '__main__':
    main()
