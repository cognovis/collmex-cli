"""Collmex web automation via playwright-cli.

Handles what the CSV API does not offer: the bank statement view, the statement
import and the "Zu buchen" list.

The browser is driven by form field name, never by accessibility-snapshot refs:
each request runs as one ``playwright-cli run-code`` call on a page of its own
and returns the resulting HTML, which is parsed here.

Collmex allows one web session per user, and a login ends every other session
of that user. An open playwright-cli session is therefore reused and left open,
and a login happens only when Collmex shows the login form.

Web credentials come from the ``[credentials]`` section of
``~/.config/collmex-cli/config.toml`` (``web_username`` / ``web_password``,
falling back to ``username`` / ``password``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from lxml import html as lxml_html

from .app_config import AppConfig, load_config
from .config import CollmexConfig, get_config

COLLMEX_BASE = "https://www.collmex.de"
# Tried in this order when no browser is configured.
BROWSER_CANDIDATES = ("chromium", "chrome", "msedge", "firefox", "webkit")
# Lookback steps for finding the last imported statement row.
LAST_DATE_LOOKBACK_DAYS = (92, 800)
EARLIEST_STATEMENT_DATE = date(2000, 1, 1)
COMMAND_TIMEOUT_SECONDS = 120

ACCOUNT_FIELD = "group_bankkontoNr"
STATUS_FIELD = "group_status"
DATE_FROM_FIELD = "group_datumVon"
DATE_TO_FIELD = "group_datumBis"
FILE_FIELD = "group_fileName"
LOGIN_USER_FIELD = "group_benutzerId"
LOGIN_PASSWORD_FIELD = "group_kennwort"
NO_STATEMENTS_TEXT = "Keine Umsätze gefunden"
WARNING_KEY = "warning"
STATUS_ALL = ""

STATUS_BY_BOOKING_TEXT = {
    "Zu buchen": "pending",
    "Später buchen": "deferred",
    "Nicht buchen": "excluded",
}

# One request: a page of its own in the session's browser context, so a tab
# somebody else works in keeps its state. Reports the login form instead of
# acting on it; the caller logs in and repeats the request.
REQUEST_JS = """
  const target = await page.context().newPage();
  try {
    await target.goto(args.url, {waitUntil: 'load'});
    if (await target.locator('input[name=group_kennwort]').count())
      return {login_required: true};
    if (args.submit) {
      for (const [name, value] of Object.entries(args.selects)) {
        const select = `select[name="${name}"]`;
        if (await target.inputValue(select) === value) continue;
        // The account dropdown submits the form on change: the page reloads,
        // and anything filled before the reload would be lost.
        const reloads = /submit\\(/.test(await target.getAttribute(select, 'onchange') || '');
        if (reloads)
          await Promise.all([target.waitForEvent('load'), target.selectOption(select, value)]);
        else
          await target.selectOption(select, value);
      }
      for (const [name, value] of Object.entries(args.selects)) {
        const shown = await target.inputValue(`select[name="${name}"]`);
        if (shown !== value)
          throw new Error(`Collmex shows option ${shown} in ${name} after selecting ${value}`);
      }
      for (const [name, value] of Object.entries(args.fills))
        await target.fill(`input[name="${name}"]`, value);
      for (const [name, path] of Object.entries(args.files))
        await target.setInputFiles(`input[name="${name}"]`, path);
      await Promise.all([target.waitForEvent('load'), target.click(`input[name="${args.submit}"]`)]);
      await target.waitForLoadState('networkidle');
    }
    return {html: await target.content()};
  } finally {
    await target.close();
  }
"""

LOGIN_JS = """
  const target = await page.context().newPage();
  try {
    await target.goto(args.url, {waitUntil: 'load'});
    await target.fill('input[name=group_benutzerId]', args.user);
    await target.fill('input[name=group_kennwort]', args.password);
    await target.click('input[name=logon]');
    await target.waitForLoadState('networkidle');
    return {logged_in: (await target.locator('input[name=group_kennwort]').count()) === 0};
  } finally {
    await target.close();
  }
"""


class PlaywrightCliError(Exception):
    """Error running playwright-cli command."""


class CollmexWebError(Exception):
    """Error during Collmex web automation."""


# =============================================================================
# playwright-cli process layer
# =============================================================================


def _failure_reason(output: str) -> str:
    """Reduce playwright-cli failure output to its message, without the stack."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    lines = [line for line in lines if not line.startswith("at ")]
    for marker in ("PlaywrightError: ", "Error: "):
        for index, line in enumerate(lines):
            if marker in line:
                reason = line.split(marker, 1)[1].lstrip("[").rstrip("]{ ")
                follow = lines[index + 1] if index + 1 < len(lines) else ""
                if marker == "PlaywrightError: " and follow.startswith("Run "):
                    reason = f"{reason} ({follow.rstrip('] {')})"
                if reason:
                    return reason
    return " ".join(lines)[-300:] if lines else "no output"


def _socket_dir() -> Path:
    """Return a short private directory for the playwright-cli daemon sockets.

    The daemon's default lives under ``$TMPDIR``; a per-session temp directory
    makes that path longer than a unix socket path may be.
    """
    root = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    path = root / f"collmex-cli-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid():
        raise PlaywrightCliError(f"Socket directory {path} belongs to another user; set PWTEST_SOCKETS_DIR")
    return path


class PlaywrightSession:
    """One named playwright-cli browser session.

    ``open()`` attaches to the session when it is already open and starts a
    browser otherwise; ``close()`` closes only a browser this object started.
    """

    def __init__(self, name: str, browser: str | None = None, keep_open: bool = False):
        self.name = name
        self.browser = browser
        self.keep_open = keep_open
        self.started_here = False
        self._opened = False
        self._workdir: Path | None = None
        self._secrets: list[str] = []
        self._env = dict(os.environ)
        if not self._env.get("PWTEST_SOCKETS_DIR"):
            self._env["PWTEST_SOCKETS_DIR"] = str(_socket_dir())

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def _cwd(self) -> Path:
        # playwright-cli writes snapshot files into its working directory.
        if self._workdir is None:
            self._workdir = Path(tempfile.mkdtemp(prefix="collmex-cli-"))
        return self._workdir

    def _invoke(self, *args: str, session: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = ["playwright-cli", *([f"-s={self.name}"] if session else []), *args]
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=COMMAND_TIMEOUT_SECONDS,
                check=False,
                env=self._env,
                cwd=self._cwd(),
            )
        except FileNotFoundError as e:
            raise PlaywrightCliError("playwright-cli is not installed (npm install -g @playwright/cli)") from e
        except subprocess.TimeoutExpired as e:
            command = next(a for a in args if not a.startswith("-"))
            raise PlaywrightCliError(
                f"playwright-cli {command} did not finish within {COMMAND_TIMEOUT_SECONDS} s"
            ) from e

    def _checked(self, *args: str, session: bool = True) -> str:
        result = self._invoke(*args, session=session)
        if result.returncode != 0:
            command = next(a for a in args if not a.startswith("-"))
            reason = self._scrub(_failure_reason(result.stderr + "\n" + result.stdout))
            raise PlaywrightCliError(f"playwright-cli {command} failed: {reason}")
        return result.stdout

    def _open_sessions(self, *list_args: str) -> list[str]:
        """Workspace labels under which `playwright-cli list` shows this session open."""
        listing = self._checked("list", *list_args, session=False).split("\n### ")[0]
        found: list[str] = []
        workspace = ""
        lines = listing.splitlines()
        for index, line in enumerate(lines):
            if line.endswith(":") and not line.startswith(("-", " ", "#")):
                workspace = line[:-1]
            elif line == f"- {self.name}:":
                details = "\n".join(lines[index + 1 : index + 6]).split("\n- ")[0]
                if re.search(r"status: open\b", details):
                    found.append(workspace)
        return found

    def is_open(self) -> bool:
        """Whether a session of this name is open already."""
        return bool(self._open_sessions())

    def open(self) -> None:
        """Attach to the open session or start a browser for it."""
        if self._opened:
            return
        if self.is_open():
            # `open` on a live session would replace its browser and its login.
            self._opened = True
            return
        # playwright-cli keeps sessions per workspace (the nearest .playwright directory).
        # A session of this name in another workspace cannot be driven from here, and a
        # second browser would log its Collmex user out.
        elsewhere = self._open_sessions("--all")
        if elsewhere:
            raise PlaywrightCliError(
                f"A playwright-cli session '{self.name}' is open in another workspace ({', '.join(elsewhere)}). "
                "Run the command from that workspace or close the session there; a second browser "
                "would log its Collmex user out."
            )
        self._start_browser()
        self.started_here = True
        self._opened = True

    def _start_browser(self) -> None:
        candidates = (self.browser,) if self.browser else BROWSER_CANDIDATES
        failures: list[str] = []
        for candidate in candidates:
            result = self._invoke("open", f"--browser={candidate}")
            if result.returncode == 0:
                return
            reason = _failure_reason(result.stderr + "\n" + result.stdout)
            failures.append(f"{candidate}: {reason}")
            if not re.search(r"not found|doesn't exist|not installed|install", reason, re.IGNORECASE):
                break  # not a missing browser: another candidate would fail the same way
        tried = "; ".join(failures)
        if self.browser:
            raise PlaywrightCliError(
                f"Could not start the configured browser '{self.browser}' ({tried}). "
                "Set [web] browser in config.toml or COLLMEX_WEB_BROWSER to an installed browser, "
                f"one of: {', '.join(BROWSER_CANDIDATES)}."
            )
        raise PlaywrightCliError(
            f"Could not start a browser for playwright-cli. Tried {tried}. "
            "Install one (npx playwright install chromium) or set [web] browser in config.toml "
            "or COLLMEX_WEB_BROWSER."
        )

    def run(self, code: str, secrets: tuple[str, ...] = (), **args: Any) -> Any:
        """Run a Playwright snippet with ``args`` and return its JSON result.

        The snippet goes through a private file, not the command line, so
        argument values never show up in a process listing. ``secrets`` are
        additionally removed from any error text.
        """
        self.open()
        self._secrets.extend(s for s in secrets if s and s not in self._secrets)
        fd, name = tempfile.mkstemp(prefix="run-", suffix=".js", dir=self._cwd())
        path = Path(name)
        try:
            with os.fdopen(fd, "w") as handle:  # mkstemp creates the file with mode 0600
                handle.write(f"async page => {{ const args = {json.dumps(args)};\n{code}\n}}")
            output = self._checked("--raw", "run-code", f"--filename={path}")
        finally:
            path.unlink(missing_ok=True)
        try:
            return json.loads(output)
        except json.JSONDecodeError as e:
            raise PlaywrightCliError("playwright-cli run-code returned no JSON result") from e

    def close(self) -> None:
        """Close the browser when this object started it; leave a reused session open."""
        try:
            if self._opened and self.started_here and not self.keep_open:
                self._invoke("close")
        finally:
            self._opened = False
            if self._workdir is not None:
                shutil.rmtree(self._workdir, ignore_errors=True)
                self._workdir = None


# =============================================================================
# HTML parsing
# =============================================================================


def _text(element: Any) -> str:
    """Visible text of an element with collapsed whitespace; <br> separates words."""
    parts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node.tag, str):
            if node.tag == "br":
                parts.append(" ")
            parts.append(node.text or "")
            for child in node:
                walk(child)
        parts.append(node.tail or "")

    parts.append(element.text or "")
    for child in element:
        walk(child)
    return " ".join("".join(parts).replace("\xa0", " ").split())


