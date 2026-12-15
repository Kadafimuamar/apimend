# acme-shop (apimend demo)

A tiny shop that charges cards through AcmePay, a fictional payments API. It is
written against AcmePay 2026-05-01, which sends the card as `source`. AcmePay
2026-11-01 renames it to `payment_method`.

`apimend demo` copies this project, fixes it without a model and checks the fix:
the shop's own tests run, and every request they send is checked against the
2026-11-01 OpenAPI spec.
