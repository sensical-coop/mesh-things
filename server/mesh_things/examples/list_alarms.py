#!/usr/bin/env python3
"""List the alarms raised on a mesh, or on one of its devices, newest first.

Each line is one alarm: when it fired, the node and channel, the detector that raised it
and its message. Pass --no-repeats to leave out the re-raises of a condition that held,
and --pages to read further back.

  python3 list_alarms.py --mesh-id <mesh id>
  python3 list_alarms.py --device-uuid <uuid> --start=-7d --no-repeats
  python3 list_alarms.py --mesh-id <mesh id> --detector range --limit 50 --pages 3
"""
import argparse
import os
import sys

from mesh_things import node_ids
from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--mesh-id", help="every alarm on this mesh")
    target.add_argument("--device-uuid", help="only this device's alarms, by its registration")
    parser.add_argument("--start", default="-24h", help="start of the range, for example -7d")
    parser.add_argument("--detector", help="only this detector, for example range or absence")
    parser.add_argument("--channel", help="only this channel, for example environment_metrics.temperature")
    parser.add_argument("--no-repeats", action="store_true", help="leave out the re-raises of a held condition")
    parser.add_argument("--limit", type=int, default=100, help="alarms per page, up to 500")
    parser.add_argument("--pages", type=int, default=1, help="how many pages to read")
    args = parser.parse_args()
    # A public mesh's alarms can be read without a key.
    api = MeshThings(API_URL, args.api_key)

    filters = {
        "start": args.start, "detector": args.detector, "channel": args.channel,
        "repeats": "false" if args.no_repeats else "true", "limit": args.limit,
    }
    before = None
    for _ in range(args.pages):
        if args.mesh_id:
            page = api.readings.meshes_alarms_get(args.mesh_id, before=before, **filters)
        else:
            page = api.readings.devices_alarms_get(args.device_uuid, before=before, **filters)
        for alarm in page["alarms"]:
            node = "-" if alarm["node_id"] is None else node_ids.to_hex(alarm["node_id"])
            repeat = " (repeat)" if alarm["repeat"] else ""
            print(f"{alarm['time']}  {node:<10} {alarm['channel'] or '-':<36} {alarm['detector']:<10} {alarm['message']}{repeat}")
        before = page["next_before"]
        if not before:
            return
    print(f"\nMore alarms before {before}. Pass --pages to read further.", file=sys.stderr)


if __name__ == "__main__":
    main()
