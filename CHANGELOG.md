## [Unreleased]

### Fixed

- **`bookings` and `unmatched` show booking dates**: Collmex sends the document and booking date of a booking as `DD.MM.YYYY`, which was read as no date without a message. (cognovis/collmex-cli#40)

## [2026.12.1] - 2026-12-14

### Fixed

- **`import-statements` pairs a row whose counterparty name holds a comma**: the statement view's name column was cut at its first comma, so a name like "Github, Inc. San Francisco" never equalled the file's name and the import stopped with "Collmex holds 1 row(s) that no row of the file matches" on every later run of that account. The file's name now has to equal the column up to any of its commas, still in full and never as a part of a longer name. (cognovis/collmex-cli#37)

## [2026.12.0] - 2026-12-07

### Fixed

- **A booking Collmex created without returning its number is no longer reported as failed**: `vendor-invoice` raised "response did not include NEW_OBJECT_ID" although Collmex had created the booking, so a retry booked it twice. Like `customer-invoice`, it now reports `created` with `buchungsnummer: null` when Collmex confirms the write with a success message, and both commands add a note to read the booking back instead of running the command again. A response with neither a booking number nor a success message is an error that says the outcome is unknown. (cognovis/collmex-cli#32)
- **Web commands run without hand-driven browser steps**: `bank-statements`, `pending-bookings`, `upload-statement` and `import-statements` drive the Collmex forms by field name and read the result from the page's HTML; no accessibility-snapshot refs are involved, so the reload Collmex triggers when the bank account changes no longer breaks them. The browser is configurable (`[web] browser`, `COLLMEX_WEB_BROWSER`) and falls back to an installed one, and the wrapper sets a short `PWTEST_SOCKETS_DIR` itself. (cognovis/collmex-cli#30)
- **A web command no longer logs other sessions out needlessly**: Collmex allows one session per web user. An open playwright-cli session is reused and left open, a login happens only when Collmex shows the login form, and the command says so when it logged in. `[web] keep_session` / `COLLMEX_WEB_KEEP_SESSION=1` keep the browser for the next command. (cognovis/collmex-cli#30)
- **The web password stays off the command line**: the login runs from a private file instead of a `playwright-cli fill` argument, and the password is removed from error text. (cognovis/collmex-cli#30)
- **Statement imports keep days complete**: Collmex replaces every statement day an import touches. `import-statements` and `upload-statement` compare an MT940 file with the statement view row by row per day, by amount and text, upload only days Collmex does not hold completely, each of them complete, stop on a conflict, and confirm the result in the statement view. `--dry-run` shows the plan. `import-statements` starts at the last statement row instead of the last booking. (cognovis/collmex-cli#30)

### Changed

- **`bank-status` reads the statement view**: `last_date` is the date of the last imported statement row per account, and an account without any statement row carries a `reason` instead. The API-based lookup reported `null` for accounts with statement rows; its `fiscal_year` and `booking_count` fields and the `--year` option are gone, and `--account` takes a config name or number. (cognovis/collmex-cli#30)
- **Statement rows can carry notices**: a notice Collmex shows between statement rows, such as "Achtung: Saldo stimmt nicht!", appears in `bank-statements --json` as an entry with `status: "warning"` and in `pending-bookings --json` as `{"warning": ...}`. `bank-statements` gained `--to` and accepts ISO dates. `upload-statement` gained `--dry-run` and `--unchecked`, and its JSON result reports `imported` and `auto_booked`. (cognovis/collmex-cli#30)

- **No Library copies in the repository**: the skills, agents and standards Library's per-repository sync committed under `.agents/`, `.claude/skills`, `.claude/agents` and `.codex/agents` are removed; they now come from the `cognovis` plugin. The toolchain version check that CI and the pre-push preflight run moved into the repository as `scripts/ci/check_toolchain_versions.py`, with its tests in `tests/`. (cognovis/collmex-cli#24)

## [2026.10.0] - 2026-10-05

### Fixed

- **ZUGFeRD invoice validation works with factur-x 7**: factur-x 7.1 renamed the bundled EN 16931 Schematron to `FACTUR-X_EN16931.xslt`, so every invoice failed with `invalid fields: en16931_rules`. The check now uses the factur-x 7 file and falls back to the earlier `Factur-X_1.09_EN16931.xsl`. If neither file is installed, generation fails with an error that names the expected paths and does not report the invoice as invalid. The Schematron rules are unchanged. (cognovis/collmex-cli#11)
- **Reproducible dependency set**: `uv.lock` is now committed, and CI and the release tests install from it with `--locked`.

## [2026.05.13] - 2026-05-23

### Fixed

- **`customer-invoice` no longer errors on a successful booking**: A successful CMXUMS import confirms with a `MESSAGE` row only and never returns a `NEW_OBJECT_ID`, so `create_customer_invoice` previously raised `Collmex response did not include NEW_OBJECT_ID for created booking` on success — risking duplicate bookings on retry. New `find_new_object_id()` returns `None` instead of raising; `create_customer_invoice` now returns `int | None` and the CLI omits the `Buchungsnummer` line when Collmex returns none. (collmex-cli-30p)
- **`customer-zugferd-create` renders the contact person**: The recipient `z.Hd.` line was hardcoded to `None` and never appeared. It is now built from the customer's title/first/last name when the address is a company (e.g. `z.Hd. Dr. Tobias Gantner`). (collmex-cli-9hb)

### Added

- **`customer-create --salutation` / `--title`**: Store a salutation (Anrede) and title (e.g. `Dr.`) on the customer record so it can be rendered on outgoing invoices.

## [2026.05.12] - 2026-05-23

### Added

- **Race-safe invoice number reservation for `customer-invoice` skill**: `invoice_number.py` now appends each chosen number to a local JSONL reservation file (`~/Documents/cognovis/Buchhaltung/rechnungsnummern-reservierungen.jsonl`) before returning, preventing duplicate numbers when multiple invoice runs overlap.
  - Reservation is held under `fcntl.flock(LOCK_EX)` so the read-max and append are atomic — no TOCTOU window.
  - File is created with parents on first use; permissions are enforced to `0o600` (user-only).
  - `fsync` is called before the lock is released — a write failure raises and does not return the proposed number.
  - A second concurrent call in the same second sees the prior reservation and returns sequence+1.

- **Buchungsnummer capture for `customer-invoice` and `vendor-invoice`**: Both commands now return the Collmex booking number (`buchungsnummer`) from the `NEW_OBJECT_ID` response field.
  - `collmex customer-invoice --json` output includes `"buchungsnummer": <int>` alongside the existing `status` and `invoice` fields.
  - `collmex vendor-invoice --json` returns the same `"buchungsnummer": <int>` field (symmetric).
  - Missing `NEW_OBJECT_ID` in the Collmex response causes a non-zero exit with a clear error — no silent null or zero.
  - Console output (non-JSON mode) prints `Buchungsnummer: <int>` after the invoice number.
- **Buchungsnummer in bookkeeping mail**: The `customer-invoice` skill (step 8) now passes `BUCHUNGSNUMMER` to `create_mail_drafts.sh`.
  - Subject of the bookkeeping draft: `Rechnung <Rechnungsnummer> — Buchung <Buchungsnummer>`.
  - Body mentions the booking number and notes it can be used in Collmex under `Beleg → Zuordnung`.
  - `BUCHUNGSNUMMER` is optional; when absent, the script falls back to the previous subject/body format.

- **`customer-invoice` skill**: Interactive agent workflow for creating outgoing cognovis invoices end-to-end.
  - Collects billable positions from Timing.app (`query_timing_entries`) and travel costs from MoneyMoney or manual mileage entry.
  - Calls `collmex customer-zugferd-create` to generate a ZUGFeRD PDF/A-3 and sidecar XML, then books the invoice via `collmex customer-invoice`.
  - Creates two visible Apple Mail drafts (customer copy and Steuerberater Koch) — no automatic sending.
  - Invoice number scheme `I<YYYY>_<MM>_<NNNN>` (e.g. `I2026_05_0001`); `invoice_number.py` scans the Kunden directory to determine the next sequential number.
  - `google-invoice` skill is unchanged; the new skill explicitly guards against accidental modification.

- **`customer-zugferd-create` command**: Generate a cognovis customer invoice as a ZUGFeRD-compliant PDF/A-3 file embedding EN16931 XML.
  - Seller is always cognovis (VAT ID DE118620281); buyer master data is fetched from Collmex by `--customer-id`.
  - Accepts `--invoice`, `--date`, `--items` (JSON line-item array with `description`, `quantity`, `unit_price`, `vat_rate`), and `--output` (PDF path).
  - Optional: `--delivery-date`, `--due`, `--payment-terms`, `--project-ref`, `--notes`, `--cost-note`, `--vat-note`.
  - Multi-line invoices with hours and travel expenses are supported; totals use `Decimal` arithmetic to avoid floating-point rounding errors.
  - factur-x schematron validation runs automatically — clear error messages for EN16931 violations.
  - Raises a descriptive error listing missing fields when required seller or buyer master data is absent.
  - ZUGFeRD XML is embedded via `facturx.generate_from_binary` with `AFRelationship=Alternative` (ZUGFeRD 2.x Comfort profile).

### Fixed

- *(zugferd)* Enforce real PDF/A-3B conformance on `customer-zugferd-create` output: the generated PDF now embeds `pdfaid:part=3` and `pdfaid:conformance=B` XMP metadata markers and a valid sRGB ICC `/OutputIntent` entry. Previously the file lacked these markers and did not pass PDF/A-3B validation.
- *(zugferd)* Fix PaymentMeans `payee_account` Container API usage — crash when vendor has IBAN (`collmex-cli-983`)

### Changed

- *(timing-helper)* `query_timing_entries()`: `hourly_rate` is now a required argument — the 130.0 code default was removed. Billing rates are policy and must be resolved by the caller (invoice skill) from Angebot -> per-customer config -> interactive prompt. Resolves `collmex-cli-47o`.

### Added

- **`customer-invoice` command**: Book outgoing invoices directly in Collmex accounting without the invoicing module (CMXUMS record type). Accepts `--customer-id`, `--invoice`, `--date`, `--net`, `--tax-rate` (default 19%), `--tax` (explicit override), `--text`, and `--account` (revenue account, default 8400).
- **CMXUMS model**: `CustomerInvoice` Pydantic model that serialises to the CMXUMS CSV format, creating a receivable (debtor) entry and an open item for the customer automatically.
- The new command integrates with the existing `open-items --customer` and `bookings` commands: booked invoices appear as open customer items until payment is received and are visible in booking history with debtor and revenue accounts.

### 🚀 Features

- *(invoice-renderer)* Add ReportLab-based PDF renderer for cognovis customer invoices
  - Single-page A4 layout reproducing the cognovis invoice design (logo, header, address block, line-item table, totals)
  - Footer contains all mandatory disclosures: USt-IdNr, HRB/Amtsgericht, IBAN/BIC
  - Handles multiple line items with quantity, unit price, and amount columns
  - Raises `ValueError` on missing mandatory seller fields rather than producing incomplete output
- *(config)* Extend `CollmexConfig` with seller master-data fields (`seller_name`, `seller_street`, `seller_zip`, `seller_city`, `seller_vat_id`, `seller_hrb`, `seller_iban`, `seller_bic`, and optional phone/fax/web/email/bank fields)
  - `seller_configured` property for quick presence check
  - `validate_seller_fields()` returns a list of missing mandatory fields
- *(customer-invoice)* Add travel cost retrieval from MoneyMoney and manual mileage entry
  - `get_moneymoney_travel_costs(category)` calls `mm transactions --category <name> --format json` and returns a list of `TravelCostPosition` objects; raises `MissingCategoryError` if the category is unavailable or the command fails
  - `get_manual_mileage_costs()` prompts interactively for mileage entries (e.g. `2 * 750 km @ 0.38`) or flat amounts (e.g. `570 EUR`) and returns computed `TravelCostPosition` objects; empty input ends entry
  - `get_travel_cost_positions(category)` combines both sources into a single list
  - All error paths (mm unavailable, category not found, JSON parse error) surface as `MissingCategoryError` — no silent data loss
- *(customer-invoice)* Add `TimingHelper` integration to extract billable hours per customer from the Timing app via AppleScript
  - `query_timing_entries(customer, start_date, end_date, hourly_rate)` returns aggregated invoice positions (description, hours, hourly_rate) and a list of unassignable entries
  - Customer assignment resolved via Timing project hierarchy (`Customer/Description` path)
  - Time entries that cannot be attributed to a customer are reported in `unassigned`, not silently discarded
  - An empty period returns an empty positions list with a descriptive notice instead of raising an error

## [2026.03.8] - 2026-03-06

### 🐛 Bug Fixes

- Skip update check for dev versions to fix CI test failures
- *(zugferd)* Swap TaxRegistration schemeID and text to EN 16931 compliance

### 💼 Other

- Backup 2026-03-05 16:02
- Backup 2026-03-05 16:34
- Backup 2026-03-06 04:07
- Bead/ez1/impl — zugferd-create: fix TaxRegistration schemeID/text swap (EN 16931)
## [2026.03.7] - 2026-03-05

### 🚀 Features

- *(cnx)* Add --country flag to vendor-update with overwrite warning

### 💼 Other

- Backup 2026-03-05 15:30
- Bead/cnx/impl — vendor-update: add --country flag with overwrite warning

### ⚙️ Miscellaneous Tasks

- Bump version to 2026.03.7, update changelog
## [2026.03.6] - 2026-03-05

### 🚀 Features

- Vendor-match missing_fields, vendor-update command, zugferd-create validation

### 💼 Other

- Backup 2026-03-05 14:20
- Backup 2026-03-05 14:41
- Backup 2026-03-05 15:04
- Bead/010/impl — ZUGFeRD vendor validation (vendor-match missing_fields, vendor-update, zugferd-create validation)

### ⚙️ Miscellaneous Tasks

- Bump version to 2026.03.6
## [2026.03.5] - 2026-03-05

### 🚀 Features

- Add INVOICE_PAYMENT_GET support with CLI command and Pydantic model

### 🐛 Bug Fixes

- Correct INVOICE_PAYMENT field mapping based on real API response
- Align INVOICE_PAYMENT fully with official API spec

### 💼 Other

- Backup 2026-03-05 06:31
- Bead/4s2/impl — Invoice Payments (INVOICE_PAYMENT_GET)
## [2026.03.4] - 2026-03-05

### 🚀 Features

- *(customer)* Add customer management (CUSTOMER_GET + CMXKND)

### 💼 Other

- Backup 2026-03-05 06:00

### ⚙️ Miscellaneous Tasks

- Add LICENSE, GitHub Actions release workflow, gitignore .playwright-cli
- Bump version to 2026.03.4
## [2026.03.3] - 2026-03-05

### 🚀 Features

- Add ACCBAL_GET account balances support
- Align ACCBAL_GET with official API spec

### 🐛 Bug Fixes

- Correct ACC_BAL field mapping from live API

### 💼 Other

- Bead/8jt/impl — Account Balances (ACCBAL_GET)

### ⚙️ Miscellaneous Tasks

- Bump version to 2026.03.3
## [2026.03.2] - 2026-03-05

### 🚀 Features

- *(invoices)* Add INVOICE_GET support with InvoiceLine/Invoice models, client method, and CLI command

### 💼 Other

- Backup 2026-03-05 05:16
- Backup 2026-03-05 05:32

### ⚙️ Miscellaneous Tasks

- Bump version to 2026.03.1
- Update changelog for v2026.03.2
- Bump version to 2026.03.2
## [2026.03.1] - 2026-03-05

### 🚀 Features

- *(web)* Add bank statement automation with structured status output

### 💼 Other

- Backup 2026-03-04 09:06
- Backup 2026-03-04 14:11
- Backup 2026-03-05 02:52

### ⚙️ Miscellaneous Tasks

- Bump version to 2026.03.0
## [2026.03.0] - 2026-03-04

### 🚀 Features

- ZUGFeRD invoice processing workflow
- *(bank-status)* Add bank-status command with XDG config

### 💼 Other

- Backup 2026-03-02 16:52
- Backup 2026-03-04 06:57
- Backup 2026-03-04 07:15

### ⚙️ Miscellaneous Tasks

- *(beads)* Migrate to dolt backend and configure dolt remote
