# Tests

Everything runs offline: HTTP is answered from `fixtures/`, webhooks are fake, and each
bot runs in a throwaway copy of the repo, so no state file here changes and nothing is
ever posted to Discord. No packages to install.

Run everything (on Windows use `py -3` instead of `python`):

    python -m unittest discover -s tests

Dry-run one bot (or `all`) against the saved responses and see what it would post:

    python tests/run_bot.py arena
    python tests/run_bot.py all --live    # go through the posting code too, against fake webhooks

| File | What it covers |
|---|---|
| `test_parsing.py` | MTGCompare regexes (both page layouts), Scryfall bulk files (JSON Lines and the old array), placeholder images, alt-art detection, RSS/Atom, Arena Gold/Gems, Drive queue, Pokémon names |
| `test_bots.py` | each bot end to end: what it posts, where, and what state it saves; thread re-creation; rate limits; dry runs post nothing |
| `test_health.py` | healthcheck limits, alert once per problem, heartbeats from the bots |
| `test_video_bot.py` | YouTube alerts, lore order and scoreboard cards, API-to-RSS fallback, no unaired packs shown, sealing pack results |
| `test_botkit.py` | secret scrubbing in logs, webhook and thread helpers, state file formats |

Fixtures are synthetic. Times in them are written like `{{now-3h}}` or `{{now+2d|date}}`
so they never go stale (see `harness.py`). To capture a fresh sample from a site, save
the response into `fixtures/` and remove anything personal before committing.

`tzfallback.py` only matters on Python installs without a time-zone database (Windows
without the `tzdata` package); GitHub's runners don't need it.
