from __future__ import annotations

import pytest
import respx
from conftest import API, charge_json

from shop import checkout


@respx.mock
def test_checkout_returns_the_charge_id() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json(amount=4599))

    assert checkout.checkout(order_total_cents=4599, card_token="tok_visa") == "ch_123"


@respx.mock
def test_checkout_rejects_a_failed_charge() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json(status="failed"))

    with pytest.raises(checkout.PaymentFailedError, match="ch_123"):
        checkout.checkout(order_total_cents=4599, card_token="tok_visa")
