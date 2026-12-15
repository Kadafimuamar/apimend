"""Checkout: one charge per order."""

from __future__ import annotations

import httpx

from shop.acmepay import TIMEOUT_SECONDS, auth_headers


class PaymentFailedError(Exception):
    pass


def checkout(order_total_cents: int, card_token: str) -> str:
    """Charge the order and return the charge id."""
    response = httpx.post(
        "https://api.acmepay.example/v1/charges",
        json={"amount": order_total_cents, "currency": "usd", "source": card_token},
        headers=auth_headers(),
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    charge = response.json()
    if charge["status"] == "failed":
        raise PaymentFailedError(f"charge {charge['id']} failed")
    return charge["id"]
