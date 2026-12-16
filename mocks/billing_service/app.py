"""Billing mock (REST + JSON): invoices with line items, and credit notes against them.
OAuth2 client-credentials auth, with the service hosting its own token endpoint. Headline
quirk: every write needs an `Idempotency-Key` header, and amounts are integers in minor units
(`*_minor`, with `currency`) (HLD: Mock Backends, Billing). All data is synthetic.

An invoice's `account_id` is the CRM customer id; each line's `sku` is what inventory calls
`partNumber`. Totals (`total_minor`, `credited_minor`, `amount_due_minor`) are computed from
the lines and credit notes, never stored; a paid or void invoice owes nothing.

Idempotency: a POST without the header is 400. The first request under a key is stored with
its response, failures included; a repeat with the same request replays that response with no
second effect, and the same key with a different request is 409.

Gym hooks (HLD: Gym Hooks): `create_app(seed=...)` replaces the default invoices and credit
notes (`{"invoices": [...], "credit_notes": [...]}`), and `create_app(gym=True)` adds
`GET /_gym/state` returning them in that shape, outside OAuth2."""

import copy
import json
import os
import secrets
import time
import urllib.parse

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictInt


def _invoice(number, account, status, *lines):
    return {
        "invoice_id": f"INV-{number}", "account_id": account, "currency": "USD", "status": status,
        "lines": [{"sku": sku, "description": text, "quantity": qty, "unit_price_minor": price} for sku, text, qty, price in lines],
    }


SEED = {
    "invoices": [
        _invoice(2001, "C-1001", "open", ("BP-310", "Bilge pump, 12V, 3000 GPH", 1, 18900)),
        _invoice(2002, "C-1003", "open", ("CB-075", "Conveyor belt, 750 mm, rubber", 2, 41250), ("FL-120", "Hydraulic filter cartridge", 4, 2375)),
        _invoice(2003, "C-1003", "paid", ("IV-550", "Inverter, 5.5 kW", 1, 86500)),
        _invoice(2004, "C-1005", "open", ("SN-018", "Inductive proximity sensor, M18", 3, 5420)),
        _invoice(2005, "C-1002", "void", ("HX-220", "Plate heat exchanger, 22 plates", 1, 134000)),
    ],
    "credit_notes": [{"credit_note_id": "CN-3001", "invoice_id": "INV-2002", "amount_minor": 5000, "reason": "Late delivery"}],
}


class NewCreditNote(BaseModel):
    invoice_id: str
    amount_minor: StrictInt
    reason: str


