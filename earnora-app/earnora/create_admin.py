from __future__ import annotations

import argparse
from getpass import getpass

from .db import init_db, transaction
from .main import hash_password, uid


def main() -> None:
    parser = argparse.ArgumentParser(description="Create the first EARNORA administrator account")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", default="EARNORA Administrator")
    args = parser.parse_args()
    password = getpass("New admin password (minimum 10 characters): ")
    confirmation = getpass("Confirm password: ")
    if password != confirmation:
        raise SystemExit("Passwords do not match.")
    init_db()
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email=?", (args.email.strip().lower(),)).fetchone():
            raise SystemExit("An account with this email already exists.")
        conn.execute("INSERT INTO users(id,full_name,email,role,email_verified,verification_status,password_hash) VALUES(?,?,?,?,?,?,?)",
                     (uid(), args.name.strip(), args.email.strip().lower(), "admin", 1, "verified", hash_password(password)))
    print("Administrator created. Store the password in a secure password manager.")


if __name__ == "__main__":
    main()
