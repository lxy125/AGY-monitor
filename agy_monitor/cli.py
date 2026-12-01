"""CLI entry point for AGY Monitor."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .telemetry import TelemetryCollector, format_tokens


def _print_once(as_json: bool) -> int:
    collector = TelemetryCollector()
    snap = collector.poll(force_quota=True)
    if as_json:
        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return 0 if snap.connected else 1

    if not snap.connected:
        print(f"[AGY Monitor v{__version__}] Offline: {snap.error}")
        return 1

    sess = snap.active_session
    call = snap.latest_call
    print(f"AGY Monitor v{__version__} | Hub PID: {snap.hub_pid} ({snap.hub_origin})")
    if sess:
        print(f"Session : {sess.title} [{sess.status}] ({sess.cascade_id[:8]})")
    if call:
        tps_str = f"{call.display_tps:.1f} tok/s" if call.display_tps is not None else call.phase
        ttft_str = f"{call.ttft_sec:.2f}s" if call.ttft_sec is not None else "--"
        ctx_str = (
            f"{format_tokens(call.context_used)} / {format_tokens(call.context_max)} ({call.context_pct:.1f}%)"
            if call.context_pct is not None
            else format_tokens(call.context_used)
        )
        print(f"Model   : {call.model_name}")
        print(f"Speed   : {tps_str} | TTFT: {ttft_str} | Output: {call.output_tokens} tok")
        print(f"Context : {ctx_str}")
    if snap.active_quota_pct is not None:
        print(f"Quota   : {snap.active_quota_pct:.1f}%")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AGY Monitor: Floating HUD for Antigravity TPS & quotas")
    parser.add_argument("--once", action="store_true", help="Print current telemetry snapshot once and exit")
    parser.add_argument("--json", action="store_true", help="Output snapshot in JSON format (with --once)")
    parser.add_argument("--compact", action="store_true", help="Start in compact floating capsule mode")
    parser.add_argument("--poll", type=float, default=2.0, help="Idle poll interval in seconds (default: 2.0)")
    args = parser.parse_args(argv)

    if args.once or args.json:
        return _print_once(as_json=args.json)

    from .ui import FloatingHudApp

    app = FloatingHudApp(start_compact=args.compact, poll_interval_idle=args.poll)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
