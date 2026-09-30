from __future__ import annotations

import argparse
import os
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--display-name", required=True)
    parser.add_argument("--runner-label", required=True)
    parser.add_argument("--tier", choices=("required", "optional"), required=True)
    args = parser.parse_args()

    summary = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary:
        return 0

    audio = os.getenv("METRO_MOBILE_EXERCISE_AUDIO", "0")
    lines = [
        f"### {args.tier.title()} mobile live E2E — {args.display_name}",
        f"- Runner: {args.runner_label}",
        f"- Real-device contour: {args.target}",
        "- Telegram / VK / MAX",
        f"- Audio journey requested: {audio}",
        "- No screenshots, video, chat exports or credentials uploaded",
        "- No real-money checkout/refund automation",
        "",
    ]
    with Path(summary).open("a", encoding="utf-8") as stream:
        stream.write("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
