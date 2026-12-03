"""The approval page's password is kept as a scrypt hash in APPROVAL_PASSWORD_HASH.

The proxy never holds the password itself, so reading its environment does not
give the approval page away. The operator makes the hash with the
api-proxy-approval-password command. All passwords here are fakes.
"""

import re

import pytest

from api_proxy.approval import password as pw

FAST = {"n": 2**4}  # tiny work factor: these tests are about the format, not the cost


def test_a_hash_verifies_its_own_password_and_no_other():
    encoded = pw.hash_password("correct horse battery staple", **FAST)
    assert pw.verify_password("correct horse battery staple", encoded)
    assert not pw.verify_password("correct horse battery stapl", encoded)
    assert not pw.verify_password("", encoded)


def test_the_hash_does_not_contain_the_password_and_is_salted():
    one = pw.hash_password("fake-password-123", **FAST)
    two = pw.hash_password("fake-password-123", **FAST)
    assert "fake-password-123" not in one
    assert one != two
    assert pw.verify_password("fake-password-123", one)
    assert pw.verify_password("fake-password-123", two)


def test_the_hash_has_no_dollar_sign_or_quote_so_a_compose_env_file_keeps_it_intact():
    # Compose interpolates $NAME in .env values, which would corrupt a $-separated hash.
    encoded = pw.hash_password("fake-password-123", **FAST)
    assert re.fullmatch(r"scrypt:\d+:\d+:\d+:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", encoded)


def test_the_default_work_factor_is_scrypt_n_2_15():
    assert pw.hash_password("fake-password-123").startswith(f"scrypt:{2**15}:8:1:")


@pytest.mark.parametrize(
    "encoded",
    [
        "",
        "fake-password-123",
        "bcrypt:16:8:1:c2FsdA:aGFzaA",
        "scrypt:16:8:1:c2FsdA",
        "scrypt:x:8:1:c2FsdA:aGFzaA",
        "scrypt:15:8:1:c2FsdA:aGFzaA",  # n not a power of two
        f"scrypt:{2**25}:8:1:c2FsdA:aGFzaA",  # n too large: refuses a memory bomb
        "scrypt:16:8:1:c2Fs!A:aGFzaA",
        "scrypt:16:8:1::aGFzaA",
    ],
)
def test_a_malformed_hash_is_refused_without_echoing_it(encoded):
    with pytest.raises(ValueError) as excinfo:
        pw.parse_password_hash(encoded)
    if encoded:
        assert encoded not in str(excinfo.value)
    assert not pw.verify_password("fake-password-123", encoded)


def test_surrounding_whitespace_in_the_variable_is_forgiven():
    encoded = pw.hash_password("fake-password-123", **FAST)
    assert pw.verify_password("fake-password-123", f"  {encoded}\n")


# --- the api-proxy-approval-password command --------------------------------------


def _run(monkeypatch, capsys, answers):
    replies = iter(answers)
    monkeypatch.setattr(pw, "getpass", lambda prompt="": next(replies))
    code = pw.main([])
    return code, capsys.readouterr()


def test_the_command_prints_one_env_line_whose_hash_verifies_the_typed_password(
    monkeypatch, capsys
):
    code, out = _run(monkeypatch, capsys, ["fake-password-123", "fake-password-123"])
    assert code == 0
    [line] = out.out.splitlines()
    name, _, value = line.partition("=")
    assert name == "APPROVAL_PASSWORD_HASH"
    assert pw.verify_password("fake-password-123", value)
    assert "fake-password-123" not in out.out + out.err


def test_the_command_refuses_two_different_entries(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, ["fake-password-123", "fake-password-124"])
    assert code == 1
    assert out.out == ""
    assert "did not match" in out.err
    assert "fake-password-12" not in out.err


def test_the_command_refuses_a_password_under_twelve_characters(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, ["short-pw", "short-pw"])
    assert code == 1
    assert out.out == ""
    assert "12" in out.err


# --- a hash that parses but would weaken or break the check (review of #29, A3/C1) -------


def _cut(encoded: str, field: int, keep: int) -> str:
    parts = encoded.split(":")
    parts[field] = parts[field][:keep]
    return ":".join(parts)


def test_a_truncated_hash_is_refused_not_used_as_a_shorter_one():
    # A paste cut inside the last field once parsed, and verify derived only that many
    # bytes: a one-byte key let about 1 in 256 wrong passwords in.
    encoded = pw.hash_password("fake-password-123", **FAST)
    with pytest.raises(ValueError):
        pw.parse_password_hash(_cut(encoded, 5, 2))
    assert not pw.verify_password("fake-password-123", _cut(encoded, 5, 2))


def test_a_short_salt_is_refused():
    encoded = pw.hash_password("fake-password-123", salt=b"12345678", **FAST)
    with pytest.raises(ValueError):
        pw.parse_password_hash(encoded)


@pytest.mark.parametrize(
    "n, r",
    [(2**20, 8), (2**19, 15), (2**16, 1)],
    ids=["over the memory cap", "0.9 GiB per login", "N too large for r=1"],
)
def test_parameters_this_machine_cannot_run_or_should_not_are_refused(n, r):
    encoded = pw.hash_password("fake-password-123", **FAST)
    parts = encoded.split(":")
    parts[1], parts[2] = str(n), str(r)
    with pytest.raises(ValueError):
        pw.parse_password_hash(":".join(parts))


def test_the_default_parameters_are_accepted():
    pw.parse_password_hash(pw.hash_password("fake-password-123"))


@pytest.mark.parametrize("field, value", [(2, pw.MAX_R + 1), (3, pw.MAX_P + 1)], ids=["r", "p"])
def test_r_and_p_past_their_bounds_are_refused(field, value):
    # Review of #29, C6: only n's bound had a test.
    parts = pw.hash_password("fake-password-123", **FAST).split(":")
    parts[field] = str(value)
    with pytest.raises(ValueError):
        pw.parse_password_hash(":".join(parts))