def create_app(
    client_id: str | None = None,
    client_secret: str | None = None,
    token_ttl: int | None = None,
    seed: dict | None = None,
    gym: bool = False,
) -> FastAPI:
    """Fresh app with its own copy of the data (`seed`, else `SEED`; same shape). Unset
    credentials and TTL come from BILLING_CLIENT_ID, BILLING_CLIENT_SECRET and
    BILLING_TOKEN_TTL (default 300s). `gym=True` mounts `GET /_gym/state` for an RL verifier."""
    client_id = client_id or os.environ["BILLING_CLIENT_ID"]
    client_secret = client_secret or os.environ["BILLING_CLIENT_SECRET"]
    token_ttl = token_ttl or int(os.environ.get("BILLING_TOKEN_TTL", "300"))
    data = copy.deepcopy(SEED if seed is None else seed)
    invoices = {i["invoice_id"]: i for i in data["invoices"]}
    notes: list[dict] = data["credit_notes"]
    tokens: dict[str, float] = {}  # access token -> monotonic expiry
    replies: dict[str, tuple[str, int, object]] = {}  # idempotency key -> (request, status, body)

    def require_token(authorization: str | None = Header(default=None)):
        if tokens.get((authorization or "").removeprefix("Bearer "), 0.0) < time.monotonic():
            raise HTTPException(401, "invalid or expired token", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})

    app = FastAPI(title="Billing mock")
    api = APIRouter(dependencies=[Depends(require_token)])

    def lookup(invoice_id: str) -> dict:
        if invoice_id not in invoices:
            raise HTTPException(404, f"invoice {invoice_id} not found")
        return invoices[invoice_id]

    def view(invoice: dict) -> dict:
        total = sum(line["quantity"] * line["unit_price_minor"] for line in invoice["lines"])
        credited = sum(n["amount_minor"] for n in notes if n["invoice_id"] == invoice["invoice_id"])
        due = total - credited if invoice["status"] == "open" else 0
        return {**invoice, "total_minor": total, "credited_minor": credited, "amount_due_minor": due}

    def once(key: str | None, request: str, status: int, write) -> JSONResponse:
        if not key:
            raise HTTPException(400, "Idempotency-Key header is required")
        if key not in replies:
            try:
                replies[key] = (request, status, write())
            except HTTPException as exc:
                replies[key] = (request, exc.status_code, {"detail": exc.detail})
        stored, status, body = replies[key]
        if stored != request:
            raise HTTPException(409, "Idempotency-Key was already used for a different request")
        return JSONResponse(body, status)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/oauth/token")
    async def token(request: Request):
        # Parsed by hand: FastAPI's Form() would need the python-multipart dependency.
        form = {k: v[0] for k, v in urllib.parse.parse_qs((await request.body()).decode()).items()}
        if form.get("grant_type") != "client_credentials":
            return JSONResponse({"error": "unsupported_grant_type"}, 400)
        id_ok = secrets.compare_digest(form.get("client_id", "").encode(), client_id.encode())
        secret_ok = secrets.compare_digest(form.get("client_secret", "").encode(), client_secret.encode())
        if not (id_ok and secret_ok):
            return JSONResponse({"error": "invalid_client"}, 401)
        access_token = secrets.token_urlsafe(24)
        tokens[access_token] = time.monotonic() + token_ttl
        return {"access_token": access_token, "token_type": "Bearer", "expires_in": token_ttl}

    @api.get("/invoices")
    def list_invoices(account_id: str | None = None):
        return {"invoices": [view(i) for _, i in sorted(invoices.items()) if account_id in (None, i["account_id"])]}

    @api.get("/invoices/{invoice_id}")
    def get_invoice(invoice_id: str):
        return view(lookup(invoice_id))

    @api.get("/credit_notes")
    def list_credit_notes(invoice_id: str | None = None):
        return {"credit_notes": [n for n in notes if invoice_id in (None, n["invoice_id"])]}

    @api.post("/credit_notes")
    def create_credit_note(body: NewCreditNote, idempotency_key: str | None = Header(default=None)):
        def write():
            invoice = view(lookup(body.invoice_id))
            if invoice["status"] != "open":
                raise HTTPException(422, f"invoice {body.invoice_id} is {invoice['status']}; only open invoices take credit notes")
            if not 0 < body.amount_minor <= invoice["amount_due_minor"]:
                raise HTTPException(422, f"amount_minor must be between 1 and the amount due ({invoice['amount_due_minor']})")
            note = {"credit_note_id": f"CN-{3001 + len(notes)}", **body.model_dump()}
            notes.append(note)
            return note

        return once(idempotency_key, "POST /credit_notes " + json.dumps(body.model_dump(), sort_keys=True), 201, write)

    @api.post("/invoices/{invoice_id}/void")
    def void_invoice(invoice_id: str, idempotency_key: str | None = Header(default=None)):
        def write():
            invoice = view(lookup(invoice_id))
            if invoice["status"] != "open" or invoice["credited_minor"]:
                raise HTTPException(422, f"only an open invoice with no credit notes can be voided; {invoice_id} is {invoice['status']} with {invoice['credited_minor']} credited")
            invoices[invoice_id]["status"] = "void"
            return view(invoices[invoice_id])

        return once(idempotency_key, f"POST /invoices/{invoice_id}/void", 200, write)

    app.include_router(api)
    if gym:

        @app.get("/_gym/state")
        def gym_state():
            return {"invoices": [invoices[i] for i in sorted(invoices)], "credit_notes": notes}

    return app
