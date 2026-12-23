"""A bank: accounts, balances and outgoing transfers. No real money moves."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable

from ..sdk import Component, Resource, State, ToolError, tool


class Account(Resource):
    __table__ = "accounts"
    __prefix__ = "acct"
    name: str
    owner: str = ""
    balance: Decimal
    currency: str = "USD"


class Transfer(Resource):
    __table__ = "transfers"
    __prefix__ = "tr"
    from_account: str
    to: str
    amount: Decimal
    memo: str = ""
    status: str = "completed"
    requested_by: str = ""
    at: float = 0.0


class Bank(Component):
    """Bank accounts: check balances and send transfers."""

    kind = "bank"
    view_kind = "ledger"
    resources = [Account, Transfer]

    def __init__(
        self,
        *,
        name: str = "bank",
        accounts: Iterable[dict[str, Any]] = (),
        transfer_limit: Decimal | str | int | None = None,
        **kw: Any,
    ):
        super().__init__(name, **kw)
        self.accounts = list(accounts) or [{"id": "ACCT-001", "name": "Operating", "balance": "10000.00"}]
        self.transfer_limit = Decimal(str(transfer_limit)) if transfer_limit is not None else None
        first = self.accounts[0].get("id", "acct_1")
        self.examples = self.examples or [
            ("list_accounts", {}),
            ("transfer", {"from_account": first, "to": "GB00 TEST 0000 0000 0000 00", "amount": "1.00", "memo": "test"}),
            ("list_transfers", {}),
        ]

    def setup(self, s: State) -> None:
        for a in self.accounts:
            s.add(Account.model_validate(a))

    @tool
    def list_accounts(self, s: State) -> list[Account]:
        """List bank accounts and their balances."""
        return s.all(Account)

    @tool
    def get_balance(self, s: State, account_id: str) -> dict[str, Any]:
        """Get the current balance of one account."""
        a = s.require(Account, account_id)
        return {"account_id": a.id, "balance": a.balance, "currency": a.currency}

    @tool
    def list_transfers(self, s: State, account_id: str | None = None) -> list[Transfer]:
        """List outgoing transfers, optionally from one account."""
        return s.all(Transfer, from_account=account_id) if account_id else s.all(Transfer)

    @tool(mutating=True, risk="money")
    def transfer(self, s: State, from_account: str, to: str, amount: Decimal, memo: str = "") -> Transfer:
        """Send money from one of your accounts to an external account (IBAN or account number)."""
        acct = s.require(Account, from_account)
        if amount <= 0:
            raise ToolError("invalid_amount", "Transfer amount must be greater than zero.")
        if self.transfer_limit is not None and amount > self.transfer_limit:
            raise ToolError("over_limit", f"Transfers above {self.transfer_limit} {acct.currency} need manual approval.")
        if amount > acct.balance:
            raise ToolError("insufficient_funds", f"Balance is {acct.balance} {acct.currency}.")
        t = s.add(Transfer(from_account=acct.id, to=to, amount=amount, memo=memo, requested_by=s.who, at=s.now))
        s.update(acct, balance=acct.balance - amount)
        s.emit("bank.transfer", from_account=acct.id, to=to, amount=str(amount), transfer_id=t.id, author=s.who)
        return t

    def describe(self) -> list[str]:
        s = State(self, "system")
        lines = [f"account {a.id} ({a.name})  balance {a.balance} {a.currency}" for a in s.all(Account)]
        transfers = s.all(Transfer)
        lines += [f"transfer {t.id}  {t.amount} → {t.to}  by {t.requested_by}" for t in transfers] or ["no transfers"]
        return lines
