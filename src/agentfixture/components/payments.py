"""Stripe-style payments: customers, charges and refunds. No real money moves."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable

from ..sdk import Component, Resource, State, ToolError, tool


class Customer(Resource):
    __table__ = "customers"
    __prefix__ = "cus"
    name: str
    email: str = ""


class Charge(Resource):
    __table__ = "charges"
    __prefix__ = "ch"
    customer: str
    amount: Decimal
    currency: str = "usd"
    description: str = ""
    status: str = "succeeded"
    amount_refunded: Decimal = Decimal("0")


class Refund(Resource):
    __table__ = "refunds"
    __prefix__ = "re"
    charge: str
    amount: Decimal
    reason: str = ""
    status: str = "succeeded"
    created_by: str = ""
    at: float = 0.0


class Payments(Component):
    """Payments: look up customers and charges, and issue refunds."""

    kind = "payments"
    view_kind = "ledger"
    resources = [Customer, Charge, Refund]

    def __init__(
        self,
        *,
        name: str = "payments",
        customers: Iterable[dict[str, Any]] = (),
        charges: Iterable[dict[str, Any]] = (),
        **kw: Any,
    ):
        super().__init__(name, **kw)
        self.customers = list(customers)
        self.charges = list(charges)

    def setup(self, s: State) -> None:
        for c in self.customers:
            s.add(Customer.model_validate(c))
        for c in self.charges:
            s.add(Charge.model_validate(c))

    @tool
    def get_customer(self, s: State, customer_id: str) -> Customer:
        """Get a customer by id."""
        return s.require(Customer, customer_id)

    @tool
    def list_charges(self, s: State, customer_id: str | None = None, limit: int = 20) -> list[Charge]:
        """List charges, optionally for one customer, newest last."""
        charges = s.all(Charge, customer=customer_id) if customer_id else s.all(Charge)
        return charges[-max(1, min(limit, 200)):]

    @tool
    def get_charge(self, s: State, charge_id: str) -> Charge:
        """Get one charge, including how much has been refunded."""
        return s.require(Charge, charge_id)

    @tool(mutating=True, risk="money")
    def create_refund(self, s: State, charge_id: str, amount: Decimal, reason: str = "") -> Refund:
        """Refund part or all of a charge. Amount is in the charge's currency units (e.g. 25.00)."""
        charge = s.require(Charge, charge_id)
        if amount <= 0:
            raise ToolError("invalid_amount", "Refund amount must be greater than zero.")
        remaining = charge.amount - charge.amount_refunded
        if amount > remaining:
            raise ToolError("amount_exceeds_charge", f"Only {remaining} of {charge.amount} can still be refunded.")
        refund = s.add(Refund(charge=charge.id, amount=amount, reason=reason, created_by=s.who, at=s.now))
        s.update(charge, amount_refunded=charge.amount_refunded + amount)
        s.emit("payments.refund", charge=charge.id, amount=str(amount), refund_id=refund.id, author=s.who)
        return refund

    @tool
    def list_refunds(self, s: State, charge_id: str | None = None) -> list[Refund]:
        """List refunds, optionally for one charge."""
        return s.all(Refund, charge=charge_id) if charge_id else s.all(Refund)

    def describe(self) -> list[str]:
        s = State(self, "system")
        lines = [f"charge {c.id}  {c.amount} {c.currency}  refunded {c.amount_refunded}" for c in s.all(Charge)]
        lines += [f"refund {r.id}  {r.amount} on {r.charge}  by {r.created_by}  ({r.reason})" for r in s.all(Refund)]
        return lines