def _document(page_html: str) -> Any:
    return lxml_html.document_fromstring(page_html)


def find_option_value(page_html: str, field: str, label: str) -> str:
    """Return the value of the option of ``select[name=field]`` whose trimmed text is ``label``."""
    selects = _document(page_html).xpath("//select[@name=$name]", name=field)
    if not selects:
        raise CollmexWebError(f"Collmex page has no field '{field}'; the page layout may have changed")
    options = {_text(option): option.get("value", "") for option in selects[0].xpath(".//option")}
    if label not in options:
        available = ", ".join(repr(text) for text in options)
        raise CollmexWebError(f"Option '{label}' not found in '{field}'. Available: {available}")
    return options[label]


def require_fields(page_html: str, names: list[str]) -> None:
    """Fail when the page lacks a form control the request is about to use."""
    doc = _document(page_html)
    missing = [name for name in names if not doc.xpath("//*[@name=$name]", name=name)]
    if missing:
        raise CollmexWebError(
            f"Collmex page has no field {', '.join(repr(m) for m in missing)}; the page layout may have changed"
        )


def parse_statement_rows(page_html: str) -> list[dict[str, str]]:
    """Read the statement result table into one dict per transaction row.

    The table is the innermost one whose header row holds ``Datum`` and
    ``Betrag``. Keys are the header texts; unlabelled columns are dropped.
    A single-cell row is a Collmex notice and comes back as ``{"warning": text}``
    at its position. Other rows without a date in the ``Datum`` column (the
    ``Summe`` row) are dropped. A page without the table must say that nothing
    was found.
    """
    doc = _document(page_html)
    for table in reversed(doc.xpath("//table")):
        rows = table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")
        for index, row in enumerate(rows):
            header = _cells(row)
            if "Datum" in header and "Betrag" in header:
                return _data_rows(header, rows[index + 1 :])
    if NO_STATEMENTS_TEXT in _text(doc):
        return []
    raise CollmexWebError(
        f"Collmex statement view shows neither a result table nor '{NO_STATEMENTS_TEXT}'; "
        "the page layout may have changed"
    )


