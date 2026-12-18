"""CLI audit-log hash chain verification tool (python -m policy_gateway.verify_audit)."""

import argparse
import json
import sys

from policy_gateway.main import verify_audit_chain


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Aegis Policy Gateway audit_log hash chain integrity")
    parser.add_argument("--db", default=None, help="Optional path to SQLite audit DB")
    args = parser.parse_args()
    res = verify_audit_chain(db_path=args.db)
    print(json.dumps(res, indent=2))
    return 0 if res.get("valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
