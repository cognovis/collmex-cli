"""Plan and run a bank statement import so that no statement row is doubled or lost.

Collmex replaces every statement day an import file touches: a file holding
part of a day removes the unbooked rows Collmex already had for that day and
breaks the balance. A day is therefore imported complete or not at all, decided
by comparing the file's rows of that day with Collmex's rows of that day.

A complete day keeps its booked rows: Collmex recognises them and adds only
the new ones (observed once, on one account). Each import therefore reads the
statement view again and fails when a row booked before is no longer booked.
"""

from __future__ import annotations

import re
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from .mt940 import Statement, Transaction
from .web import CollmexWeb, CollmexWebError, parse_collmex_date

AMOUNT_RE = re.compile(r"^-?(\d{1,3}(\.\d{3})+|\d+),\d{2}$")


class ImportConflictError(Exception):
    """Collmex and the file disagree about a day in a way an import would not repair."""


@dataclass(frozen=True)
class DayPlan:
    """What happens to one statement day of the file."""

    day: date
    action: str  # "import" or "skip"
    file_rows: int
    collmex_rows: int
    # Rows Collmex holds as "Später buchen" / "Nicht buchen" that the import returns to "Zu buchen".
    status_reset: int = 0
    # Booked rows Collmex holds on the day; an import must leave them booked.
    booked_rows: int = 0


def parse_collmex_amount(text: str) -> Decimal:
    """Parse an amount as the statement view prints it, e.g. ``-1.234,56``."""
    cleaned = text.strip().replace("\xa0", "")
    if not AMOUNT_RE.match(cleaned):
        raise CollmexWebError(f"Unreadable amount '{text}' in the Collmex statement view")
    return Decimal(cleaned.replace(".", "").replace(",", "."))


def _rows_by_day(collmex_rows: list[dict]) -> dict[date, list[dict]]:
    by_day: dict[date, list[dict]] = {}
    for row in collmex_rows:
        if row["status"] == "warning":
            continue
        day = parse_collmex_date(row["date"])
        if day is None:
            raise CollmexWebError(f"Unreadable date '{row['date']}' in the Collmex statement view")
        by_day.setdefault(day, []).append(row)
    return by_day


UMLAUTS = str.maketrans({"Ä": "AE", "Ö": "OE", "Ü": "UE", "ẞ": "SS"})


def _fold(text: str) -> str:
    return text.upper().replace("ß", "SS").translate(UMLAUTS)


