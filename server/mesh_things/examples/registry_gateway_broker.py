#!/usr/bin/env python3
"""Show the MQTT settings to enter in the Meshtastic app for a gateway.

With a mesh, it shows the login that mesh's gateways use, and --create makes one. Running
it with --create again replaces the password and disconnects the mesh's gateways. Without
a mesh, it shows the login every gateway shares. The password stays hidden unless you
pass --show-password.
"""
import argparse
import os
import sys

from mesh_things.client import Conflict, MeshThings, NotFound

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"))
    parser.add_argument("--mesh-id", default=os.environ.get("MESH_ID"), help="mesh whose login to show")
    parser.add_argument("--create", action="store_true", help="create the mesh's login, or replace its password")
    parser.add_argument("--show-password", action="store_true", help="print the password instead of hiding it")
    args = parser.parse_args()

    if not args.api_key:
        sys.exit("Please pass --api-key or set MESH_THINGS_API_KEY. You can create a key in the console, in your profile.")
    if args.create and not args.mesh_id:
        sys.exit("Please pass --mesh-id or set MESH_ID to create a login.")
    client = MeshThings(API_URL, args.api_key)
    try:
        if args.create:
            broker = client.meshes.gateway_broker_create(args.mesh_id)
        elif args.mesh_id:
            broker = client.meshes.gateway_broker_get(args.mesh_id)
        else:
            broker = client.owners.me_gateway_broker_get()
    except (Conflict, NotFound) as e:
        sys.exit(str(e))

    print(f"Server address:  {broker['host']}:{broker['port']}")
    print(f"TLS:             {'on' if broker['tls'] else 'off'}")
    print(f"Username:        {broker['username']}")
    print(f"Password:        {broker['password'] if args.show_password else '(hidden, pass --show-password)'}")
    print("Then turn on uplink for the mesh's channel, and leave the root topic at its default.")


if __name__ == "__main__":
    main()
