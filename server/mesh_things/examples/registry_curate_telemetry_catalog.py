#!/usr/bin/env python3
"""Set how often a kind of telemetry is usually reported (superusers only).

The data quality checks use it for every device that has not set its own reading
interval, as soon as you save it.

The catalog itself is filled in by the instance from the Meshtastic definitions, so
this script only edits entries that already exist.
"""
import argparse
import os
import sys

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def find_telemetry_variant(api: MeshThings, payload_kind: str) -> dict:
    telemetry_variant = next((v for v in api.telemetry_variants.list() if v["payload_kind"] == payload_kind), None)
    if telemetry_variant is None:
        sys.exit(
            f"No TelemetryVariant for payload_kind={payload_kind!r} - registry_api seeds these at "
            "start; run `manage.py seed_measurement_catalog` if it has not"
        )
    return telemetry_variant


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"), help="must be a superuser key for catalog writes")
    parser.add_argument("--payload-kind", required=True, help='e.g. "telemetry:environment_metrics"')
    parser.add_argument("--list", action="store_true", help="print every linked field, then exit")
    parser.add_argument(
        "--default-reading-interval-seconds",
        type=int,
        default=None,
        help="catalog default for the sampling interval of this telemetry type, used "
        "when a device hasn't set its own reading_interval_seconds",
    )
    args = parser.parse_args()

    if not args.api_key:
        sys.exit("Please pass --api-key or set MESH_THINGS_API_KEY.")
    if not args.list and args.default_reading_interval_seconds is None:
        sys.exit("Nothing to do - pass --list or --default-reading-interval-seconds")

    api = MeshThings(API_URL, args.api_key)
    telemetry_variant = find_telemetry_variant(api, args.payload_kind)

    if args.list:
        print(
            f"{telemetry_variant['payload_kind']}  "
            f"default_reading_interval_seconds={telemetry_variant['default_reading_interval_seconds']}"
        )
        for link in api.telemetry_variants.measurements_list(telemetry_variant["id"]):
            mt = link["measurement_type"]
            print(f"  {mt['field_name']:<24} unit={mt['native_unit']}")
        return

    telemetry_variant = api.telemetry_variants.update(
        telemetry_variant["id"],
        body={"default_reading_interval_seconds": args.default_reading_interval_seconds},
    )
    print(
        f"{telemetry_variant['payload_kind']}: "
        f"default_reading_interval_seconds={telemetry_variant['default_reading_interval_seconds']}"
    )


if __name__ == "__main__":
    main()
