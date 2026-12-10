"""Write a server-side pilot roster by atomic rename inside its shared directory."""
import argparse
import base64
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys


WHITELIST = "AXONOS_WHITELISTED_WALLETS"


def whitelist(gate):
    if gate is None:
        raw = os.environ.get(WHITELIST, "")
    else:
        # Read just this variable from the already running gate. Keep it out of
        # arguments, logs and the issuer/vault container environments.
        raw = subprocess.run(
            ["docker", "exec", gate, "/usr/bin/python3", "-c",
             f"import os, sys; sys.stdout.write(os.environ.get('{WHITELIST}', ''))"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15, text=True,
        ).stdout
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subject-key", type=Path, required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--output", type=Path, required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--from-gate", metavar="CONTAINER", help=f"Read {WHITELIST} from the running gate")
    source.add_argument("--from-env", action="store_true", help=f"Read {WHITELIST} from this process")
    parser.add_argument("wallet", nargs="*")
    args = parser.parse_args()
    if (args.from_gate or args.from_env) and args.wallet:
        parser.error("Choose one wallet source")
    if args.origin == "https://app.axonos.io" and not args.from_gate:
        parser.error("Use --from-gate for the public pilot")
    key = args.subject_key.read_bytes()
    if len(key) != 32 or not re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]+)?", args.origin):
        parser.error("Expected a 32-byte subject key and canonical HTTPS origin")
    source_failed = False
    try:
        wallets = whitelist(args.from_gate) if args.from_gate or args.from_env else set(args.wallet)
        if len(wallets) > 256 or any(not re.fullmatch(r"0x[0-9a-fA-F]{40}", w) for w in wallets):
            raise ValueError("Invalid roster")
    except (OSError, ValueError, subprocess.SubprocessError):
        if not args.from_gate and not args.from_env:
            parser.error("Expected at most 256 explicit wallet addresses")
        # A failed refresh must revoke the previous projection, too.
        wallets = set()
        source_failed = True
    roster = set()
    for wallet in wallets:
        subject = hmac.digest(key, (args.origin + "\0" + wallet.lower()).encode(), "sha256")
        roster.add(base64.urlsafe_b64encode(subject).rstrip(b"=").decode())
    with tempfile.NamedTemporaryFile(mode="w", dir=args.output.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(sorted(roster), f)
            f.write("\n")
            f.flush()
            os.fchmod(f.fileno(), 0o444)
            os.fsync(f.fileno())
            os.replace(tmp, args.output)
            directory = os.open(args.output.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)
    if source_failed:
        sys.exit("Wallet source unavailable or invalid; published an empty pilot roster")
    print(f"Published {len(roster)} pilot wallet(s)")


if __name__ == "__main__":
    main()
