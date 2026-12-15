"""Monthly renewals, charged in a batch."""

from __future__ import annotations

from typing import Any

import httpx

from shop.acmepay import TIMEOUT_SECONDS, auth_headers


def renew(plan_cents: int, card_token: str) -> dict[str, Any]:
    payload = {"amount": plan_cents, "currency": "usd", "source": card_token}
    with httpx.Client(headers=auth_headers(), timeout=TIMEOUT_SECONDS) as client:
        response = client.post("https://api.acmepay.example/v1/charges", json=payload)
    response.raise_for_status()
    return response.json()


def renew_all(plan_cents: int, card_tokens: list[str]) -> list[str]:
    """Renew every card; return the ids of the charges that succeeded."""
    ids: list[str] = []
    with httpx.Client(headers=auth_headers(), timeout=TIMEOUT_SECONDS) as client:
        for token in card_tokens:
            response = client.post(
                "https://api.acmepay.example/v1/charges",
                json={"amount": plan_cents, "currency": "usd", "source": token},
            )
            if response.is_success and response.json()["status"] == "succeeded":
                ids.append(response.json()["id"])
    return ids