def _cells(row: Any) -> list[str]:
    """Cell texts of a row, each repeated for its colspan so columns stay aligned."""
    texts: list[str] = []
    for cell in row.xpath("./td | ./th"):
        span = cell.get("colspan", "1")
        texts.extend([_text(cell)] * (int(span) if span.isdigit() else 1))
    return texts


def _data_rows(header: list[str], rows: list[Any]) -> list[dict[str, str]]:
    date_column = header.index("Datum")
    result: list[dict[str, str]] = []
    for row in rows:
        cells = _cells(row)
        if len(cells) > date_column and parse_collmex_date(cells[date_column]) is not None:
            result.append({name: cells[i] if i < len(cells) else "" for i, name in enumerate(header) if name})
        elif len(row.xpath("./td | ./th")) == 1 and cells and cells[0]:
            # A single-cell row between the data rows is a notice from Collmex,
            # e.g. "Achtung: Saldo stimmt nicht!".
            result.append({WARNING_KEY: cells[0]})
    return result


def parse_collmex_date(text: str) -> date | None:
    """Parse ``DD.MM.YYYY``; anything else is no date."""
    try:
        return datetime.strptime(text.strip(), "%d.%m.%Y").date()  # noqa: DTZ007 - calendar date.
    except ValueError:
        return None


