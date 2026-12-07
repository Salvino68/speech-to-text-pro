"""
Mission Control signing tool — runs on the Mission Control side ONLY.

The Capability Center never calls this module and never sees the private key.
It exists so that Mission Control has a defined, offline way to produce the
Ed25519 signature the Center verifies.

    # once: create the key pair, keep the private key with Mission Control
    python3 -m hermes_cap.approval.mc_sign_cli keygen /sicherer/pfad/mc_private.key
    # -> prints the PUBLIC key; configure it for the Center (HERMES_MC_PUBLIC_KEY)

    # per approval: sign what the Center shows under "Freigabe durch Mission Control"
    python3 -m hermes_cap.approval.mc_sign_cli sign /sicherer/pfad/mc_private.key \
        <cap_id> <version> <manifest_hash>
    # -> prints approved_at and the signature to paste into the Center
"""

import os
import sys
from datetime import datetime, timezone

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hermes_cap.approval.gate import ApprovalGate


def main(argv) -> int:
    if len(argv) == 3 and argv[1] == "keygen":
        path = argv[2]
        if os.path.exists(path):
            print(f"{path} existiert bereits - wird nicht ueberschrieben", file=sys.stderr)
            return 1
        key = ApprovalGate.generate_mc_key()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(key.hex() + "\n")
        print("Oeffentlicher Schluessel (fuer HERMES_MC_PUBLIC_KEY):")
        print(ApprovalGate.get_public_key_bytes(key).hex())
        return 0
    if len(argv) == 6 and argv[1] == "sign":
        with open(argv[2]) as fh:
            key = bytes.fromhex(fh.read().strip())
        cap_id, version, manifest_hash = argv[3:6]
        approved_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        msg = ApprovalGate._approval_message(cap_id, version, approved_at, manifest_hash)
        sig = Ed25519PrivateKey.from_private_bytes(key).sign(msg)
        print(f"approved_at: {approved_at}")
        print(f"signatur:    {sig.hex()}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
