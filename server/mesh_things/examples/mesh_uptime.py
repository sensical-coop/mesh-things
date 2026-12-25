"""Print how much of each of the last 90 days a mesh was heard."""
import argparse
import os

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mesh-id", required=True)
    args = parser.parse_args()

    days = MeshThings(API_URL).readings.meshes_uptime_get(args.mesh_id)["days"]
    if not days:
        print("Not heard in the last 90 days.")
        return
    for day in days:
        print(f"{day['date']}  {day['hours_heard']:>2} of {day['hours']} hours")
    heard, hours = (sum(day[key] for day in days) for key in ("hours_heard", "hours"))
    print(f"\nHeard {heard / hours:.2%} of the time since {days[0]['date']}.")


if __name__ == "__main__":
    main()
