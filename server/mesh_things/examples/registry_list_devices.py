#!/usr/bin/env python3
"""List the devices you can read, filtered and sorted by the API, a page at a time.

Each filter takes an operator, a `:` and its values separated by `|`, as the API does:
`--gateway is:true`, `--mesh-id is_not:<id>`, `--search starts_with:hill`. A bare value
uses the default operator. Without --page, every matching device is listed.

  python3 registry_list_devices.py --search hill --ordering=-last_seen
  python3 registry_list_devices.py --gateway true --page 2 --page-size 50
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
    parser.add_argument("--mesh-id", help="mesh filter, for example is_any_of:<id>|<id>")
    parser.add_argument("--gateway", help="gateway filter: true for gateways, false for plain nodes")
    parser.add_argument("--search", help="name, label, short name or node number, for example contains:hill")
    parser.add_argument("--ordering", default="name", choices=ORDERINGS)
    parser.add_argument("--page", type=int, help="list only this page, counting from 1")
    parser.add_argument("--page-size", type=int, default=100, help="devices per page, up to 500")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Please pass --api-key or set MESH_THINGS_API_KEY.")
    api = MeshThings(API_URL, args.api_key)
    filters = {"mesh_id": args.mesh_id, "is_gateway": args.gateway, "search": args.search, "ordering": args.ordering}
    filters = {name: value for name, value in filters.items() if value is not None}

    if args.page:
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
