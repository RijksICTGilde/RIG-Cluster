"""Mint an RS256 JWT and print the matching public key, for measuring OpenBao's jwt auth.

Usage: mint_jwt.py --sub S --iss I --aud A [--ttl 3600] [--claim k=v]...
Writes the PEM public key to --pubkey-out and prints the token on stdout.
"""

import argparse
import json
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from joserfc import jwt
from joserfc.jwk import RSAKey


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sub", required=True)
    parser.add_argument("--iss", required=True)
    parser.add_argument("--aud", required=True)
    parser.add_argument("--ttl", type=int, default=3600)
    parser.add_argument("--claim", action="append", default=[])
    parser.add_argument("--pubkey-out", required=True)
    args = parser.parse_args()

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    now = int(time.time())
    claims: dict[str, object] = {
        "sub": args.sub,
        "iss": args.iss,
        "aud": args.aud,
        "iat": now,
        "nbf": now,
        "exp": now + args.ttl,
    }
    for raw in args.claim:
        name, _, value = raw.partition("=")
        claims[name] = value

    token = jwt.encode({"alg": "RS256"}, claims, RSAKey.import_key(private_pem))
    with open(args.pubkey_out, "wb") as handle:
        handle.write(public_pem)
    print(token)
    print(json.dumps(claims), file=sys.stderr)


if __name__ == "__main__":
    main()
