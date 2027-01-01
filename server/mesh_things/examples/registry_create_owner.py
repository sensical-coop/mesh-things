#!/usr/bin/env python3
"""Create your account, after reading and accepting the account terms.

Read the terms first with --show-terms. Once you have verified your email address, you can
create an API key for the other examples in the console, in your profile.
"""
import argparse
import getpass
import os
import sys

from mesh_things.client import MeshThings, terms_fields

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def print_terms(terms: dict) -> None:
    print(f"{terms['title']} ({terms['version']})\n\n{terms['description']}\n")
    for statement in terms["statements"]:
        print(f"  [{statement['id']}] {statement['text']}")
    print(f"\n{terms['footnote']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name")
    parser.add_argument("--email")
    parser.add_argument("--locale", choices=("en", "es"), default="en")
    parser.add_argument("--show-terms", action="store_true", help="print the account terms and exit")
    parser.add_argument("--accept-terms", action="store_true", help="accept every statement of the account terms")
    args = parser.parse_args()

    api = MeshThings(API_URL, api_key="")  # signing up needs no key
    terms = api.get_terms("account", locale=args.locale)
    if args.show_terms:
        if terms is None:
            print("This instance does not ask for terms.")
        else:
            print_terms(terms)
        return
    if terms is not None and not args.accept_terms:
        sys.exit("Please read the terms with --show-terms, then pass --accept-terms to sign up.")
    if not args.name or not args.email:
        sys.exit("Please pass --name and --email to sign up.")

    owner = api.owners.create(body={
        "name": args.name, "email": args.email, "password": getpass.getpass("Password: "), **terms_fields(terms),
    })
    print(f"Created owner {owner['id']} ({owner['email']})")
    print("Please open the link we sent you by email. Then create an API key in the console, in your profile,")
    print("and export it for the other examples:")
    print("  export MESH_THINGS_API_KEY=...")


if __name__ == "__main__":
    main()
