from __future__ import annotations

import respx
from conftest import API, charge_json

from shop import subscriptions


@respx.mock
def test_renew_returns_the_charge() -> None:
    respx.post(f"{API}/v1/charges").respond(json=charge_json(amount=900))

    assert subscriptions.renew(900, "tok_visa")["amount"] == 900


@respx.mock
def test_renew_all_keeps_only_successful_charges() -> None:
    respx.post(f"{API}/v1/charges").mock(
        side_effect=[
            respx.MockResponse(json=charge_json(id="ch_1")),
            respx.MockResponse(json=charge_json(id="ch_2", status="failed")),
        ]
    )

    assert subscriptions.renew_all(900, ["tok_a", "tok_b"]) == ["ch_1"]
