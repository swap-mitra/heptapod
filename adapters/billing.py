"""Billing adapter (REST + JSON).

Auth: OAuth2 client credentials against the service's own `/oauth/token`. Secrets: env vars
`BILLING_CLIENT_ID` and `BILLING_CLIENT_SECRET`. The Auth Layer caches and refreshes the
bearer token.

Operations, chosen with the `operation` argument:
- `list_invoices(account_id?)`: every invoice, or one account's.
- `get_invoice(invoice_id)`: one invoice.
- `list_credit_notes(invoice_id?)`: every credit note, or one invoice's.
- `create_credit_note(invoice_id, amount_minor, reason, idempotency_key)`: credits an open
  invoice, by at most its `amount_due_minor`; returns the new credit note.
- `void_invoice(invoice_id, idempotency_key)`: voids an open invoice with no credit notes.

An invoice is `{invoice_id, account_id, currency, status, lines, total_minor, credited_minor,
amount_due_minor}`; `account_id` is the CRM customer id, `status` is open, paid or void, and
each line is `{sku, description, quantity, unit_price_minor}`, where `sku` is what inventory
calls `partNumber`. A credit note is `{credit_note_id, invoice_id, amount_minor, reason}`.
Amounts are integers in minor units: $12.50 is 1250. Only an open invoice has an amount due.

Writes need an `idempotency_key`, chosen by the caller and sent as the `Idempotency-Key`
header. Retrying a write with the same key and input returns the first result without a second
effect, failures included; the same key with different input fails (HTTP 409). This adapter
never invents a key: only a caller that reuses its key can retry safely. Backend failures come
back as `AdapterResult(success=False)`, never raised.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from core.adapter import AdapterResult
from core.auth import Credentials

REQUIRED = {
    "list_invoices": (),
    "get_invoice": ("invoice_id",),
    "list_credit_notes": (),
    "create_credit_note": ("invoice_id", "amount_minor", "reason", "idempotency_key"),
    "void_invoice": ("invoice_id", "idempotency_key"),
}
TIMEOUT_S = 10


class BillingAdapter:
    name = "billing"
    description = (
        "Billing system: invoices (per account, where the account id is the CRM customer id) and "
        "credit notes against them. Amounts are integers in minor units (cents). Look up invoices "
        "and credit notes, credit an open invoice, or void one. Writes need an idempotency key."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": list(REQUIRED)},
            "invoice_id": {"type": "string", "description": "Required for get_invoice, create_credit_note and void_invoice; optional filter for list_credit_notes."},
            "account_id": {"type": "string", "description": "Optional filter for list_invoices: the CRM customer id."},
            "amount_minor": {"type": "integer", "description": "Credit amount in minor units ($12.50 is 1250). Required for create_credit_note."},
            "reason": {"type": "string", "description": "Required for create_credit_note."},
            "idempotency_key": {
                "type": "string",
                "description": "Required for create_credit_note and void_invoice. Use a new key for each new write; reuse the same key only to retry the same write.",
            },
        },
        "required": ["operation"],
        "additionalProperties": False,
    }

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.auth_config = {
            "type": "oauth2_cc",
            "token_url": self.base_url + "/oauth/token",
            "client_id_ref": "BILLING_CLIENT_ID",
            "client_secret_ref": "BILLING_CLIENT_SECRET",
        }

    def execute(self, input: dict[str, Any], credentials: Credentials) -> AdapterResult:
        operation = input.get("operation")
        if operation not in REQUIRED:
            return AdapterResult(False, error=f"unknown operation {operation!r}; expected one of {list(REQUIRED)}")
        missing = [arg for arg in REQUIRED[operation] if input.get(arg) in (None, "")]
        if missing:
            return AdapterResult(False, error=f"{operation} requires {missing}")

        invoice = "/invoices/" + urllib.parse.quote(str(input.get("invoice_id", "")), safe="")
        key = input.get("idempotency_key")
        try:
            if operation == "list_invoices":
                data = self._request("GET", "/invoices", credentials, query={"account_id": input.get("account_id")})
            elif operation == "get_invoice":
                data = self._request("GET", invoice, credentials)
            elif operation == "list_credit_notes":
                data = self._request("GET", "/credit_notes", credentials, query={"invoice_id": input.get("invoice_id")})
            elif operation == "create_credit_note":
                body = {k: input[k] for k in ("invoice_id", "amount_minor", "reason")}
                data = self._request("POST", "/credit_notes", credentials, body=body, key=key)
            else:
                data = self._request("POST", invoice + "/void", credentials, key=key)
        except urllib.error.HTTPError as exc:
            return AdapterResult(False, error=f"billing returned HTTP {exc.code}: {_detail(exc)}")
        except (OSError, ValueError) as exc:  # connection failures, timeouts, bad JSON
            return AdapterResult(False, error=f"billing request failed: {exc}")
        return AdapterResult(True, data=data)

    def _request(self, method: str, path: str, credentials: Credentials, body: dict | None = None, query: dict | None = None, key: str | None = None) -> Any:
        query = {k: v for k, v in (query or {}).items() if v}
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        headers = {**credentials, "Accept": "application/json"}
        if key:
            headers["Idempotency-Key"] = str(key)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return json.load(response)


def _detail(exc: urllib.error.HTTPError) -> str:
    try:
        return str(json.load(exc)["detail"])
    except (ValueError, KeyError, TypeError, OSError):
        return str(exc.reason)