def _squash(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", _fold(text))


def _line_identity(text: str) -> tuple[str, str]:
    """Purpose and counterparty name of a :86: field, without spaces and punctuation.

    A structured field carries the purpose in its ?20-?29 and ?60-?63
    subfields and the name in ?32 and ?33; MT940 breaks both in the middle of
    words. An unstructured field is purpose as a whole.
    """
    flat = text.replace("\n", "")
    subfields = re.findall(r"\?(\d{2})([^?]*)", flat)
    if not subfields:
        return _squash(flat), ""
    purpose = "".join(value for key, value in subfields if key[0] in "26")
    name = "".join(value for key, value in subfields if key in ("32", "33"))
    return _squash(purpose), _squash(name)


def _same_row(transaction: Transaction, row: dict) -> bool:
    """Whether a Collmex row shows this line of the file.

    The amount must be equal, the row's purpose must be the line's purpose,
    and where both carry a name (the part before the first comma of the row's
    name column) the names must be equal too. Texts are compared in full,
    never as a part of one another: "INV123" is not "INV1234". A pair with no
    text to compare proves nothing and does not match.
    """
    if parse_collmex_amount(row["amount"]) != transaction.amount:
        return False
    row_purpose, row_name = _squash(row.get("purpose", "")), _squash(row.get("name", "").split(",")[0])
    line_purpose, line_name = _line_identity(transaction.text)
    if row_purpose != line_purpose:
        return False
    if row_name and line_name:
        return row_name == line_name
    return bool(row_purpose)


def _compare_day(transactions: list[Transaction], rows: list[dict]) -> tuple[int, int, int]:
    """Pair each Collmex row with a line of its own in the file.

    Returns:
        The number of Collmex rows no line is left for, the number of lines
        Collmex shows no row for, and the number of rows and lines whose
        partner cannot be told: a row that fits lines with different texts,
        or a line that fits rows with different texts.
    """
    fits = [[_same_row(transaction, row) for transaction in transactions] for row in rows]
    ambiguous = sum(
        1 for row_fits in fits if len({transactions[i].text for i, fit in enumerate(row_fits) if fit}) > 1
    ) + sum(
        1
        for line_index in range(len(transactions))
        if len({(rows[r].get("purpose"), rows[r].get("name")) for r in range(len(rows)) if fits[r][line_index]}) > 1
    )
    row_of_line: dict[int, int] = {}

    def place(row_index: int, tried: set[int]) -> bool:
        for line_index, fit in enumerate(fits[row_index]):
            if line_index in tried or not fit:
                continue
            tried.add(line_index)
            if line_index not in row_of_line or place(row_of_line[line_index], tried):
                row_of_line[line_index] = row_index
                return True
        return False

    unmatched_rows = sum(1 for row_index in range(len(rows)) if not place(row_index, set()))
    return unmatched_rows, len(transactions) - len(row_of_line), ambiguous


def plan_days(transactions: list[Transaction], collmex_rows: list[dict]) -> list[DayPlan]:
    """Decide per day of the file whether it is imported complete or left out.

    Per day, each Collmex row is paired with a line of the file that has its
    amount and its text; a day where that pairing is not unique is a conflict:

    - Collmex holds no row of the day: import.
    - Every row has its line and every line its row: skip.
    - Every row has its line and lines are left over: import the complete
      day; Collmex recognises the rows it has, booked ones included.
    - Anything else is a conflict and stops the import of the account, as does
      a Collmex row on a day between the file's first and last day that the
      file does not hold at all.
    """
    collmex = _rows_by_day(collmex_rows)
    file_days: dict[date, list[Transaction]] = {}
    for transaction in transactions:
        file_days.setdefault(transaction.day, []).append(transaction)

    plans: list[DayPlan] = []
    conflicts: list[str] = []
    for day in sorted(file_days):
        rows = collmex.get(day, [])
        file_rows, collmex_rows_count = len(file_days[day]), len(rows)
        unmatched_rows, new_lines, ambiguous = _compare_day(file_days[day], rows)
        if ambiguous:
            conflicts.append(
                f"{day}: {ambiguous} row(s) of equal amount cannot be told apart by their text; "
                "compare this day by hand"
            )
            continue
        if unmatched_rows:
            conflicts.append(
                f"{day}: Collmex holds {unmatched_rows} row(s) that no row of the file matches by amount "
                "and text; an import would remove them"
            )
            continue
        booked = sum(1 for row in rows if row["status"] == "booked")
        if not new_lines:
            plans.append(DayPlan(day, "skip", file_rows, collmex_rows_count, booked_rows=booked))
        else:
            reset = sum(1 for row in rows if row["status"] in ("deferred", "excluded"))
            plans.append(
                DayPlan(day, "import", file_rows, collmex_rows_count, status_reset=reset, booked_rows=booked)
            )
    if file_days:
        conflicts.extend(
            f"{day}: Collmex holds {len(rows)} row(s), the file holds none for this day"
            for day, rows in sorted(collmex.items())
            if min(file_days) < day < max(file_days) and day not in file_days
        )
    if conflicts:
        raise ImportConflictError("Statement import stopped, nothing was uploaded. " + " | ".join(conflicts))
    return plans


def _booked(rows: list[dict]) -> Counter:
    """The booked rows of a day, each with its booking number."""
    return Counter(
        (row.get("booking_nr"), row["amount"], _squash(row.get("purpose", "")), _squash(row.get("name", "")))
        for row in rows
        if row["status"] == "booked"
    )


def import_statement(web: CollmexWeb, file: Path, account_name: str, dry_run: bool = False) -> dict:
    """Import the days of an MT940 file that Collmex does not hold completely.

    Reads Collmex's rows from the file's first day, plans every day, uploads a
    file reduced to the days to import, and reads the statement view again to
    confirm that each imported day now holds exactly the file's rows and that
    every row booked before is booked under its booking number as often as
    before: a booked row Collmex doubled would take the place of a new row.
    """
    statement = Statement.read(file)
    transactions = statement.transactions
    result: dict = {"status": "ok", "file": str(file), "account": account_name, "dry_run": dry_run,
                    "imported": 0, "auto_booked": 0, "days": [], "warnings": []}
    if not transactions:
        result["message"] = "The file holds no transactions"
        return result

    first_day = min(t.day for t in transactions)
    before = web.get_statements(account_name, date_from=first_day)
    plans = plan_days(transactions, before)
    result["days"] = [asdict(plan) for plan in plans]
    import_days = {plan.day for plan in plans if plan.action == "import"}
    if not import_days:
        result["message"] = "Collmex already holds every row of the file"
        return result
    reset = sum(plan.status_reset for plan in plans if plan.action == "import")
    if reset:
        result["warnings"].append(
            f"{reset} row(s) set to 'Später buchen' or 'Nicht buchen' return to 'Zu buchen' with this import"
        )
    if dry_run:
        result["message"] = f"Would import {len(import_days)} day(s); nothing was uploaded"
        return result

    with tempfile.TemporaryDirectory(prefix="collmex-import-") as workdir:
        reduced = Path(workdir) / file.name
        reduced.write_bytes(statement.with_days(import_days))
        result.update(web.upload_statement(reduced, account_name))

    after = web.get_statements(account_name, date_from=first_day)
    result["warnings"].extend(row["message"] for row in after if row["status"] == "warning")
    in_collmex = _rows_by_day(after)
    wrong = [
        str(day)
        for day in sorted(import_days)
        if _compare_day([t for t in transactions if t.day == day], in_collmex.get(day, [])) != (0, 0, 0)
    ]
    booked_before = _rows_by_day(before)
    changed = []
    for day in sorted(import_days):
        booked_after = _booked(in_collmex.get(day, []))
        if any(booked_after[row] != count for row, count in _booked(booked_before.get(day, [])).items()):
            changed.append(str(day))
    # Both checks run for every day before either is reported. A day whose rows equal the
    # file's is skipped by the next run, so this message is the only report of its bookings.
    problems = []
    if wrong:
        problems.append(f"the statement view differs from the file on {', '.join(wrong)}")
    if changed:
        problems.append(f"rows that were booked before are no longer booked as before on {', '.join(changed)}")
    if problems:
        raise CollmexWebError(
            f"Import ran ({result['imported']} rows), but {' and '.join(problems)}. Check these days and "
            "their bookings in Collmex now, before importing again: a later import reports a day whose "
            "rows equal the file's as complete and does not repeat the booking check"
        )
    result["message"] = (
        f"{result['imported']} Bankumsätze importiert, {result['auto_booked']} automatisch gebucht"
    )
    return result
