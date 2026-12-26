#!/usr/bin/env python
"""Check the bot process and job progress without calling Telegram."""

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from services.health import check_health


def main() -> int:
    healthy, reason = check_health(_ROOT / "data" / "health.json")
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
