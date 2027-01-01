"""Booking rows as Collmex answers ACCDOC_GET."""

from datetime import date

import pytest

from collmex_cli.models import AccountingDocument


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("28.11.2026", date(2026, 11, 28)),
        ("20261128", date(2026, 11, 28)),
        ("20261128.0", date(2026, 11, 28)),
        ("", None),
        ("0", None),
        ("0.0", None),
    ],
)
def test_booking_row_dates(raw: str, expected: date | None) -> None:
    booking = AccountingDocument.from_csv_row(["ACCDOC", "1", "2026", "649", raw, raw])

    assert (booking.document_date, booking.booked_date) == (expected, expected)
