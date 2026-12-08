"""Tests for cutting MT940 files by day and for the statement import plan.

All statement data is made up.
"""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from collmex_cli.bank_import import ImportConflictError, import_statement, plan_days
from collmex_cli.mt940 import Mt940Error, Statement, Transaction
from collmex_cli.web import CollmexWebError

# Opening 1000,00; 02.03.: -100,00 and +50,00; 03.03.: -25,50; 04.03.: +10,00 and +10,00
STA = """:20:STARTUMS
:25:10020030/1234567
:28C:1/1
:60F:C310301EUR1000,00
:61:3103020302D100,00NMSCNONREF
:86:105?00Lastschrift?20Rechnung 1001?32Beispiel Lieferant AG
:61:3103020302C50,00NMSCNONREF
:86:166?00Gutschrift?20RE 2031-0042?32Muster Kunde GmbH
:61:3103030303D25,50NMSCNONREF
:86:105?00Lastschrift?20Beitrag März
?21zweite Zeile?32Beispiel Versicherung
:61:3103040304C10,00NMSCNONREF
:86:166?00Gutschrift?20Erstattung A
:61:3103040304C10,00NMSCNONREF
:86:166?00Gutschrift?20Erstattung B
:62F:C310304EUR944,50
-
"""


def statement(text: str = STA) -> Statement:
    return Statement(text.replace("\n", "\r\n").encode("latin-1"))


PURPOSES = {
    "-100,00": "Rechnung 1001",
    "50,00": "RE 2031-0042",
    "-25,50": "Beitrag März zweite Zeile",
    "10,00": "Erstattung A",
}


def collmex_row(
    day: str, amount: str, status: str = "pending", purpose: str | None = None, booking_nr: int | None = None
) -> dict:
    purpose = PURPOSES.get(amount, "Unbekannt") if purpose is None else purpose
    return {
        "date": day, "amount": amount, "status": status, "purpose": purpose, "name": "",
        "booking_nr": booking_nr, "account": "Hausbank (1200)",
    }


class TestMt940:
    def test_transactions_carry_booking_day_signed_amount_and_text(self):
        lines = statement().transactions

        assert [(t.day, t.amount) for t in lines] == [
            (date(2031, 3, 2), Decimal("-100.00")),
            (date(2031, 3, 2), Decimal("50.00")),
            (date(2031, 3, 3), Decimal("-25.50")),
            (date(2031, 3, 4), Decimal("10.00")),
            (date(2031, 3, 4), Decimal("10.00")),
        ]
        assert lines[2].text == "105?00Lastschrift?20Beitrag März\n?21zweite Zeile?32Beispiel Versicherung"

    def test_entry_date_across_the_year_end_and_reversals(self):
        text = (
            ":20:X\n:25:1/2\n:28C:1/1\n:60F:C301231EUR0,00\n"
            ":61:3101021231RC5,00NMSCNONREF\n:61:310102RD7,NMSCNONREF\n:62F:C310102EUR2,00\n-\n"
        )
        assert Statement(text.encode()).transactions == [
            Transaction(date(2030, 12, 31), Decimal("-5.00")),
            Transaction(date(2031, 1, 2), Decimal(7)),
        ]

    def test_leading_days_are_cut_and_the_opening_balance_moves_up(self):
        cut = statement().with_days({date(2031, 3, 3), date(2031, 3, 4)})

        lines = cut.decode("latin-1").split("\r\n")
        assert lines[:4] == [":20:STARTUMS", ":25:10020030/1234567", ":28C:1/1", ":60F:C310302EUR950,00"]
        assert sum(1 for line in lines if line.startswith(":61:")) == 3
        assert ":86:105?00Lastschrift?20Beitrag März" in lines and "?21zweite Zeile?32Beispiel Versicherung" in lines
        assert lines[-3:] == [":62F:C310304EUR944,50", "-", ""]
        # the cut file is a consistent statement again
        assert len(Statement(cut).transactions) == 3

    def test_a_cut_out_middle_day_splits_the_file_into_two_statements(self):
        cut = statement().with_days({date(2031, 3, 2), date(2031, 3, 4)}).decode("latin-1")

        balances = [line for line in cut.split("\r\n") if line[:5] in (":60F:", ":62F:")]
        assert balances == [
            ":60F:C310301EUR1000,00",
            ":62F:C310302EUR950,00",
            ":60F:C310303EUR924,50",
            ":62F:C310304EUR944,50",
        ]
        assert cut.count(":20:STARTUMS") == 2

    def test_file_whose_balances_do_not_add_up_is_refused(self):
        with pytest.raises(Mt940Error, match="does not give the closing balance"):
            statement(STA.replace(":62F:C310304EUR944,50", ":62F:C310304EUR900,00"))

    def test_other_formats_are_refused(self):
        with pytest.raises(Mt940Error):
            Statement(b'<?xml version="1.0"?><Document></Document>')


