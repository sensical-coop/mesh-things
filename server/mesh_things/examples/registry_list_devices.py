#!/usr/bin/env python3
"""List the devices you can read, filtered and sorted by the API, a page at a time.

Filter by mesh, role or text, sort by name, last heard or node number, and read one page
or all of them. Without --page, every matching device is listed.

  python3 registry_list_devices.py --search hill --ordering=-last_seen
  python3 registry_list_devices.py --gateway true --page 2 --page-size 50
  python3 registry_list_devices.py --not-mesh-id <mesh id> --not-mesh-id <another>
"""
import argparse
import os
import sys

from mesh_things import node_ids
from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")
ORDERINGS = ["name", "-name", "last_seen", "-last_seen", "node_id", "-node_id", "created_at", "-created_at"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"))
    parser.add_argument("--mesh-id", action="append", help="only these meshes; repeat for several")
    parser.add_argument("--not-mesh-id", action="append", help="leave out these meshes; repeat for several")
    parser.add_argument("--gateway", choices=["true", "false"], help="true for gateways, false for plain nodes")
    parser.add_argument("--search", help="text in the name, label or short name, or a node number")
    parser.add_argument("--ordering", default="name", choices=ORDERINGS)
    parser.add_argument("--page", type=int, help="list only this page, counting from 1")
    parser.add_argument("--page-size", type=int, default=100, help="devices per page, up to 500")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Please pass --api-key or set MESH_THINGS_API_KEY.")
    if args.page is not None and args.page < 1:
        sys.exit("--page counts from 1.")
    if not 1 <= args.page_size <= 500:
        sys.exit("--page-size must be between 1 and 500.")
    api = MeshThings(API_URL, args.api_key)
    filters = {
        "mesh_id__in": args.mesh_id, "mesh_id__not_in": args.not_mesh_id,
        "is_gateway": args.gateway, "search": args.search, "ordering": args.ordering,
    }
    filters = {name: value for name, value in filters.items() if value is not None}

    if args.page is not None:
        page = api.devices.list(limit=args.page_size, offset=(args.page - 1) * args.page_size, **filters)
        devices = page["results"]
        print(f"Page {args.page} of {-(-page['count'] // args.page_size)}, {page['count']} device(s) in all")
    else:
        devices = api.all_devices(page_size=args.page_size, **filters)
    for device in devices:
        role = "gateway" if device["is_gateway"] else "node"
        name = device["name"] or device["label"] or ""
        print(f"{node_ids.to_hex(device['node_id']):<12} {role:<8} {name:<30} last heard {device['last_seen'] or 'never'}")


if __name__ == "__main__":
    main()
