#!/usr/bin/env python3
"""
Keeps game_state.json (health, sleep, weight and money data) out of the public repo:
only game_state.enc, encrypted with Fernet (AES + HMAC, from the `cryptography`
package), is committed. The key is the GAME_STATE_KEY repo secret.

    python3 state_crypt.py unlock         game_state.enc -> game_state.json (start of a run)
    python3 state_crypt.py lock           game_state.json -> game_state.enc (before committing)
    python3 state_crypt.py show [FILE]    print (or write to FILE) the decrypted state, e.g. for the Day page
    python3 state_crypt.py newkey         print a fresh key to store as GAME_STATE_KEY

Without GAME_STATE_KEY, unlock and lock do nothing, so the workflow keeps working as
before until the secret exists. A wrong key or a damaged file stops with an error
instead of starting the game over from an empty state. Never prints the key.
"""
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAIN = HERE / "game_state.json"
LOCKED = HERE / "game_state.enc"


def fernet():
    key = os.environ.get("GAME_STATE_KEY", "").strip()
    if not key:
        return None
    from cryptography.fernet import Fernet  # only needed once the secret exists
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        sys.exit("GAME_STATE_KEY isn't a valid key (make one with: python3 state_crypt.py newkey)")


def decrypt(f):
    from cryptography.fernet import InvalidToken
    try:
        return f.decrypt(LOCKED.read_bytes().strip())
    except InvalidToken:
        sys.exit("game_state.enc can't be decrypted: wrong GAME_STATE_KEY or a damaged file. "
                 "Stopping so the game isn't restarted from an empty state.")


def unlock():
    f = fernet()
    if f is None:
        if LOCKED.exists() and not PLAIN.exists():
            sys.exit("GAME_STATE_KEY isn't set, so game_state.enc can't be opened. "
                     "Stopping so the game isn't restarted from an empty state.")
        print("GAME_STATE_KEY not set; using game_state.json as is")
        return
    if not LOCKED.exists():
        if PLAIN.exists():
            print("No game_state.enc yet; using the current game_state.json (it gets encrypted at the end of this run)")
        else:
            print("No game state yet")
        return
    data = decrypt(f)
    json.loads(data)  # must be valid JSON before anything uses it
    PLAIN.write_bytes(data)
    print(f"Unlocked game state ({len(data):,} bytes)")


def lock():
    f = fernet()
    if f is None:
        print("GAME_STATE_KEY not set; game_state.json stays unencrypted")
        return
    if not PLAIN.exists():
        print("No game_state.json to lock")
        return
    data = PLAIN.read_bytes()
    json.loads(data)
    # Fernet output differs every time, so only rewrite when the state really changed
    # (otherwise every run would make a commit).
    if LOCKED.exists() and hashlib.sha256(decrypt(f)).digest() == hashlib.sha256(data).digest():
        print("Game state unchanged; game_state.enc kept")
        return
    LOCKED.write_bytes(f.encrypt(data) + b"\n")
    print(f"Locked game state ({len(data):,} bytes)")


def show(target=None):
    f = fernet()
    if f is None:
        sys.exit("GAME_STATE_KEY not set")
    data = decrypt(f)
    if target:
        Path(target).write_bytes(data)
    else:
        sys.stdout.write(data.decode("utf-8"))


def newkey():
    from cryptography.fernet import Fernet
    print(Fernet.generate_key().decode())


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "unlock":
        unlock()
    elif cmd == "lock":
        lock()
    elif cmd == "show":
        show(argv[2] if len(argv) > 2 else None)
    elif cmd == "newkey":
        newkey()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
