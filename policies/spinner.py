#!/usr/bin/env python3
"""Trivial policy: spins on the spot, drives in circles and fires on a timer.

Useful as a punching bag and as a minimal template for the policy protocol.
"""
import json
import sys


def main():
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("type") == "end":
            break
        me, t = msg["you"], msg["t"]
        if not me["alive"]:
            action = {"heading": me["rot"], "throttle": 0, "fire": False}
        else:
            action = {
                "heading": me["rot"] + 0.6,   # always a bit ahead -> keeps turning
                "throttle": 1,
                "fire": (t % 0.9) < 0.06,
            }
        out.write(json.dumps(action) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
