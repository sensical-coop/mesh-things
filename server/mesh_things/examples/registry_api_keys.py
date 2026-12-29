#!/usr/bin/env python3
"""List your API keys, create one, or revoke one.

A key that expires cannot create or revoke keys, so run this with one that does not.
Needs mesh-things 0.12.0 or newer.
"""
import argparse
import os

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--create", metavar="NAME", help="create a key with this name")
    action.add_argument("--revoke", metavar="KEY_ID", help="revoke this key, which stops working immediately")
    parser.add_argument(
        "--expires-in", choices=["24h", "7d", "30d", "never"], default="30d",
        help="how long the new key works (default: 30d). Anyone who gets hold of a key that never expires "
             "can use your account until you revoke it",
    )
    args = parser.parse_args()

    api = MeshThings(API_URL)
    if args.create:
        key = api.owners.me_api_keys_create(body={"name": args.create, "expires_in": args.expires_in})
        print(f"Created {key['name']}, expires {key['expires_at'] or 'never'}. It is shown only once:")
        print(f"  export MESH_THINGS_API_KEY={key['api_key']}")
        return
    if args.revoke:
        api.owners.me_api_keys_delete(args.revoke)
        print(f"Revoked {args.revoke}")
        return

    for key in api.owners.me_api_keys_list():
        print(f"{key['id']}  {key['name']}  created {key['created_at']}  expires {key['expires_at'] or 'never'}")


if __name__ == "__main__":
    main()
