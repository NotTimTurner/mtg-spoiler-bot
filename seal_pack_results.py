#!/usr/bin/env python3
"""
Builds pack_results.enc for video_bot.py's Pack a Day scoreboard. Runs on Tim's PC, where
the editing folder is, each time new packs are cut:

    py -3 seal_pack_results.py "C:\\Users\\tturn\\Videos\\Channel Templates\\packaday"

Reads every padNNN folder's cut.json (pack value, price paid, box progress) and cue_sheet.txt
(best card), and encrypts the lot with GAME_STATE_KEY, taken from the environment or, on
Windows, the saved user variable. The results cover packs that haven't aired yet, so only
the encrypted file is ever committed. Never prints the key.
"""
import json
import os
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "pack_results.enc"
BEST_RE = re.compile(r"^Best card: (.+) \$([\d.]+)\s+->", re.M)
MAX_PACK = 900        # pad901 and up are test cuts


def game_key():
    key = os.environ.get("GAME_STATE_KEY", "").strip()
    if not key and sys.platform == "win32":
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as env_key:
            key = winreg.QueryValueEx(env_key, "GAME_STATE_KEY")[0].strip()
    return key or sys.exit("GAME_STATE_KEY not set")


def read_pack(folder):
    """One pack's result, or None when the folder isn't a finished cut of a numbered pack."""
    cut_file, cue_file = folder / "cut.json", folder / "cue_sheet.txt"
    if not (cut_file.exists() and cue_file.exists()):
        return None
    cut = json.loads(cut_file.read_text(encoding="utf-8"))
    best = BEST_RE.search(cue_file.read_text(encoding="utf-8"))
    if not (best and cut.get("paid") and cut.get("box")):
        return None
    box = cut["box"]
    return {"pack": int(folder.name[3:]), "set": box["short"].title(), "paid": cut["paid"],
            "value": round(cut["value"], 2), "best": best.group(1), "best_price": float(best.group(2)),
            "box": {k: box[k] for k in ("box", "pack_in_box", "box_packs", "cost", "pulled")}}


def collect(root):
    packs = {}
    for folder in sorted(Path(root).glob("pad[0-9][0-9][0-9]")):
        result = read_pack(folder) if int(folder.name[3:]) < MAX_PACK else None
        if result:
            packs[str(result["pack"])] = result
    return packs


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    from cryptography.fernet import Fernet
    packs = collect(sys.argv[1])
    if not packs:
        sys.exit("No finished packs found; pack_results.enc not changed")
    OUT.write_bytes(Fernet(game_key().encode()).encrypt(json.dumps(packs, ensure_ascii=False).encode()) + b"\n")
    print(f"Sealed {len(packs)} packs: {', '.join(packs)}")


if __name__ == "__main__":
    main()
