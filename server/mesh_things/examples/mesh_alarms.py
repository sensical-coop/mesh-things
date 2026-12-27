"""Print which channels of a mesh have a detector on, and its alarms per day over the last year."""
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
    for channel in api.meshes.detectors_list(args.mesh_id):
        detectors = ", ".join(channel["effective_detectors"])
        print(f"{names.get(channel['device_uuid'])}  {channel['measurement_type']['channel']}  {detectors}")

    body = api.readings.meshes_alarms_daily_get(args.mesh_id)
    print(f"\nAlarms per UTC day, kept one by one since {body['listed_since']}:")
    for day in body["days"]:
        print(f"{day['date']}  {day['alarms']}")


if __name__ == "__main__":
    main()
