"""Create, list, pause and delete the alarms of one of your devices.

With --channel, creates an alarm that is raised when the channel's readings pass --min or
--max. Without it, lists the alarms the device has.
"""
import argparse
import os

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device-uuid", required=True)
    parser.add_argument("--channel", help='channel to watch, e.g. "environment_metrics.temperature"')
    parser.add_argument("--min", type=float, help="alarm below this value")
    parser.add_argument("--max", type=float, help="alarm above this value")
    parser.add_argument("--name", default="")
    parser.add_argument("--critical", action="store_true", help="email it at once, even right after another alarm")
    parser.add_argument("--pause", metavar="RULE_ID")
    parser.add_argument("--delete", metavar="RULE_ID")
    args = parser.parse_args()

    api = MeshThings(API_URL)
    if args.channel:
        rule = api.devices.alarm_rules_create(
            args.device_uuid,
            body={
                "channel": args.channel,
                "detector": "range",
                "name": args.name,
                "severity": "critical" if args.critical else "warning",
                "valid_min": args.min,
                "valid_max": args.max,
            },
        )
        print(f"Created {rule['id']}")
    if args.pause:
        api.devices.alarm_rules_update(args.device_uuid, args.pause, body={"is_enabled": False})
    if args.delete:
        api.devices.alarm_rules_delete(args.device_uuid, args.delete)

    for rule in api.devices.alarm_rules_list(args.device_uuid):
        state = "on" if rule["is_enabled"] else "paused"
        print(f"{rule['id']}  {rule['channel'] or 'whole device'}  {rule['detector']}  {state}  {rule['name']}")


if __name__ == "__main__":
    main()
