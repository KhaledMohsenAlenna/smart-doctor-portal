"""Security NFR (Design Document): passwords are stored as Argon2id hashes, never as plain text."""
import pytest
from werkzeug.security import generate_password_hash

from backend.models import User, passwords


@pytest.fixture(autouse=True)
def _cheap_parameters():
    passwords.configure(time_cost=1, memory_cost=1024, parallelism=1)
    yield
    passwords.configure(time_cost=1, memory_cost=1024, parallelism=1)


def test_new_hashes_are_argon2id_with_a_random_salt():
    first, second = User.hash_password("secret-pass1"), User.hash_password("secret-pass1")
    assert first.startswith("$argon2id$v=19$") and "secret-pass1" not in first
    assert first != second  # random salt per hash


def test_verify_accepts_only_the_right_password():
    user = User(password_hash=User.hash_password("secret-pass1"))
    assert user.verify_password("secret-pass1")
    assert not user.verify_password("secret-pass2")
    assert not user.verify_password("") and not user.verify_password(None)


def test_corrupt_hash_is_a_failed_check_not_a_crash():
    assert not User(password_hash="$argon2id$v=19$broken").verify_password("x")
    assert not User(password_hash="").verify_password("x")


def test_legacy_werkzeug_hash_still_verifies_and_needs_rehash():
    legacy = User(password_hash=generate_password_hash("secret-pass1"))
    assert legacy.verify_password("secret-pass1") and not legacy.verify_password("wrong")
    assert legacy.password_needs_rehash()
    assert not User(password_hash=User.hash_password("secret-pass1")).password_needs_rehash()


def test_changed_cost_parameters_mark_old_hashes_for_rehash():
    old = User.hash_password("secret-pass1")
    passwords.configure(time_cost=2, memory_cost=2048, parallelism=1)
    assert User(password_hash=old).verify_password("secret-pass1")  # still valid
    assert User(password_hash=old).password_needs_rehash()  # but upgraded at the next login
