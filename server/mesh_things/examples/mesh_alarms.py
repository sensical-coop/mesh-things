"""Print the alarm rules of a mesh, and its alarms per day over the last year."""
import argparse
import os

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mesh-id", required=True)
    args = parser.parse_args()

    api = MeshThings(API_URL)
    names = {device["uuid"]: device["label"] or device["node_id"] for device in api.meshes.devices_list(args.mesh_id)}
    for rule in api.meshes.alarm_rules_list(args.mesh_id):
        state = "on" if rule["is_enabled"] else "paused"
        watched = rule["channel"] or "whole device"
        print(f"{names.get(rule['device_uuid'])}  {watched}  {rule['detector']}  {rule['severity']}  {state}  {rule['name']}")

    body = api.readings.meshes_alarms_daily_get(args.mesh_id)
    print(f"\nAlarms per UTC day, kept one by one since {body['listed_since']}:")
    for day in body["days"]:
        print(f"{day['date']}  {day['alarms']}")


if __name__ == "__main__":
    main()