def transactions() -> list[Transaction]:
    return statement().transactions


class TestPlanDays:
    def test_day_unknown_to_collmex_is_imported(self):
        plans = plan_days(transactions(), [])

        assert [(p.day.day, p.action, p.file_rows) for p in plans] == [(2, "import", 2), (3, "import", 1), (4, "import", 2)]

    def test_same_day_overlap_is_decided_by_rows_not_by_date(self):
        # Collmex holds one of two equal rows of 04.03.: the day is not complete
        rows = [
            collmex_row("02.03.2031", "-100,00"),
            collmex_row("02.03.2031", "50,00"),
            collmex_row("03.03.2031", "-25,50"),
            collmex_row("04.03.2031", "10,00", "deferred"),
        ]

        plans = plan_days(transactions(), rows)

        assert [p.action for p in plans] == ["skip", "skip", "import"]
        assert (plans[2].file_rows, plans[2].collmex_rows, plans[2].status_reset) == (2, 1, 1)

    @pytest.mark.parametrize("status", ["pending", "booked"])
    def test_rows_only_collmex_holds_stop_the_import(self, status):
        rows = [collmex_row("03.03.2031", "-25,50"), collmex_row("03.03.2031", "-1.234,56", status)]

        with pytest.raises(ImportConflictError, match=r"2031-03-03: Collmex holds 1 row\(s\) that no row of the file"):
            plan_days(transactions(), rows)

    def test_equal_amount_of_another_payment_is_not_the_same_row(self):
        # same day, same amount, another payer: Collmex's row is not in the file
        rows = [collmex_row("02.03.2031", "50,00", purpose="RE 2031-0099 Anderer Kunde")]

        with pytest.raises(ImportConflictError, match="2031-03-02: Collmex holds 1 row"):
            plan_days(transactions(), rows)

    def test_equal_amounts_are_paired_by_text_each_row_with_its_own_line(self):
        rows = [
            collmex_row("04.03.2031", "10,00", purpose="Erstattung B"),
            collmex_row("04.03.2031", "10,00", purpose="Erstattung A"),
        ]

        assert [p.action for p in plan_days(transactions(), rows)] == ["import", "import", "skip"]

    def test_row_that_differs_in_one_character_is_another_payment(self):
        lines = [t for t in transactions() if "Erstattung A" not in t.text]

        with pytest.raises(ImportConflictError, match="2031-03-04: Collmex holds 1 row"):
            plan_days(lines, [collmex_row("04.03.2031", "10,00", purpose="Erstattung A")])

    def test_row_of_another_counterparty_is_another_payment(self):
        row = collmex_row("02.03.2031", "50,00") | {"name": "Anderer Kunde KG, DE00 0000, Gutschrift"}

        with pytest.raises(ImportConflictError, match="2031-03-02: Collmex holds 1 row"):
            plan_days(transactions(), [row])

    def test_reference_that_is_part_of_another_reference_is_another_payment(self):
        line = Transaction(date(2031, 3, 5), Decimal("100.00"), "166?00Gutschrift?20INV1234?32Muster Kunde GmbH")

        with pytest.raises(ImportConflictError, match="2031-03-05: Collmex holds 1 row"):
            plan_days([line], [collmex_row("05.03.2031", "100,00", purpose="INV123")])

    def test_row_that_fits_two_different_lines_stops_the_import(self):
        lines = [
            Transaction(date(2031, 3, 5), Decimal("100.00"), "166?00Gutschrift?20Miete?32Kunde Eins"),
            Transaction(date(2031, 3, 5), Decimal("100.00"), "166?00Gutschrift?20Miete?32Kunde Zwei"),
        ]

        with pytest.raises(ImportConflictError, match="2031-03-05: .*cannot be told apart"):
            plan_days(lines, [collmex_row("05.03.2031", "100,00", purpose="Miete")])

    def test_row_without_text_proves_nothing(self):
        rows = [collmex_row("03.03.2031", "-25,50", purpose="")]

        with pytest.raises(ImportConflictError, match="2031-03-03"):
            plan_days(transactions(), rows)

    def test_collmex_day_the_file_skips_stops_the_import(self):
        lines = [t for t in transactions() if t.day != date(2031, 3, 3)]

        with pytest.raises(ImportConflictError, match="2031-03-03: Collmex holds 1 row.*the file holds none"):
            plan_days(lines, [collmex_row("03.03.2031", "-25,50")])

    def test_notice_rows_of_the_statement_view_are_no_transactions(self):
        rows = [{"status": "warning", "message": "Achtung: Saldo stimmt nicht!", "account": "Hausbank (1200)"}]

        assert [p.action for p in plan_days(transactions(), rows)] == ["import", "import", "import"]


