"""Which top-level request-body fields a call certainly sends (`HttpCall.body_keys`,
`SdkCall.body_keys`): None whenever the source doesn't show them for sure."""

from __future__ import annotations

from apimend.tools.code_search import find_http_calls_in_source, find_sdk_calls_in_source

URL = '"https://api.github.com/repos/o/r/issues"'


def keys(body: str, *, before: str = "") -> tuple[str, ...] | None:
    source = f"import json\nimport requests\ndef create(login, extra):\n{before}    {body}\n"
    [call] = find_http_calls_in_source(source, "app.py")
    return call.body_keys


def test_literal_json_dict() -> None:
    assert keys(f'requests.post({URL}, json={{"title": "t", "assignees": ["a"]}})') == (
        "assignees",
        "title",
    )


def test_no_body_sends_no_field() -> None:
    assert keys(f"requests.post({URL})") == ()


def test_a_dict_bound_once_and_used_only_in_the_call() -> None:
    before = '    issue = {"title": "t", "assignees": [login]}\n'
    assert keys(f"requests.post({URL}, data=json.dumps(issue))", before=before) == (
        "assignees",
        "title",
    )
    assert keys(f"requests.post({URL}, json=issue)", before=before) == ("assignees", "title")


def test_form_keys_count_by_their_top_level_name() -> None:
    body = f'requests.post({URL}, data={{"payment_method_types[0]": "card", "a[b]": 1}})'
    assert keys(body) == ("a", "payment_method_types")


def test_unknown_bodies_stay_unknown() -> None:
    deleted = '    issue = {"title": "t"}\n    del issue["title"]\n'
    computed = '    issue = {"title": "t"}\n    issue[login] = 1\n'
    rebound = '    issue = {"title": "t"}\n    issue = extra\n'
    assert keys(f"requests.post({URL}, json=issue)", before=deleted) is None
    assert keys(f"requests.post({URL}, json=issue)", before=computed) is None
    assert keys(f"requests.post({URL}, json=issue)", before=rebound) is None
    assert keys(f"requests.post({URL}, json=extra)") is None
    assert keys(f"requests.post({URL}, json=build())") is None
    assert keys(f'requests.post({URL}, json={{"title": "t", **extra}})') is None
    assert keys(f"requests.post({URL}, json={{login: 1}})") is None
    assert keys(f"requests.post({URL}, **extra)") is None
    assert keys(f"requests.post({URL}, extra)") is None  # positional data
    assert keys(f'requests.post({URL}, json={{"title": "t"}}, files=extra)') is None
    assert keys(f'requests.post({URL}, content=b"{{}}")') is None


def test_generic_request_takes_the_method_and_url_positionally() -> None:
    assert keys(f'requests.request("POST", {URL}, json={{"title": "t"}})') == ("title",)
    assert keys(f'requests.request("POST", {URL}, extra)') is None


def test_a_module_level_name_stays_unknown() -> None:
    source = f'import requests\nissue = {{"title": "t"}}\nrequests.post({URL}, json=issue)\n'
    [call] = find_http_calls_in_source(source, "app.py")
    assert call.body_keys is None


def test_columns_after_non_ascii_text() -> None:
    assert keys(f'note = "ééé"; requests.post({URL}, json={{"title": "t"}})') == ("title",)


def test_a_call_chained_on_the_result_is_not_confused_with_it() -> None:
    assert keys(f'requests.post({URL}, json={{"title": "t"}}).json()') == ("title",)


def test_sdk_keyword_arguments() -> None:
    source = (
        "import stripe\n"
        "def pay(params, intent):\n"
        '    stripe.checkout.Session.create(mode="payment", line_items=[])\n'
        "    stripe.checkout.Session.create(**params)\n"
        '    stripe.PaymentIntent.modify(intent, from_="x")\n'
    )
    calls = find_sdk_calls_in_source(
        source, "app.py", ["stripe.checkout.Session.create", "stripe.PaymentIntent.modify"]
    )
    assert [c.body_keys for c in calls] == [("line_items", "mode"), None, ("from",)]


def test_many_calls_on_one_long_line_take_linear_time() -> None:
    import time

    from apimend.tools.body_keys import Fields, body_keys
    from apimend.tools.code_search import MAX_SOURCE_BYTES

    line = "; ".join(f'requests.post(u, json={{"k{i}": 1}})' for i in range(30000))
    source = f"import requests\ndef f(u):\n    é = {line}\n"
    assert len(source.encode()) < MAX_SOURCE_BYTES
    text = source.splitlines()[2]
    columns: list[int] = []
    at = text.find("requests.post")
    while at != -1:
        columns.append(at + 1)
        at = text.find("requests.post", at + 1)

    start = time.perf_counter()
    found = body_keys(source, [(3, column, "verb") for column in columns])
    elapsed = time.perf_counter() - start

    assert len(found) == 30000
    assert found[-1] == Fields(frozenset({"k29999"}))
    assert elapsed < 10, elapsed


def both(body: str, *, before: str = "") -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    source = f"import json\nimport requests\ndef create(login, extra):\n{before}    {body}\n"
    [call] = find_http_calls_in_source(source, "app.py")
    return call.body_keys, call.optional_keys


def test_keys_set_by_subscript_may_be_sent() -> None:
    before = (
        '    issue = {"title": "t"}\n'
        "    if login:\n"
        '        issue["assignee"] = login\n'
        '    issue["title"] = "again"\n'
    )
    assert both(f"requests.post({URL}, json=issue)", before=before) == (
        ("title",),
        ("assignee",),
    )


def test_a_literal_body_has_no_optional_keys() -> None:
    assert both(f'requests.post({URL}, json={{"title": "t"}})') == (("title",), ())


def test_sdk_double_star_of_a_local_dict() -> None:
    source = (
        "import stripe\n"
        "def pay(amount, description):\n"
        '    data = {"amount": amount, "currency": "eur"}\n'
        "    if description:\n"
        '        data["description"] = description\n'
        "    stripe.PaymentIntent.create(**data, metadata_={})\n"
    )
    [call] = find_sdk_calls_in_source(source, "app.py", ["stripe.PaymentIntent.create"])
    assert (call.body_keys, call.optional_keys) == (
        ("amount", "currency", "metadata"),
        ("description",),
    )


def test_sdk_double_star_of_anything_else_stays_unknown() -> None:
    source = (
        "import stripe\n"
        "def pay(params):\n"
        "    data = {}\n"
        "    data.update(params)\n"
        "    stripe.PaymentIntent.create(**data)\n"
        "    stripe.PaymentIntent.create(**params)\n"
    )
    calls = find_sdk_calls_in_source(source, "app.py", ["stripe.PaymentIntent.create"])
    assert [c.body_keys for c in calls] == [None, None]
