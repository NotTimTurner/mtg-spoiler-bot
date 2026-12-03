# Day page checks

Offline checks for the "Tim's Day" artifact page. The page itself is private and is **not** in this repo:
build a test copy from a local copy of it. `day-page/out/` (the build output, which contains the page) is git-ignored.

## Editing the page: the routine

1. Read the live page with the artifacts tools (`list_files` / `read_file`, slug in the handoff doc) and save it,
   plus `recipes.json`, to a scratch folder. Keep an untouched copy as `index.orig.html`.
2. Make the change on `index.html` (a small patch script that fails unless each replacement matches exactly once works well).
3. Build and serve the test copies:

       node day-page/build.mjs <scratch>/index.html --old <scratch>/index.orig.html --out <scratch>/dp-out
       node day-page/serve.mjs <scratch>/dp-out

   `build.mjs` also stops with an error if any inline script doesn't parse (one syntax error blanks the whole page).
4. Open each scenario in a browser (the in-app browser works) and read the tab title: `PASS <scenario>` or
   `FAIL <scenario>: <what went wrong>`. Load a new URL for each one (add `?n=1`, `?n=2`, …): changing only the
   `#hash` doesn't reload the page.

       http://127.0.0.1:8765/page.html?n=1#off
       http://127.0.0.1:8765/page.html?n=2#auto      (reloads itself once; give it ~6 s)
       http://127.0.0.1:8765/page.html?n=3#undo
       http://127.0.0.1:8765/page.html?n=4#failsave
       http://127.0.0.1:8765/page.html?n=5#calfail

   `old.html` with the same scenarios shows what the live version does, for comparing.
5. Check the live version hasn't moved since step 1 (`list_files` sha256), then `publish_files` with that
   `base_version`, and compare the published sha256 with your file.

## Scenarios

| Hash | Fake data | Checks |
|---|---|---|
| `off` | Lift A logged this Monday; yesterday's STATS has 8,000 steps | Workout panel and Daily quest name the same workout (rotation on off days), six "Done with this move" buttons, Yesterday's steps say "2,000 short", no pedal row on Yesterday |
| `auto` | Every move of today's workout ticked; "another phone" posts the same DONE right after this one | One DONE posted, the extra copy deleted, the panel says the board has it; after a reload nothing is posted again |
| `undo` | Two DONE copies of today's lift on the calendar | Tapping the lift row's Done ✓ deletes both |
| `failsave` | Every tracker save fails | A caffeine tap goes back to 0 mg and the error shows |
| `calfail` | The Food Calendar and one personal calendar fail | Both failures are named above the Schedule |

The fake runtime (`fake-claude.js`) stands in for `claude.use("db")`, `claude.use("mcp")` (Google Calendar:
`list_events`, `create_event`, `delete_event`) and `claude.use("assets")`, and records every write in `window.__calls`.
All numbers in it are made up. The calendar ids it needs come from the page (`const BOT` / `const FOOD`) at build time.

## When a check fails after an intended change

Change `checks.js` in the same commit as the page change, and say why in the commit message. The checks look for
element ids and texts the page uses today (`#wk-title`, `#missions`, `#sched-err`, the "Which day to mark" tabs,
the Caffeine & pills panel's `data-mg` buttons).

CI (`.github/workflows/check.yml`) runs `selftest.mjs`, which tests `build.mjs` against a tiny made-up page.
