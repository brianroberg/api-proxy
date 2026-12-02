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
