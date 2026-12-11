#!/usr/bin/env python3
"""Offline replay of a solo/harness log against a policy file.

Feeds the recorded observations back through a policy so a change can be
judged without starting the game: how often it moves, how often it fires, and
above all what it does in the last moments before each recorded death.

    python3 scripts/replay.py --log /tmp/solo.jsonl --policy policies/baseline.py
"""
import argparse
import importlib.util
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load_policy(path):
    spec = importlib.util.spec_from_file_location("policy_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name in dir(mod):
        obj = getattr(mod, name)
        if (isinstance(obj, type) and hasattr(obj, "step") and name[0].isupper()
                and obj.__module__ == mod.__name__):
            return obj()
    raise SystemExit("no policy class with .step() in %s" % path)


def build_obs(row, me_id, tick):
    # Logs recorded before the adapter started reporting the tank's facing hold
    # the raw sprite rotation, which is a further +90 degrees; newer logs carry
    # `rawRot` and already report the facing.
    raw = any("rawRot" in t for t in row["tanks"])
    tanks = [dict(t) if raw else dict(t, rot=t["rot"] - math.pi / 2)
             for t in row["tanks"]]
    me = next(t for t in tanks if t["id"] == me_id)
    you = dict(me)
    you["channel"] = "mouse"
    you["canReverse"] = True
    return {"type": "obs", "tick": tick, "t": row["t"], "round": row["round"],
            "reset": False, "you": you, "tanks": tanks,
            "projectiles": row["projectiles"], "walls": row["walls"],
            "map": row["map"], "maze": row.get("maze"), "scores": {}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--policy", required=True)
    ap.add_argument("--me", default=None, help="player id we control (default: guessed)")
    ap.add_argument("--show", type=int, default=8, help="ticks printed before each death")
    args = ap.parse_args()

    rows = [json.loads(l) for l in open(args.log)]
    me_id = args.me
    if not me_id:
        # the tank whose rotation tracks the commanded heading is ours
        err = {}
        for a, b in zip(rows, rows[1:]):
            if a["round"] != b["round"]:
                continue
            for t in a["tanks"]:
                d = (a["action"]["heading"] - t["rot"] + math.pi) % (2 * math.pi) - math.pi
                err.setdefault(t["id"], []).append(abs(d))
        me_id = min(err, key=lambda k: sorted(err[k])[len(err[k]) // 2])
    print("we are", me_id)

    bot = load_policy(args.policy)
    rounds = {}
    for r in rows:
        rounds.setdefault(r["round"], []).append(r)

    throttle = {0: 0, 1: 0, -1: 0}
    fires = 0
    deaths = 0
    for rnd, rs in rounds.items():
        bot.reset()
        acts = []
        for i, row in enumerate(rs):
            obs = build_obs(row, me_id, i)
            obs["reset"] = (i == 0)
            try:
                a = bot.step(obs)
            except Exception as exc:
                a = {"heading": obs["you"]["rot"], "throttle": 0, "fire": False,
                     "error": repr(exc)}
            acts.append(a)
            throttle[a["throttle"]] += 1
            fires += bool(a.get("fire"))
        me = [t for t in rs[-1]["tanks"] if t["id"] == me_id][0]
        if not me["alive"]:
            deaths += 1
            idx = next(i for i, row in enumerate(rs)
                       if not [t for t in row["tanks"] if t["id"] == me_id][0]["alive"])
            print("-- death in %s at tick %d/%d" % (rnd, idx, len(rs)))
            for j in range(max(0, idx - args.show), idx + 1):
                row, a = rs[j], acts[j]
                m = [t for t in row["tanks"] if t["id"] == me_id][0]
                near = [(round(b["x"]), round(b["y"]), round(b["vx"]), round(b["vy"]))
                        for b in row["projectiles"]
                        if math.hypot(b["x"] - m["x"], b["y"] - m["y"]) < 200]
                print("   %3d pos %4d %4d rot %5.2f act %s near %s"
                      % (j, m["x"], m["y"], m["rot"],
                         {k: (round(v, 2) if isinstance(v, float) else v)
                          for k, v in a.items()}, near))
    n = len(rows)
    print("ticks %d  still %.0f%%  fwd %.0f%%  rev %.0f%%  fire %d  deaths %d/%d rounds"
          % (n, 100.0 * throttle[0] / n, 100.0 * throttle[1] / n,
             100.0 * throttle[-1] / n, fires, deaths, len(rounds)))


if __name__ == "__main__":
    main()