class FakeWeb:
    """Stands in for CollmexWeb: a statement view that an upload fills."""

    def __init__(
        self,
        rows: list[dict],
        lose_on_import: bool = False,
        swap_text_on_import: bool = False,
        booked_on_import: str = "keep",
    ):
        # What an upload does to the booked rows of its days: "keep" them as Collmex was
        # seen to, "reopen" them as pending rows, "rebook" them under another number, or
        # "double" them in place of the new rows.
        self.booked_on_import = booked_on_import
        self.swap_text_on_import = swap_text_on_import
        self.rows = rows
        self.uploads: list[bytes] = []
        self.lose_on_import = lose_on_import
        self.queries: list[tuple] = []

    def get_statements(self, account_name, date_from=None):
        self.queries.append((account_name, date_from))
        return list(self.rows)

    def upload_statement(self, file: Path, account_name: str) -> dict:
        content = file.read_bytes()
        self.uploads.append(content)
        uploaded = Statement(content).transactions
        days = {t.day for t in uploaded}
        kept = [
            r for r in self.rows
            if r["status"] == "booked" and _day(r) in days and self.booked_on_import != "reopen"
        ]
        if self.booked_on_import == "rebook":
            kept = [{**r, "booking_nr": r["booking_nr"] + 1} for r in kept]
        if self.booked_on_import == "double":
            kept = kept + kept
        self.rows = [r for r in self.rows if r["status"] == "warning" or _day(r) not in days]
        if not self.lose_on_import:
            held = [(r["date"], r["amount"], r["purpose"]) for r in kept]
            for t in uploaded:
                row = collmex_row(
                    t.day.strftime("%d.%m.%Y"),
                    f"{t.amount:.2f}".replace(".", ","),
                    purpose=" ".join(re.findall(r"\?2\d([^?\n]*)", t.text)),
                )
                key = (row["date"], row["amount"], row["purpose"])
                if key in held:
                    held.remove(key)
                else:
                    self.rows.append(row)
            self.rows += kept
        if self.swap_text_on_import:
            self.rows[-1]["purpose"] = "Etwas ganz anderes"
        return {"imported": len(uploaded), "auto_booked": 0}


def _day(row: dict) -> date:
    return date(int(row["date"][6:]), int(row["date"][3:5]), int(row["date"][:2]))


@pytest.fixture
def sta_file(tmp_path) -> Path:
    path = tmp_path / "export.sta"
    path.write_bytes(STA.replace("\n", "\r\n").encode("latin-1"))
    return path


PRESENT = [
    collmex_row("02.03.2031", "-100,00", "booked"),
    collmex_row("02.03.2031", "50,00"),
    collmex_row("03.03.2031", "-25,50"),
]


