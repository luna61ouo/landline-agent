"""Development only: place one call directly, WITHOUT approval.

  LANDLINE_DEV_CALL=1 python tools/dev_call.py config.toml NUMBER brief.md [max_sec]

It reads the hub token itself, so it can only run where that file is
readable; never make the hub token readable by an AI's account.  The call is
recorded with permit "dev", so it never looks like an allowlisted one.
"""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from landline_agent import config as config_mod  # noqa: E402
from landline_agent.domain import authorization as az  # noqa: E402
from landline_agent.domain.call_request import ValidatedCallRequest, validate  # noqa: E402
from landline_agent.engine.call import place_call  # noqa: E402


async def main():
    if os.environ.get("LANDLINE_DEV_CALL") != "1":
        sys.exit("dev_call skips approval; set LANDLINE_DEV_CALL=1 if you really mean it")
    cfg = config_mod.load(sys.argv[1])
    req = validate({"number": sys.argv[2], "brief": Path(sys.argv[3]).read_text(encoding="utf-8"),
                    "label": "dev test", "purpose": "development call",
                    "max_sec": int(sys.argv[4]) if len(sys.argv) > 4 else 60})
    if not isinstance(req, ValidatedCallRequest):
        sys.exit(f"invalid: {req.errors}")
    permit = az.for_developer(req.number)
    log = await place_call(cfg, permit, req)
    print((log.dir / "transcript.txt").read_text(encoding="utf-8"))
    m = log.meta
    print(f"\n{m['duration_sec']} s | {m['end_reason']}/{m['ended_by']} | latency {m['latency_sec']} | ${m['cost_usd_rough']} | {log.dir}")


asyncio.run(main())
