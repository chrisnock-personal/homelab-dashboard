#!/usr/bin/env python3
"""Make the key that encrypts secrets.db. Writes a new mode 0600 file and never overwrites one.

    python3 tools/make_secrets_key.py /etc/homelab-dashboard/secrets.key
"""
import base64
import os
import sys


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: make_secrets_key.py <new key file>", file=sys.stderr)
        return 2
    try:
        fd = os.open(argv[0], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("That file already exists. Nothing was changed.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Could not create the key file: {exc.strerror}", file=sys.stderr)
        return 1
    with os.fdopen(fd, "wb") as handle:
        handle.write(base64.b64encode(os.urandom(32)) + b"\n")
    print(f"Key written to {argv[0]}. Keep a copy somewhere else, such as a password manager.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
