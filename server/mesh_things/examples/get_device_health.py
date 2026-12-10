#!/usr/bin/env python3
"""Show the data quality and radio traffic of one device.

Quality compares, for each channel, the readings received with the readings expected,
and reports the longest gap. Traffic counts the packets the device sent, by kind. Both
help you spot a struggling device before its data goes missing.

  python3 get_device_health.py --device-uuid <uuid>
  python3 get_device_health.py --device-uuid <uuid> --start=-7d --range 7d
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
    parser.add_argument("--device-uuid", required=True, help="the device's uuid, from get_started.py")
    parser.add_argument("--start", default="-24h", help="start of the quality window, for example -7d")
    parser.add_argument("--range", default="24h", choices=["1h", "24h", "7d", "30d"], help="traffic window")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Please pass --api-key or set MESH_THINGS_API_KEY.")
    api = MeshThings(API_URL, args.api_key)

    quality = api.readings.devices_quality_get(args.device_uuid, start=args.start)
    print(f"Quality from {quality['start']} to {quality['stop']}: {quality['points_ingested']:.0f} point(s) received")
    if quality["range_ratio"] is not None:
        print(f"  {quality['range_ratio']:.0%} of the values were within their expected range")
    for channel in quality["channels"]:
        ratio = "-" if channel["completeness_ratio"] is None else f"{channel['completeness_ratio']:.0%}"
        gap = "-" if channel["largest_gap_seconds"] is None else f"{channel['largest_gap_seconds'] / 60:.0f} min"
        print(f"  {channel['channel']:<40} complete {ratio:>5}, largest gap {gap}")
    alarms = {name: count for name, count in quality["alarms_by_detector"].items() if count}
    print(f"  alarms: {alarms or 'none'}")

    traffic = api.readings.devices_traffic_get(args.device_uuid, range=args.range)
    print(f"\nTraffic over the last {traffic['range']}: {traffic['packets']} packet(s), heard {traffic['receptions']} time(s)")
    for port in traffic["ports"]:
        busiest = max(port["points"], key=lambda point: point["value"], default=None)
        peak = f", at most {busiest['value']} per {traffic['window']} ({busiest['time']})" if busiest else ""
        print(f"  {port['name']:<28} {port['packets']} packet(s){peak}")

    print("\nGateways that heard it over the air:")
    for gateway in traffic["gateways"]:
        # The node's total and each gateway's count can split a packet at the range's edges differently.
        share = f"{min(gateway['packets'] / traffic['packets'], 1):.0%}" if traffic["packets"] else "-"
        snr = "-" if gateway["snr_mean"] is None else f"{gateway['snr_mean']:.1f} dB"
        print(
            f"  {node_ids.to_hex(gateway['gateway_id']):<12} {gateway['packets']} packet(s) ({share}), "
            f"{gateway['direct_packets']} direct, mean direct SNR {snr}"
        )


if __name__ == "__main__":
    main()
