#!/usr/bin/env python3
"""List the scheduled deletions of stored readings, or run one now (superusers only).

A deleted mesh keeps its readings until the deletion's `delete_after`. Running the
deletion removes them from the time-series store and the archive straight away, for
example when the mesh's owner asks for their data to go.
"""
import argparse
import os
import sys

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("SUPERUSER_API_KEY"), help="a superuser's API key")
    parser.add_argument("--mesh-id", help="list only this mesh's deletions")
    parser.add_argument("--run", metavar="DELETION_ID", help="delete this pending deletion's readings now")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Pass --api-key or set SUPERUSER_API_KEY")

    api = MeshThings(API_URL, args.api_key)
    if args.run:
        deletion = api.data_deletions.run(args.run)
        print(f"{deletion['id']}: {deletion['status']}, mesh {deletion['mesh_id']}")
        return

    query = {"mesh_id": args.mesh_id} if args.mesh_id else {}
    for deletion in api.data_deletions.list(**query):
        print(f"{deletion['id']}  mesh {deletion['mesh_id']}  {deletion['reason']}  after {deletion['delete_after']}")


if __name__ == "__main__":
    main()
