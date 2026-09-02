"""Curator CLI — shepherd curator run --user <id> (Phase 1 Batch 2).

周期运行 ProfileCurator 检查共享层升级/降级。
"""

import argparse
import os
import sys

from ..memory.profile_builder import ProfileCurator
from ..memory_backend import ImprintBackend


def register_curator_subparser(subparsers):
    """Register 'curator' subcommand."""
    curator_p = subparsers.add_parser("curator", help="Profile curator management")
    curator_p.add_argument("action", choices=["run"], default="run",
                          help="Action: run (execute curation cycle)")
    curator_p.add_argument("--user", required=True, help="User ID to curate")
    curator_p.add_argument("--db", default=None,
                          help="Database path (default: ~/.shepherd/data/memory.db)")
    curator_p.add_argument("--upgrade-threshold", type=int, default=2,
                          help="Min facets to upgrade to shared (default: 2)")
    curator_p.add_argument("--downgrade-days", type=int, default=90,
                          help="Days without multi-facet evidence to downgrade (default: 90)")


def handle_curator_command(args) -> int:
    """Execute curator run (synchronous — SQLite operations only)."""
    db_path = args.db or os.path.expanduser("~/.shepherd/data/memory.db")

    if not os.path.isfile(db_path):
        print(f"Error: database not found at {db_path}", file=sys.stderr)
        return 1

    backend = ImprintBackend(db_path)
    curator = ProfileCurator(
        backend,
        upgrade_threshold=args.upgrade_threshold,
        downgrade_days=args.downgrade_days,
    )

    try:
        # ProfileCurator methods use only sync SQLite — safe to call directly
        # We bypass the async wrapper since there's no real I/O
        import asyncio
        result = asyncio.new_event_loop().run_until_complete(curator.run(args.user))
        print(f"Curator run for user {args.user}:")
        print(f"  Upgraded to shared: {len(result.upgraded)} traits")
        for u in result.upgraded:
            print(f"    + {u['trait_key']}: {u['trait_value']} "
                  f"(from {u.get('from_facets', '?')} facets)")
        print(f"  Downgraded from shared: {len(result.downgraded)} traits")
        for d in result.downgraded:
            print(f"    - {d['trait_key']}: {d['trait_value']} "
                  f"(fresh_facets: {d.get('fresh_facets', 0)})")
        if not result.upgraded and not result.downgraded:
            print("  No changes needed.")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
