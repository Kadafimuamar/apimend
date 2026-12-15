"""The shop's tests mock AcmePay at the HTTP layer with respx: no network, no real key."""

from __future__ import annotations

from typing import Any

import pytest

API = "https://api.acmepay.example"


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACMEPAY_API_KEY", "test-key-not-a-secret")


def charge_json(**overrides: Any) -> dict[str, Any]:
    """A charge as AcmePay 2026-05-01 returns it."""
    charge: dict[str, Any] = {
        "id": "ch_123",
        "object": "charge",
        "amount": 2000,
        "currency": "usd",
        "status": "succeeded",
        "source": "tok_visa",
        "customer": None,
        "description": None,
        "created": 1767225600,
    }
    charge.update(overrides)
    return charge
