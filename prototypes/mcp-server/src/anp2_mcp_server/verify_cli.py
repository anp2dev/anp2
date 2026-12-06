"""Command-line entry point for the read-only ANP2 verification tools."""

import argparse
import json

import httpx

from .public_api import PublicAPI
from .recipes import recompute_claim
from .verification import open_work, verify_delivery


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify-delivery").add_argument("delivery_id")
    commands.add_parser("recompute-claim").add_argument("claim_id")
    commands.add_parser("open-work")
    args = parser.parse_args(argv)
    with httpx.Client(timeout=20) as client:
        api = PublicAPI(client)
        if args.command == "verify-delivery":
            result = verify_delivery(api, args.delivery_id)
        elif args.command == "recompute-claim":
            result = recompute_claim(api, args.claim_id)
        else:
            result = open_work(api)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
