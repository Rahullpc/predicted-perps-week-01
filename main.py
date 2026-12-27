#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-perps-week-01 (Selat Arus Perps).

The live bot runs on the entrant's own infrastructure during the race
window (see python/bot.py); make.fun scores the signed performance window
read directly from predicted.gg. The only thing this sandbox program does
is copy the bind receipt PREDICTED.json from /bot to /output, byte for
byte, so the grader can verify the bound agent. It writes nothing into
the bot folder and needs no network and no secrets.

BOT_DIR / OUTPUT_DIR exist only so the copy can be exercised locally
against dummy folders; in the sandbox both keep their defaults.
"""

from __future__ import annotations

import os
import shutil
import sys


def main() -> int:
    bot_dir = os.environ.get("BOT_DIR", "").strip() or "/bot"
    output_dir = os.environ.get("OUTPUT_DIR", "").strip() or "/output"
    source = os.path.join(bot_dir, "PREDICTED.json")
    destination = os.path.join(output_dir, "PREDICTED.json")
    if not os.path.isfile(source):
        print(f"PREDICTED.json not found at {source}", file=sys.stderr)
        return 1
    os.makedirs(output_dir, exist_ok=True)
    shutil.copyfile(source, destination)
    print(f"copied {source} -> {destination} "
          f"({os.path.getsize(destination)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
