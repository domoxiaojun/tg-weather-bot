#!/usr/bin/env python
"""Check the bot process and job progress without calling Telegram."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.health import check_health


def main() -> int:
    healthy, reason = check_health(Path("data/health.json"))
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
