"""
User management (run on the server, or locally against DATABASE_URL).

    python manage_users.py create <username> [--role admin|viewer]
    python manage_users.py set-password <username>
    python manage_users.py disable <username>     # also revokes its tokens
    python manage_users.py enable <username>
    python manage_users.py list

Passwords are never taken as a command-line argument (they would end up in
shell history / the process list): they are read from the TRADING_PASSWORD
environment variable if set, otherwise from stdin when it isn't a terminal,
otherwise prompted for twice.
"""
import argparse
import getpass
import os
import sys

import auth


def _read_password():
    pw = os.environ.get("TRADING_PASSWORD")
    if pw:
        return pw
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Password: ")
    if first != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    return first


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("username")
    c.add_argument("--role", choices=auth.ROLES, default="viewer")
    c.add_argument("--if-missing", action="store_true", help="exit 0 without changes if the user exists")
    sp = sub.add_parser("set-password")
    sp.add_argument("username")
    for name in ("disable", "enable"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("list")
    a = p.parse_args()

    try:
        if a.cmd == "create":
            if a.if_missing and auth.get_user_by_username(a.username):
                print(f"User '{a.username}' already exists - unchanged.")
                return
            auth.create_user(a.username, _read_password(), a.role)
            print(f"Created user '{a.username}' (role {a.role}).")
        elif a.cmd == "set-password":
            auth.set_password(a.username, _read_password())
            print(f"Password changed for '{a.username}'; its existing sessions are signed out.")
        elif a.cmd in ("disable", "enable"):
            auth.set_active(a.username, a.cmd == "enable")
            print(f"User '{a.username}' {a.cmd}d.")
        else:
            for u in auth.list_users():
                print(f"{u['id']:>3}  {u['username']:<20} {u['role']:<7} "
                      f"{'active' if u['is_active'] else 'DISABLED':<8} last login: {u['last_login_at']}")
    except ValueError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
