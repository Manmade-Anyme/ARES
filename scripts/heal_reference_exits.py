"""Close option trades whose recorded stop never finalized in Supabase.

A market stop is independent of broker execution: 0-lot / reference-only
setups that recorded an exit trigger in ``option_trailing`` must still move
``active_trades`` and ``trade_analytics`` to their terminal state. This tool
reuses the running PositionManager lifecycle writer, so accounting legs,
weighted points, revision, and the alert outbox stay canonical.

Dry run by default:

    python scripts/heal_reference_exits.py
    python scripts/heal_reference_exits.py --apply
    python scripts/heal_reference_exits.py --apply --grace-seconds 120
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

REPOSITORY_ROOT = str(Path(__file__).resolve().parents[1])
if REPOSITORY_ROOT not in sys.path:
    sys.path.insert(0, REPOSITORY_ROOT)


async def _run(args) -> int:
    from config import settings
    from position_manager import PositionManager

    if not settings.supabase_url or not settings.supabase_key:
        print("SUPABASE_URL / SUPABASE_KEY are not configured")
        return 2
    if not getattr(settings, "supabase_service_role_key", ""):
        print("SUPABASE_SERVICE_ROLE_KEY is required for lifecycle repair")
        return 2

    manager = PositionManager()
    try:
        if not manager.is_initialized:
            # Never report "nothing to heal" when the read itself failed.
            print("PositionManager could not load active trades; re-run when Supabase is reachable")
            return 3
        healed = await manager.heal_stranded_option_exits(
            apply=args.apply, grace_seconds=args.grace_seconds)
        if healed:
            print(f"{'closed' if args.apply else 'would close'} {len(healed)} trade(s):")
            for trade_id, reason in healed:
                print(f"  {trade_id} -> {reason}")
        else:
            print("No stranded reference exits found")
        if args.apply:
            await manager.flush_pending_trade_updates(timeout=30.0)
        return 0
    finally:
        await manager.flush_pending_trade_updates(timeout=15.0)


def main() -> int:
    from position_manager import _STRANDED_EXIT_GRACE_SECONDS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="write the repair (default is a dry run)")
    parser.add_argument("--grace-seconds", type=int, default=_STRANDED_EXIT_GRACE_SECONDS,
                        help="minimum age of the recorded trigger "
                             f"(default: {_STRANDED_EXIT_GRACE_SECONDS})")
    args = parser.parse_args()
    if args.grace_seconds < 0:
        parser.error("--grace-seconds must be non-negative")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
