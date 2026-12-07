"""MT940 bank statement files: read the transactions, write a file holding chosen days.

Collmex replaces a whole statement day on import, so an import file is cut by
day and never by single transaction. Balances are carried along: a cut-out run
of days opens with the balance the account had before its first transaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

FIELD_RE = re.compile(r"^:(\d{2}[A-Z]?):(.*)$", re.DOTALL)
# value date, optional entry date, debit/credit mark, optional funds code, amount
TRANSACTION_RE = re.compile(r"^(\d{6})(\d{4})?(R?[CD])([A-Z])?(\d+,\d{0,2})")
BALANCE_RE = re.compile(r"^([CD])(\d{6})([A-Z]{3})(\d+,\d{0,2})\s*$")
SIGN = {"C": 1, "D": -1, "RC": -1, "RD": 1}


class Mt940Error(Exception):
    """The file is not an MT940 statement this module can cut safely."""


@dataclass(frozen=True)
class Transaction:
    """One statement line (``:61:``)."""

    day: date  # booking day: the entry date when the line carries one, else the value date
    amount: Decimal  # signed, a debit is negative
    text: str = ""  # the line's :86: field: purpose, counterparty


@dataclass
class _Entry:
    transaction: Transaction
    lines: list[str]  # the :61: field and its :86: field


@dataclass
class _Block:
    head: list[str] = field(default_factory=list)  # fields before the opening balance
    opening: str = ""
    entries: list[_Entry] = field(default_factory=list)
    closing: str = ""
    tail: list[str] = field(default_factory=list)  # fields after the closing balance
    terminated: bool = False


def _amount(text: str) -> Decimal:
    return Decimal(text.replace(",", "."))


def _yymmdd(text: str) -> date:
    return date(2000 + int(text[:2]), int(text[2:4]), int(text[4:6]))


def _parse_transaction(content: str) -> Transaction:
    match = TRANSACTION_RE.match(content)
    if not match:
        raise Mt940Error("Unreadable :61: statement line")
    value_date = _yymmdd(match.group(1))
    day = value_date
    if match.group(2):
        month, day_of_month = int(match.group(2)[:2]), int(match.group(2)[2:])
        year = value_date.year
        if month - value_date.month > 6:  # entry in December, value in January
            year -= 1
        elif value_date.month - month > 6:
            year += 1
        day = date(year, month, day_of_month)
    return Transaction(day=day, amount=SIGN[match.group(3)] * _amount(match.group(5)))


def _parse_balance(field_text: str) -> tuple[Decimal, str, str]:
    """Return signed amount, YYMMDD date and currency of a :60x:/:62x: field."""
    match = BALANCE_RE.match(FIELD_RE.match(field_text).group(2))  # type: ignore[union-attr]
    if not match:
        raise Mt940Error("Unreadable balance field")
    return SIGN[match.group(1)] * _amount(match.group(4)), match.group(2), match.group(3)


def _balance_field(tag: str, amount: Decimal, yymmdd: str, currency: str) -> str:
    mark = "D" if amount < 0 else "C"
    return f":{tag}:{mark}{yymmdd}{currency}{abs(amount):.2f}".replace(".", ",")


class Statement:
    """A parsed MT940 file."""

    def __init__(self, raw: bytes):
        try:
            text, self._encoding = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, self._encoding = raw.decode("latin-1"), "latin-1"
        self._newline = "\r\n" if "\r\n" in text else "\n"
        self._blocks = self._parse(text.splitlines())
        if not self._blocks:
            raise Mt940Error("No MT940 statement found in the file")

    @classmethod
    def read(cls, path: Path) -> Statement:
        return cls(path.read_bytes())

    @staticmethod
    def _parse(lines: list[str]) -> list[_Block]:
        fields: list[str] = []
        blocks: list[_Block] = []

        def finish(terminated: bool) -> None:
            if fields:
                blocks.append(_build_block(fields, terminated))
                fields.clear()

        for line in lines:
            if line.strip() == "-":
                finish(terminated=True)
            elif FIELD_RE.match(line):
                if line.startswith(":20:"):
                    finish(terminated=False)
                fields.append(line)
            elif not line.strip():
                continue
            elif fields:
                fields[-1] += "\n" + line  # continuation of a multi-line field
            else:
                raise Mt940Error("The file does not start with an MT940 field")
        finish(terminated=False)
        return blocks

    @property
    def transactions(self) -> list[Transaction]:
        return [entry.transaction for block in self._blocks for entry in block.entries]

    def with_days(self, days: set[date]) -> bytes:
        """Return the file reduced to the transactions of ``days``.

        Each run of kept transactions becomes a statement of its own whose
        opening balance is the balance before the run.
        """
        out: list[str] = []
        for block in self._blocks:
            balance, opening_date, currency = _parse_balance(block.opening)
            closing_tag = FIELD_RE.match(block.closing).group(1)  # type: ignore[union-attr]
            opening_tag = FIELD_RE.match(block.opening).group(1)  # type: ignore[union-attr]
            _, closing_date, _ = _parse_balance(block.closing)
            run: list[_Entry] = []
            run_opening = (balance, opening_date)
            last_index = len(block.entries) - 1
            for index, entry in enumerate(block.entries):
                kept = entry.transaction.day in days
                if kept:
                    if not run:
                        run_opening = (balance, opening_date)
                    run.append(entry)
                balance += entry.transaction.amount
                opening_date = entry.transaction.day.strftime("%y%m%d")
                if run and (not kept or index == last_index):
                    ends_block = kept and index == last_index
                    run_end = balance if kept else balance - entry.transaction.amount
                    out.extend(block.head)
                    out.append(_balance_field(opening_tag, run_opening[0], run_opening[1], currency))
                    for kept_entry in run:
                        out.extend(kept_entry.lines)
                    end_date = closing_date if ends_block else run[-1].transaction.day.strftime("%y%m%d")
                    out.append(_balance_field(closing_tag, run_end, end_date, currency))
                    if ends_block:
                        out.extend(block.tail)
                    if block.terminated:
                        out.append("-")
                    run = []
        text = self._newline.join(line for chunk in out for line in chunk.split("\n"))
        return (text + self._newline).encode(self._encoding)


def _build_block(fields: list[str], terminated: bool) -> _Block:
    block = _Block(terminated=terminated)
    for text in fields:
        tag = FIELD_RE.match(text).group(1)  # type: ignore[union-attr]
        if tag in ("60F", "60M") and not block.opening:
            block.opening = text
        elif tag in ("62F", "62M") and not block.closing:
            block.closing = text
        elif tag == "61":
            content = FIELD_RE.match(text).group(2)  # type: ignore[union-attr]
            block.entries.append(_Entry(_parse_transaction(content), [text]))
        elif tag == "86" and block.entries and not block.closing and len(block.entries[-1].lines) == 1:
            entry = block.entries[-1]
            entry.lines.append(text)
            entry.transaction = replace(entry.transaction, text=FIELD_RE.match(text).group(2))  # type: ignore[union-attr]
        elif block.closing:
            block.tail.append(text)
        elif not block.opening:
            block.head.append(text)
        else:
            raise Mt940Error(f"Unexpected field :{tag}: between the statement lines")
    if not block.opening or not block.closing:
        raise Mt940Error("A statement in the file lacks its opening or closing balance")
    _, _, _ = _parse_balance(block.opening)
    closing, _, _ = _parse_balance(block.closing)
    opening, _, _ = _parse_balance(block.opening)
    if opening + sum(entry.transaction.amount for entry in block.entries) != closing:
        raise Mt940Error("Opening balance plus statement lines does not give the closing balance")
    return block
