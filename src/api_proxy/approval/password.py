"""The approval page's password, kept only as a scrypt hash.

The proxy reads the hash from the APPROVAL_PASSWORD_HASH environment variable and
never holds the password itself, so whoever can read the proxy's environment
still cannot log in to the approval page. The operator makes the hash with the
``api-proxy-approval-password`` command, which prompts for the password twice and
prints one ``APPROVAL_PASSWORD_HASH=...`` line.

Format: ``scrypt:<n>:<r>:<p>:<salt>:<hash>``, salt and hash in unpadded base64url.
It has no ``$``: Docker Compose interpolates ``$NAME`` in .env values, which would
corrupt the usual ``$``-separated form.
"""

import argparse
import base64
import binascii
import hashlib
import hmac
import re
import secrets
import sys
from getpass import getpass

PASSWORD_HASH_ENV = "APPROVAL_PASSWORD_HASH"
MIN_PASSWORD_LENGTH = 12

DEFAULT_N = 2**15
DEFAULT_R = 8
DEFAULT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32

# Bounds on a hash read from the environment, so a mistyped value cannot make each
# login allocate gigabytes, or fail at every login instead of at startup.
MAX_N = 2**20
MAX_R = 16
MAX_P = 4
MAX_SCRYPT_BYTES = 256 * 1024 * 1024  # scrypt uses about 128 * r * n bytes

_B64 = re.compile(r"[A-Za-z0-9_-]+")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    if not _B64.fullmatch(text):
        raise ValueError("salt or hash is not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("salt or hash is not base64url") from None


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=dklen,
        maxmem=2 * 128 * r * n + 1024 * 1024,
    )


def hash_password(
    password: str,
    *,
    n: int = DEFAULT_N,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
    salt: bytes | None = None,
) -> str:
    """Hash a password into the APPROVAL_PASSWORD_HASH format."""
    salt = secrets.token_bytes(SALT_BYTES) if salt is None else salt
    key = _scrypt(password, salt, n, r, p, KEY_BYTES)
    return f"scrypt:{n}:{r}:{p}:{_b64encode(salt)}:{_b64encode(key)}"


def parse_password_hash(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    """
    -> (n, r, p, salt, key). Raises ValueError for anything else; the message never
    contains the value, which is a secret's hash.
    """
    parts = encoded.strip().split(":")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError(f"{PASSWORD_HASH_ENV} is not in the scrypt:n:r:p:salt:hash form")
    try:
        n, r, p = (int(x) for x in parts[1:4])
    except ValueError:
        raise ValueError(f"{PASSWORD_HASH_ENV} has a non-numeric scrypt parameter") from None
    if n < 2 or n & (n - 1) or n > MAX_N or not 1 <= r <= MAX_R or not 1 <= p <= MAX_P:
        raise ValueError(f"{PASSWORD_HASH_ENV} has scrypt parameters out of range")
    # Parameters OpenSSL refuses (n must be below 2**(16r)), or that would cost more
    # than MAX_SCRYPT_BYTES per login, fail here at startup, not at each login.
    if 128 * r * n > MAX_SCRYPT_BYTES or n >= 2 ** (16 * r):
        raise ValueError(f"{PASSWORD_HASH_ENV} has scrypt parameters this proxy won't run")
    salt, key = _b64decode(parts[4]), _b64decode(parts[5])
    if not salt or not key:
        raise ValueError(f"{PASSWORD_HASH_ENV} has an empty salt or hash")
    # A paste cut short would otherwise give a shorter key, which verify would match
    # against a shorter derivation: a one-byte key lets 1 in 256 wrong passwords in.
    if len(salt) < SALT_BYTES or len(key) != KEY_BYTES:
        raise ValueError(f"{PASSWORD_HASH_ENV} has a salt or hash of the wrong length (cut short?)")
    return n, r, p, salt, key


def verify_password(password: str, encoded: str) -> bool:
    """True when the password matches the hash. A malformed hash matches nothing."""
    try:
        n, r, p, salt, key = parse_password_hash(encoded)
    except ValueError:
        return False
    return hmac.compare_digest(_scrypt(password, salt, n, r, p, len(key)), key)


def main(argv: list[str] | None = None) -> int:
    """api-proxy-approval-password: prompt twice, print the env line."""
    parser = argparse.ArgumentParser(
        prog="api-proxy-approval-password",
        description="Make the APPROVAL_PASSWORD_HASH value for the approval page's login. "
        "Prompts for the password (not echoed) and prints one line for the proxy's "
        "environment. The password is never printed.",
    )
    parser.parse_args(argv)
    first = getpass("Approval page password: ")
    second = getpass("Again: ")
    if first != second:
        print("The two entries did not match; nothing was printed.", file=sys.stderr)
        return 1
    if len(first) < MIN_PASSWORD_LENGTH:
        print(
            f"Use at least {MIN_PASSWORD_LENGTH} characters (a password manager's "
            "generated one is best); nothing was printed.",
            file=sys.stderr,
        )
        return 1
    print(f"{PASSWORD_HASH_ENV}={hash_password(first)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
