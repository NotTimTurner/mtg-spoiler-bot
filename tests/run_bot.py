#!/usr/bin/env python3
"""
Dry-run a bot locally against the saved sample responses in tests/fixtures.
Nothing touches the network or Discord, and the repo's state files aren't changed
(each run works in a throwaway copy).

    python tests/run_bot.py arena          # DRY_RUN=1: print what would be posted
    python tests/run_bot.py arena --live   # also go through the posting code (fake webhooks)
    python tests/run_bot.py all

Bots: spoiler, deals, arena, mtgcompare, pogo, free_games, rss, price, hub, game
"""
import json
import sys

from harness import run_bot
from scenarios import SCENARIOS


def show(name, live):
    sc = SCENARIOS[name]()
    r = run_bot(sc["script"], sc["routes"], sc["env"], sc.get("files"), sc.get("delete", ()),
                dry=not live, extra_files=sc.get("extra_files"))
    print(f"===== {name} ({'fake webhooks' if live else 'DRY_RUN'}) =====")
    print(r.stdout.rstrip())
    if live:
        print(f"--- {len(r.posts)} Discord request(s)")
        for c in r.posts:
            print(f"{c.method} {c.url.split('/test-')[-1]}  {json.dumps(c.json, ensure_ascii=False)[:300]}")
        print("--- state files changed:", ", ".join(r.files) or "none")
    if r.raised:
        print(f"!!! raised {r.raised}")
    print()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    live = "--live" in sys.argv
    if not args or args[0] not in [*SCENARIOS, "all"]:
        print(__doc__)
        sys.exit(2)
    for name in (SCENARIOS if args[0] == "all" else args):
        show(name, live)


if __name__ == "__main__":
    main()
