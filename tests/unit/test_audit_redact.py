"""Secrets never reach the action log, whether they were written before or after the rule existed."""

from app.platform.audit.redact import HIDDEN, redact


def test_secret_named_values_are_hidden_however_deep() -> None:
    value = {
        "password": "hunter2",
        "new_password": "x",
        "access_token": "a",
        "refresh_token": "r",
        "token": "t",
        "token_hash": "h",
        "razorpay_key_secret": "s",
        "Authorization": "Bearer x",
        "api_key": "k",
        "API-KEY": "k2",
        "private_key": "p",
        "credentials": {"user": "u"},
        "nested": {"ok": 1, "deeper": [{"client_secret": "c", "fine": "yes"}]},
    }
    out = redact(value)
    for key in ("password", "new_password", "access_token", "refresh_token", "token", "token_hash",
                "razorpay_key_secret", "Authorization", "api_key", "API-KEY", "private_key", "credentials"):
        assert out[key] == HIDDEN, key
    assert out["nested"] == {"ok": 1, "deeper": [{"client_secret": HIDDEN, "fine": "yes"}]}


def test_ordinary_values_are_left_alone_including_model_token_counts() -> None:
    value = {
        "role": "admin",
        "reason": "joins the content team",
        "max_job_output_tokens": 60000,  # model tokens, a setting, not a secret
        "generation_max_tokens": 2048,
        "dedupe_key": "abc",
        "status": ["a", "b"],
        "none": None,
    }
    assert redact(value) == value


def test_redaction_copies_and_handles_non_dicts() -> None:
    original = {"password": "p", "list": [{"token": "t"}]}
    out = redact(original)
    assert original == {"password": "p", "list": [{"token": "t"}]}  # the input is untouched
    assert out is not original
    assert redact(None) is None and redact("text") == "text" and redact([1, {"secret": 2}]) == [1, {"secret": HIDDEN}]