def to_collmex_date(value: str | date) -> str:
    """Format a date for a Collmex form field; accepts ``DD.MM.YYYY`` and ``YYYY-MM-DD``."""
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    parsed = parse_collmex_date(value)
    if parsed is None:
        try:
            parsed = date.fromisoformat(value.strip())
        except ValueError as e:
            raise CollmexWebError(f"Invalid date '{value}': use DD.MM.YYYY or YYYY-MM-DD") from e
    return parsed.strftime("%d.%m.%Y")


def parse_import_result(page_html: str) -> dict[str, int]:
    """Read Collmex's answer to a statement import.

    Collmex answers "Import erfolgreich. Es wurden N Bankumsätze importiert."
    and, when it booked rows itself, "Davon wurden M automatisch gebucht."
    A page without the first sentence did not confirm the import.
    """
    doc = _document(page_html)
    for element in doc.xpath("//script | //style"):
        element.drop_tree()
    text = _text(doc)
    imported = re.search(r"Es wurden (\d+) Bankums\S+ importiert", text)
    if not imported:
        raise CollmexWebError(
            "Import submitted but Collmex did not confirm it — "
            "check the statement view before importing again"
        )
    auto_booked = re.search(r"Davon wurden (\d+) automatisch gebucht", text)
    return {
        "imported": int(imported.group(1)),
        "auto_booked": int(auto_booked.group(1)) if auto_booked else 0,
    }