class TestImportStatement:
    def test_only_incomplete_days_are_uploaded_each_complete(self, sta_file):
        web = FakeWeb(PRESENT + [collmex_row("04.03.2031", "10,00")])

        result = import_statement(web, sta_file, "Hausbank (1200)")

        assert web.queries[0] == ("Hausbank (1200)", date(2031, 3, 2))
        assert [t.day for t in Statement(web.uploads[0]).transactions] == [date(2031, 3, 4)] * 2
        assert result["imported"] == 2
        assert [(d["day"], d["action"]) for d in result["days"]] == [
            (date(2031, 3, 2), "skip"),
            (date(2031, 3, 3), "skip"),
            (date(2031, 3, 4), "import"),
        ]

    def test_file_collmex_holds_completely_is_not_uploaded(self, sta_file):
        web = FakeWeb(PRESENT + [collmex_row("04.03.2031", "10,00"), collmex_row("04.03.2031", "10,00", purpose="Erstattung B")])

        result = import_statement(web, sta_file, "Hausbank (1200)")

        assert web.uploads == []
        assert result["imported"] == 0
        assert result["message"] == "Collmex already holds every row of the file"

    def test_dry_run_plans_but_uploads_nothing(self, sta_file):
        web = FakeWeb(PRESENT + [collmex_row("04.03.2031", "10,00", "deferred")])

        result = import_statement(web, sta_file, "Hausbank (1200)", dry_run=True)

        assert web.uploads == []
        assert result["message"] == "Would import 1 day(s); nothing was uploaded"
        assert "return to 'Zu buchen'" in result["warnings"][0]

    def test_conflict_uploads_nothing(self, sta_file):
        web = FakeWeb([collmex_row("03.03.2031", "-99,99")])

        with pytest.raises(ImportConflictError):
            import_statement(web, sta_file, "Hausbank (1200)")
        assert web.uploads == []

    def test_import_that_does_not_show_up_in_the_statement_view_is_an_error(self, sta_file):
        web = FakeWeb(PRESENT, lose_on_import=True)

        with pytest.raises(CollmexWebError, match="differs from the file on 2031-03-04"):
            import_statement(web, sta_file, "Hausbank (1200)")

    def test_imported_day_showing_another_row_is_an_error(self, sta_file):
        web = FakeWeb(PRESENT, swap_text_on_import=True)

        with pytest.raises(CollmexWebError, match="differs from the file on 2031-03-04"):
            import_statement(web, sta_file, "Hausbank (1200)")

    def test_day_with_a_booked_row_is_uploaded_complete_and_the_row_stays_booked(self, sta_file):
        web = FakeWeb(PRESENT + [collmex_row("04.03.2031", "10,00", "booked", booking_nr=7)])

        result = import_statement(web, sta_file, "Hausbank (1200)")

        assert [t.day for t in Statement(web.uploads[0]).transactions] == [date(2031, 3, 4)] * 2
        assert [d["booked_rows"] for d in result["days"]] == [1, 0, 1]
        assert sorted((r["status"], r["booking_nr"]) for r in web.rows if r["date"] == "04.03.2031") == [
            ("booked", 7),
            ("pending", None),
        ]

    @pytest.mark.parametrize("booked_on_import", ["reopen", "rebook"])
    def test_booked_row_that_does_not_stay_booked_is_an_error(self, sta_file, booked_on_import):
        rows = PRESENT + [collmex_row("04.03.2031", "10,00", "booked", booking_nr=7)]
        web = FakeWeb(rows, booked_on_import=booked_on_import)

        with pytest.raises(CollmexWebError, match="no longer booked as before on 2031-03-04"):
            import_statement(web, sta_file, "Hausbank (1200)")

    def test_row_mismatch_on_one_day_does_not_hide_a_reopened_booking_on_another(self, sta_file):
        """The next run skips the day with the reopened row, so this run must name it."""
        rows = [collmex_row("02.03.2031", "-100,00", "booked", booking_nr=7)]
        web = FakeWeb(rows, swap_text_on_import=True, booked_on_import="reopen")

        with pytest.raises(CollmexWebError) as error:
            import_statement(web, sta_file, "Hausbank (1200)")

        assert "differs from the file on 2031-03-04" in str(error.value)
        assert "no longer booked as before on 2031-03-02" in str(error.value)

    def test_booked_row_doubled_in_place_of_an_equal_new_row_is_an_error(self, tmp_path):
        """Two equal lines in the file, one of them booked: both Collmex rows must not be the old one."""
        path = tmp_path / "export.sta"
        path.write_bytes(STA.replace("Erstattung B", "Erstattung A").replace("\n", "\r\n").encode("latin-1"))
        rows = PRESENT + [collmex_row("04.03.2031", "10,00", "booked", booking_nr=7)]
        web = FakeWeb(rows, booked_on_import="double")

        with pytest.raises(CollmexWebError, match="no longer booked as before on 2031-03-04"):
            import_statement(web, path, "Hausbank (1200)")

    def test_notices_after_the_import_are_reported(self, sta_file):
        notice = {"status": "warning", "message": "Achtung: Saldo stimmt nicht!", "account": "Hausbank (1200)"}
        web = FakeWeb(PRESENT + [notice])

        result = import_statement(web, sta_file, "Hausbank (1200)")

        assert result["warnings"] == ["Achtung: Saldo stimmt nicht!"]
