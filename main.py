"""Sandbox entrypoint for predicted-forex-week-01.

The make.fun sandbox is offline and carries no secrets. Its whole job is
to copy the bind receipt, PREDICTED.json, from the repository mount
(/bot) to the output mount (/output) byte for byte. The live forex bot
is bot.py and runs on the entrant's own machine; nothing here trades.
"""

import os
import shutil
import sys
from pathlib import Path


def copy_bind_receipt(bot_dir: Path, output_dir: Path) -> Path:
    source = bot_dir / "PREDICTED.json"
    if not source.is_file():
        raise FileNotFoundError(f"PREDICTED.json not found in {bot_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    shutil.copyfile(source, destination)
    return destination


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        copy_bind_receipt(bot_dir, output_dir)
    except OSError as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