# =============================================================================
# Collmex pages
# =============================================================================


def _web_setting(env_name: str, configured: str | None) -> str | None:
    return os.environ.get(env_name) or configured or None


class CollmexWeb:
    """Collmex web UI operations."""

    def __init__(
        self,
        config: CollmexConfig | None = None,
        app_config: AppConfig | None = None,
        session: PlaywrightSession | None = None,
        on_notice: Callable[[str], None] | None = None,
    ):
        self.config = config or get_config()
        self.app_config = app_config or load_config()
        web = self.app_config.web
        self.session = session or PlaywrightSession(
            name=_web_setting("COLLMEX_WEB_SESSION", web.session) or "collmex",
            browser=_web_setting("COLLMEX_WEB_BROWSER", web.browser)
            or os.environ.get("PLAYWRIGHT_MCP_BROWSER")
            or None,
            keep_open=os.environ.get("COLLMEX_WEB_KEEP_SESSION", "").lower() in ("1", "true", "yes")
            or web.keep_session,
        )
        self._notice = on_notice or (lambda _message: None)
        self._account_options: dict[str, str] = {}

    def _url(self, page: str) -> str:
        return f"{COLLMEX_BASE}/c.cmx?{self.config.customer_id},1,{page}"

    def _login(self) -> None:
        user = self.config.web_username or self.config.username
        password = self.config.web_password or self.config.password
        if not user or not password:
            raise CollmexWebError(
                "No web credentials configured. "
                "Set web_username/web_password in [credentials] section of config.toml"
            )
        result = self.session.run(
            LOGIN_JS,
            secrets=(password,),
            url=f"{COLLMEX_BASE}/cgi-bin/cgi.exe?{self.config.customer_id},0",
            user=user,
            password=password,
        )
        if not result.get("logged_in"):
            raise CollmexWebError("Login failed — check web_username/web_password in config.toml")
        self._notice(
            "Logged into the Collmex web UI. Collmex allows one session per web user: "
            "any other session of this user, including an open browser, is now logged out."
        )

    def _request(
        self,
        page: str,
        submit: str | None = None,
        selects: dict[str, str] | None = None,
        fills: dict[str, str] | None = None,
        files: dict[str, str] | None = None,
    ) -> str:
        """Load a Collmex page, optionally submit its form, and return the HTML."""
        args = {
            "url": self._url(page),
            "submit": submit,
            "selects": selects or {},
            "fills": fills or {},
            "files": files or {},
        }
        result = self.session.run(REQUEST_JS, **args)
        if result.get("login_required"):
            self._login()
            result = self.session.run(REQUEST_JS, **args)
            if result.get("login_required"):
                raise CollmexWebError("Collmex still shows the login form after a successful login")
        return result["html"]

    def _resolve_account_web_name(self, account_name: str) -> str:
        """Resolve a configured account name to its Collmex dropdown text."""
        return self.app_config.bank_accounts_web.get(account_name, account_name)

    def _account_option(self, form_html: str, account_name: str) -> str:
        if account_name not in self._account_options:
            self._account_options[account_name] = find_option_value(
                form_html, ACCOUNT_FIELD, self._resolve_account_web_name(account_name)
            )
        return self._account_options[account_name]

    def view_statements(
        self,
        account_name: str,
        date_from: str | date | None = None,
        status: str | None = None,
        date_to: str | date | None = None,
    ) -> list[dict[str, str]]:
        """Return the rows of the bank statement view for an account.

        Args:
            account_name: Account name from config (e.g., "Fyrst (1200)")
            date_from: Start date, DD.MM.YYYY or YYYY-MM-DD; None keeps the page default.
            status: "Zu buchen", "Später buchen", "Nicht buchen", "Gebucht", or None for all.
            date_to: End date; None means no upper bound.

        Returns:
            One dict per transaction row, keyed by the Collmex column headers.
        """
        form_html = self._request("ums")
        require_fields(form_html, [ACCOUNT_FIELD, STATUS_FIELD, DATE_FROM_FIELD, DATE_TO_FIELD, "anzeigen"])
        selects = {
            ACCOUNT_FIELD: self._account_option(form_html, account_name),
            # The filter is always set: Collmex may remember the last choice.
            STATUS_FIELD: find_option_value(form_html, STATUS_FIELD, status or STATUS_ALL),
        }
        fills = {DATE_TO_FIELD: to_collmex_date(date_to) if date_to else ""}
        if date_from:
            fills[DATE_FROM_FIELD] = to_collmex_date(date_from)
        return parse_statement_rows(self._request("ums", submit="anzeigen", selects=selects, fills=fills))

    def get_pending_bookings(self, account_name: str) -> list[dict[str, str]]:
        """Return every "Zu buchen" row of a bank account, whatever its date."""
        return self.view_statements(account_name, date_from=EARLIEST_STATEMENT_DATE, status="Zu buchen")

    def get_statements(
        self,
        account_name: str,
        date_from: str | date | None = None,
        status: str | None = None,
        date_to: str | date | None = None,
    ) -> list[dict]:
        """Return bank statement rows with normalized fields.

        The "Buchung Nr" column carries the status: "Zu buchen" is pending,
        "Später buchen" deferred, "Nicht buchen" excluded, and a number is the
        booking number of a booked row.

        Returns:
            Dicts with date, name, purpose, amount, balance, status, booking_nr, account.
            A Collmex notice between the rows is ``{"status": "warning", "message", "account"}``.
        """
        results: list[dict] = []
        for row in self.view_statements(account_name, date_from=date_from, status=status, date_to=date_to):
            if WARNING_KEY in row:
                results.append({"status": "warning", "message": row[WARNING_KEY], "account": account_name})
                continue
            booking = row.get("Buchung Nr", "").strip()
            if booking in STATUS_BY_BOOKING_TEXT:
                row_status, booking_nr = STATUS_BY_BOOKING_TEXT[booking], None
            elif booking.isdigit():
                row_status, booking_nr = "booked", int(booking)
            else:
                row_status, booking_nr = booking or "unknown", None
            name = next((value for key, value in row.items() if key.startswith("Name")), "")
            results.append({
                "date": row.get("Datum", ""),
                "name": name,
                "purpose": row.get("Verwendungszweck", ""),
                "amount": row.get("Betrag", ""),
                "balance": row.get("Saldo", ""),
                "status": row_status,
                "booking_nr": booking_nr,
                "account": account_name,
            })
        return results

    def get_last_statement_date(self, account_name: str, today: date | None = None) -> dict:
        """Find the date of the newest imported statement row of an account.

        Looks at the recent past first and widens the range to the whole
        account only when that holds no row.

        Returns:
            ``last_date``, or ``reason`` when the account has no statement row.
        """
        today = today or date.today()  # noqa: DTZ011 - statement dates follow the local calendar.
        starts = [today - timedelta(days=days) for days in LAST_DATE_LOOKBACK_DAYS] + [EARLIEST_STATEMENT_DATE]
        for checked_from in starts:
            dates = [
                parsed
                for row in self.view_statements(account_name, date_from=checked_from)
                if (parsed := parse_collmex_date(row.get("Datum", "")))
            ]
            if dates:
                return {"last_date": max(dates)}
        return {"reason": f"No statement row since {EARLIEST_STATEMENT_DATE}"}

    def upload_statement(self, file: Path, account_name: str) -> dict[str, int]:
        """Upload a bank statement file (MT940/CAMT) as it is.

        Collmex replaces every statement day the file touches, so the file must
        hold complete days; ``bank_import`` plans that for MT940 files.

        Returns:
            ``imported`` and ``auto_booked`` as Collmex reports them.
        """
        if not file.exists():
            raise CollmexWebError(f"File not found: {file}")
        form_html = self._request("umsimp")
        require_fields(form_html, [ACCOUNT_FIELD, FILE_FIELD, "import"])
        return parse_import_result(
            self._request(
                "umsimp",
                submit="import",
                selects={ACCOUNT_FIELD: self._account_option(form_html, account_name)},
                files={FILE_FIELD: str(file.resolve())},
            )
        )

    def close(self) -> None:
        """Close the browser unless the session was open before."""
        self.session.close()
