"""Recovery for the People list, run on the dashboard server when no admin can sign in.

    python people_admin.py list
    python people_admin.py reset-pin "Sam"      # new PIN, typed at a hidden prompt
    python people_admin.py make-admin "Sam"     # gives admin rights back

A PIN is never shown or logged. Restart the dashboard afterwards so older sign-ins end.
"""
import argparse
import getpass
import sys
from pathlib import Path

from people import PeopleError, PeopleStore, clean_pin

DEFAULT_FILE = Path(__file__).resolve().parent / "people.json"


def find(store: PeopleStore, name: str) -> dict:
    matches = [p for p in store.list() if p["name"].casefold() == name.strip().casefold()]
    if not matches:
        raise PeopleError(404, f"No person called {name!r}. Run `list` to see the names.")
    if len(matches) > 1:
        raise PeopleError(409, f"More than one person is called {name!r}. Rename one in the dashboard first.")
    return matches[0]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", type=Path, default=DEFAULT_FILE, help="people.json to use (default: next to app.py)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show people, their roles and ids")
    reset = sub.add_parser("reset-pin", help="set a new 4-digit PIN for a person")
    reset.add_argument("name")
    make = sub.add_parser("make-admin", help="make a person an admin")
    make.add_argument("name")
    args = parser.parse_args(argv)

    store = PeopleStore(args.file)
    try:
        if args.command == "list":
            for p in store.list():
                print(f"{p['name']}\t{'Admin' if p['admin'] else 'Member'}\t{p['id']}")
            return 0
        person = find(store, args.name)
        if args.command == "reset-pin":
            pin = getpass.getpass("New 4-digit PIN: ")
            if getpass.getpass("Type it again: ") != pin:
                print("The two PINs do not match. Nothing changed.", file=sys.stderr)
                return 1
            store.set_pin(person["id"], clean_pin(pin))
            print(f"PIN changed for {person['name']}. Restart the dashboard so old sign-ins end.")
        elif args.command == "make-admin":
            store.update(person["id"], {"admin": True})
            print(f"{person['name']} is an admin now.")
        return 0
    except PeopleError as exc:
        print(exc.message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
