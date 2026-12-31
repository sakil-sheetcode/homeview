"""Set the viewing password. Also signs out every phone that was logged in."""
import getpass
import json
import secrets
import sys

from app import CONFIG_PATH, hash_password


def main():
    config = json.loads(CONFIG_PATH.read_text("utf-8")) if CONFIG_PATH.exists() else {}
    while True:
        password = getpass.getpass("New camera password (10+ characters, hidden as you type): ")
        if len(password) < 10:
            print("Too short.")
        elif password != getpass.getpass("Type it again: "):
            print("Passwords did not match.")
        else:
            break
    salt = secrets.token_hex(16)
    config.update(
        salt=salt,
        password_hash=hash_password(password, salt),
        session_secret=secrets.token_hex(32),
    )
    CONFIG_PATH.write_text(json.dumps(config, indent=2), "utf-8")
    print("Password saved.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled.")
