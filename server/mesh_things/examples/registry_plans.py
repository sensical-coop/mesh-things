#!/usr/bin/env python3
"""See the plans, your own plan and usage, and ask for a higher plan.

With a superuser's key, also list and decide plan requests, and grant or revoke an
owner's plan, with limits of their own where agreed. Prices are agreed and billed with
the cooperative directly; the API only records the plan.
"""
import argparse
import os
import sys

from mesh_things.client import MeshThings

API_URL = os.environ.get("MESH_THINGS_URL", "http://localhost")


def show_plan(plan: dict) -> None:
    limits, usage = plan["limits"], plan["usage"]
    print(f"Plan: {plan['plan']['name']}" + ("  (unlimited: superuser)" if plan["unlimited"] else ""))
    if not plan["limits_enabled"]:
        print("This instance does not limit accounts.")
    for kind in ("meshes", "active_devices", "sources", "sinks"):
        limit = "unlimited" if limits[kind] is None else limits[kind]
        print(f"  {kind.replace('_', ' '):15} {usage[kind]} of {limit}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-key", default=os.environ.get("MESH_THINGS_API_KEY"))
    parser.add_argument("--list", action="store_true", help="list the plans and their limits")
    parser.add_argument("--request", metavar="PLAN", help="ask for this plan (with --reason)")
    parser.add_argument("--reason", help="what the plan is for, shown to superusers")
    parser.add_argument("--requests", action="store_true", help="superusers: list pending plan requests")
    parser.add_argument("--approve", metavar="REQUEST_ID", help="superusers: approve a request")
    parser.add_argument("--reject", metavar="REQUEST_ID", help="superusers: reject a request")
    parser.add_argument("--note", default="", help="note for a decision or a grant, shown to the owner")
    parser.add_argument("--owner-id", help="superusers: the owner to grant a plan to, or revoke it from")
    parser.add_argument("--grant", metavar="PLAN", help="superusers: put --owner-id on this plan")
    parser.add_argument("--max-devices", type=int, help="with --grant, active devices for this owner alone")
    parser.add_argument("--revoke", action="store_true", help="superusers: return --owner-id to Free")
    args = parser.parse_args()
    if not args.api_key:
        sys.exit("Pass --api-key or set MESH_THINGS_API_KEY")
    api = MeshThings(API_URL, args.api_key)

    if args.list:
        for plan in api.plans.list():
            limits = [plan[f"max_{k}"] for k in ("meshes", "active_devices", "sources", "sinks")]
            shown = ["unlimited" if v is None else v for v in limits]
            print(f"{plan['code']:8} {plan['name']:8} meshes {shown[0]}, devices {shown[1]}, "
                  f"sources {shown[2]}, sinks {shown[3]}")
    elif args.request:
        if not args.reason:
            sys.exit("Pass --reason with --request")
        made = api.owners.me_plan_request_create(body={"plan": args.request, "reason": args.reason})
        print(f"Asked for {made['plan_name']}: {made['status']}")
    elif args.requests:
        for req in api.plan_requests.list():
            print(f"{req['id']}  {req['owner_email']} wants {req['plan']}: {req['reason']}")
    elif args.approve or args.reject:
        decided = api.plan_requests.update(
            args.approve or args.reject, body={"decision": "approve" if args.approve else "reject", "note": args.note}
        )
        print(f"{decided['owner_email']}: {decided['plan']} {decided['status']}")
    elif args.grant or args.revoke:
        if not args.owner_id:
            sys.exit("Pass --owner-id with --grant or --revoke")
        if args.revoke:
            api.owners.plan_delete(args.owner_id)
            print("Revoked: the account is on Free")
        else:
            show_plan(api.owners.plan_update(
                args.owner_id, body={"plan": args.grant, "max_active_devices": args.max_devices, "note": args.note}
            ))
    else:
        show_plan(api.owners.me_plan_get())


if __name__ == "__main__":
    main()
