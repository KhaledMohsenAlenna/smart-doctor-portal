"""Password hashing with Argon2id (Design Document, Security NFR: "Argon2id or bcrypt").

New hashes are Argon2id strings ("$argon2id$v=19$m=...,t=...,p=...$salt$hash"). Hashes made before the switch
(Werkzeug scrypt / pbkdf2) are still accepted, and AuthService replaces them with Argon2id at the next successful
login, so no user has to reset a password. The cost parameters come from the configuration; the test
configuration uses cheap ones so the suite stays fast.
"""
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from werkzeug.security import check_password_hash

ARGON2_PREFIX = "$argon2"
DEFAULTS = {"time_cost": 3, "memory_cost": 65536, "parallelism": 4}  # 64 MiB, argon2-cffi's recommended profile

_hasher = PasswordHasher(**DEFAULTS)
_dummy = None  # hash of a throw-away password, made once per configuration


def configure(time_cost=None, memory_cost=None, parallelism=None):
    """Called by create_app() with PASSWORD_HASH_TIME_COST / _MEMORY_KIB / _PARALLELISM."""
    global _hasher, _dummy
    _dummy = None
    _hasher = PasswordHasher(time_cost=int(time_cost or DEFAULTS["time_cost"]),
                             memory_cost=int(memory_cost or DEFAULTS["memory_cost"]),
                             parallelism=int(parallelism or DEFAULTS["parallelism"]))
    return _hasher


def dummy_hash():
    """Compared against when the e-mail is unknown, so a failed login costs the same either way."""
    global _dummy
    if _dummy is None:
        _dummy = _hasher.hash("not-a-real-password")
    return _dummy


def hash_password(plain):
    return _hasher.hash(plain)


def verify_password(stored_hash, plain):
    if not plain or not stored_hash:
        return False
    if stored_hash.startswith(ARGON2_PREFIX):
        try:
            return _hasher.verify(stored_hash, plain)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
    try:  # legacy Werkzeug hash written before Argon2id
        return check_password_hash(stored_hash, plain)
    except (TypeError, ValueError):
        return False


def needs_rehash(stored_hash):
    """True for legacy hashes and for Argon2id hashes made with other cost parameters."""
    if not stored_hash or not stored_hash.startswith(ARGON2_PREFIX):
        return True
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True
