import json
import urllib.error
import urllib.request
from contextlib import ExitStack

import pytest

from adapters.billing import BillingAdapter
from core import auth
from mocks.billing_service.app import create_app
from tests.conftest import get_json, serve

CLIENT_ID, SECRET = "agent", "test-secret"


@pytest.fixture
def billing(monkeypatch):
    """Start the mock; yield a BillingAdapter pointed at it."""
    monkeypatch.setenv("BILLING_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("BILLING_CLIENT_SECRET", SECRET)
    auth._tokens.clear()  # ports get reused across tests; never reuse a dead server's token
    with ExitStack() as stack:

        def start(**kwargs):
            return BillingAdapter(base_url=stack.enter_context(serve(create_app(CLIENT_ID, SECRET, **kwargs))))

        yield start


def call(adapter, **input):
    return adapter.execute(input, auth.resolve(adapter.auth_config))


def credit(adapter, key="k-1", invoice_id="INV-2001", amount_minor=2500, reason="Damaged on arrival"):
    return call(adapter, operation="create_credit_note", invoice_id=invoice_id, amount_minor=amount_minor, reason=reason, idempotency_key=key)


def test_list_invoices_all_and_by_account(billing):
    adapter = billing()
    everything = call(adapter, operation="list_invoices")
    assert everything.success and len(everything.data["invoices"]) == 5
    mine = call(adapter, operation="list_invoices", account_id="C-1003")
    assert [i["invoice_id"] for i in mine.data["invoices"]] == ["INV-2002", "INV-2003"]


def test_get_invoice_totals_are_minor_units(billing):
    invoice = call(billing(), operation="get_invoice", invoice_id="INV-2002").data
    assert invoice["currency"] == "USD" and invoice["status"] == "open"
    assert (invoice["total_minor"], invoice["credited_minor"], invoice["amount_due_minor"]) == (92000, 5000, 87000)
    assert {line["sku"] for line in invoice["lines"]} == {"CB-075", "FL-120"}


@pytest.mark.parametrize("invoice_id", ["INV-2003", "INV-2005"])  # paid; void
def test_a_closed_invoice_owes_nothing(billing, invoice_id):
    invoice = call(billing(), operation="get_invoice", invoice_id=invoice_id).data
    assert invoice["total_minor"] > 0 and invoice["amount_due_minor"] == 0


def test_credit_note_reduces_the_amount_due(billing):
    adapter = billing()
    result = credit(adapter)
    assert result.success and result.data == {"credit_note_id": "CN-3002", "invoice_id": "INV-2001", "amount_minor": 2500, "reason": "Damaged on arrival"}
    assert call(adapter, operation="get_invoice", invoice_id="INV-2001").data["amount_due_minor"] == 16400
    notes = call(adapter, operation="list_credit_notes", invoice_id="INV-2001").data["credit_notes"]
    assert [n["credit_note_id"] for n in notes] == ["CN-3002"]


def test_retry_with_the_same_key_replays_without_a_second_credit(billing):
    adapter = billing()
    first, again = credit(adapter), credit(adapter)
    assert again.success and again.data == first.data
    assert call(adapter, operation="get_invoice", invoice_id="INV-2001").data["credited_minor"] == 2500


def test_same_key_with_a_different_request_is_refused(billing):
    adapter = billing()
    credit(adapter)
    result = credit(adapter, amount_minor=3000)
    assert not result.success and "409" in result.error


def test_a_failed_write_is_stored_under_its_key(billing):
    adapter = billing()
    too_much = credit(adapter, amount_minor=99999)
    assert not too_much.success and "422" in too_much.error
    assert "409" in credit(adapter, amount_minor=2500).error  # changed input needs a new key
    assert credit(adapter, key="k-2", amount_minor=2500).success


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"amount_minor": 0}, "422"),
        ({"invoice_id": "INV-2003"}, "422"),  # paid
        ({"invoice_id": "INV-9999"}, "404"),
    ],
)
def test_credit_note_rules_are_structured_errors(billing, kwargs, match):
    result = credit(billing(), **kwargs)
    assert not result.success and match in result.error


def test_void_invoice(billing):
    adapter = billing()
    result = call(adapter, operation="void_invoice", invoice_id="INV-2004", idempotency_key="v-1")
    assert result.success and result.data["status"] == "void"
    assert call(adapter, operation="void_invoice", invoice_id="INV-2004", idempotency_key="v-1").data == result.data
    assert "422" in call(adapter, operation="void_invoice", invoice_id="INV-2004", idempotency_key="v-2").error


@pytest.mark.parametrize("invoice_id", ["INV-2002", "INV-2003"])  # has a credit note; paid
def test_void_needs_an_open_invoice_without_credit_notes(billing, invoice_id):
    result = call(billing(), operation="void_invoice", invoice_id=invoice_id, idempotency_key="v-1")
    assert not result.success and "422" in result.error


@pytest.mark.parametrize(
    "input, match",
    [
        ({"operation": "refund"}, "unknown operation"),
        ({"operation": "get_invoice"}, "requires ['invoice_id']"),
        ({"operation": "create_credit_note", "invoice_id": "INV-2001", "amount_minor": 100, "reason": "x"}, "requires ['idempotency_key']"),
        ({"operation": "void_invoice", "invoice_id": "INV-2001"}, "requires ['idempotency_key']"),
    ],
)
def test_invalid_input_is_structured_error(billing, input, match):
    result = call(billing(), **input)
    assert not result.success and match in result.error


def test_the_service_itself_requires_the_key_and_a_token(billing):
    adapter = billing()
    body = json.dumps({"invoice_id": "INV-2001", "amount_minor": 100, "reason": "x"}).encode()

    def post(headers):
        request = urllib.request.Request(adapter.base_url + "/credit_notes", data=body, method="POST", headers={"Content-Type": "application/json", **headers})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(request, timeout=10)
        return exc.value.code

    assert post(auth.resolve(adapter.auth_config)) == 400
    assert post({"Idempotency-Key": "k-1"}) == 401


def test_bad_client_secret_fails_token_request(billing, monkeypatch):
    adapter = billing()
    monkeypatch.setenv("BILLING_CLIENT_SECRET", "wrong")
    with pytest.raises(auth.AuthError):
        auth.resolve(adapter.auth_config)


def test_injected_seed_replaces_default_invoices(billing):
    seed = {
        "invoices": [{"invoice_id": "INV-1", "account_id": "C-1", "currency": "EUR", "status": "open", "lines": [{"sku": "GB-100", "description": "Gearbox", "quantity": 2, "unit_price_minor": 1000}]}],
        "credit_notes": [],
    }
    invoices = call(billing(seed=seed), operation="list_invoices").data["invoices"]
    assert [(i["invoice_id"], i["amount_due_minor"]) for i in invoices] == [("INV-1", 2000)]


def test_gym_state_is_not_served_by_default(billing):
    assert get_json(billing().base_url + "/_gym/state")[0] == 404


def test_gym_state_shows_writes_without_a_token(billing):
    adapter = billing(gym=True)
    credit(adapter)
    status, state = get_json(adapter.base_url + "/_gym/state")
    assert status == 200 and set(state) == {"invoices", "credit_notes"}
    assert state["credit_notes"][-1] == {"credit_note_id": "CN-3002", "invoice_id": "INV-2001", "amount_minor": 2500, "reason": "Damaged on arrival"}
    assert len(state["invoices"]) == 5
