"""Tests for Collmex web automation (playwright-cli wrapper).

The HTML fixtures under ``tests/fixtures/web`` follow the markup of the live
Collmex pages; every name, IBAN and amount in them is made up.
"""

import json
import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from collmex_cli import web as web_module
from collmex_cli.app_config import AppConfig
from collmex_cli.main import app
from collmex_cli.web import (
    LOGIN_JS,
    CollmexWeb,
    CollmexWebError,
    PlaywrightCliError,
    PlaywrightSession,
    find_option_value,
    parse_import_result,
    parse_statement_rows,
)

runner = CliRunner()
FIXTURES = Path(__file__).parent / "fixtures" / "web"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


# =============================================================================
# Page parsing
# =============================================================================


class TestStatementTable:
    def test_rows_are_read_by_header_from_the_result_table(self):
        rows = parse_statement_rows(fixture("statement_view_rows.html"))

        data = [row for row in rows if "warning" not in row]
        assert [row["Datum"] for row in data] == ["02.03.2031", "03.03.2031", "03.03.2031", "04.03.2031"]
        assert data[0] == {
            "Datum": "02.03.2031",
            "Name, Konto Nr, Buchungstext": "Beispiel Lieferant AG, DE00111122223333444455, Lastschrift",
            "Verwendungszweck": "Rechnung 1001 vom 27.02.2031, Kategorie: Ausgaben - Software",
            "Betrag": "-119,00",
            "Saldo": "10.381,00",
            "Buchung Nr": "7",
        }
        # an empty cell stays in its column, a <br> separates words
        assert data[2]["Verwendungszweck"] == ""
        assert data[2]["Name, Konto Nr, Buchungstext"].startswith("Beispiel Versicherung DE00")

    def test_notice_row_is_kept_at_its_position_and_sum_row_is_dropped(self):
        rows = parse_statement_rows(fixture("statement_view_rows.html"))

        assert len(rows) == 5
        assert rows[2] == {"warning": "Achtung: Saldo stimmt nicht! Erwartet 11.571,00, im Auszug 11.471,00"}
        assert not any("Summe" in value for row in rows for value in row.values())

    def test_no_statements_is_an_empty_list(self):
        assert parse_statement_rows(fixture("statement_view_empty.html")) == []

    def test_page_without_table_and_without_empty_notice_is_an_error(self):
        # the bare form page is what an unexpected Collmex answer looks like
        with pytest.raises(CollmexWebError, match="layout may have changed"):
            parse_statement_rows(fixture("statement_view_form.html"))


class TestFormOptions:
    def test_option_is_resolved_by_trimmed_text(self):
        html = fixture("statement_view_form.html")

        assert find_option_value(html, "group_bankkontoNr", "Hausbank 11112222") == "4"
        assert find_option_value(html, "group_status", "Später buchen") == "2"
        assert find_option_value(html, "group_status", "") == "-1"

    def test_unknown_option_names_the_available_ones(self):
        with pytest.raises(CollmexWebError, match="Available: .*'Kreditkarte'"):
            find_option_value(fixture("import_form.html"), "group_bankkontoNr", "Sparkasse")


class TestImportResult:
    def test_page_without_confirmation_is_an_error(self):
        with pytest.raises(CollmexWebError, match="did not confirm"):
            parse_import_result(fixture("import_form.html"))


# =============================================================================
# Collmex pages over a fake browser session
# =============================================================================


class FakeSession:
    """Stands in for PlaywrightSession: answers requests with fixture pages."""

    def __init__(self, logged_in: bool = True, login_works: bool = True, results=None):
        self.logged_in = logged_in
        self.login_works = login_works
        self.results = results or (lambda args: fixture("statement_view_rows.html"))
        self.requests: list[dict] = []
        self.logins: list[dict] = []
        self.closed = False

    def run(self, code, secrets=(), **args):
        if code is LOGIN_JS:
            self.logins.append({"secrets": secrets, **args})
            self.logged_in = self.login_works
            return {"logged_in": self.login_works}
        if not self.logged_in:
            return {"login_required": True}
        self.requests.append(args)
        page = args["url"].rsplit(",", 1)[1]
        if args["submit"] == "anzeigen":
            return {"html": self.results(args)}
        if args["submit"] == "import":
            return {"html": fixture("import_result.html")}
        return {"html": fixture({"ums": "statement_view_form.html", "umsimp": "import_form.html"}[page])}

    def close(self):
        self.closed = True


class FakeCredentials:
    customer_id = "12345"
    username = "api-user"
    password = "api-secret"
    web_username = "web-user"
    web_password = "web-secret"


APP_CONFIG = AppConfig(
    bank_accounts={"Hausbank (1200)": 1200, "Festgeld (1230)": 1230},
    bank_accounts_web={"Hausbank (1200)": "Hausbank 11112222", "Festgeld (1230)": "Festgeld 11112233"},
)


def make_web(session: FakeSession, notices: list[str] | None = None) -> CollmexWeb:
    return CollmexWeb(
        config=FakeCredentials(),
        app_config=APP_CONFIG,
        session=session,
        on_notice=(notices if notices is not None else []).append,
    )


class TestStatementView:
    def test_form_is_submitted_by_field_name_with_the_resolved_account_option(self):
        session = FakeSession()

        make_web(session).view_statements("Hausbank (1200)", date_from="2031-03-01", status="Zu buchen")

        submitted = session.requests[-1]
        assert submitted["url"] == "https://www.collmex.de/c.cmx?12345,1,ums"
        assert submitted["submit"] == "anzeigen"
        assert submitted["selects"] == {"group_bankkontoNr": "4", "group_status": "0"}
        assert submitted["fills"] == {"group_datumVon": "01.03.2031", "group_datumBis": ""}

    def test_without_status_the_filter_is_reset_to_all(self):
        session = FakeSession()

        make_web(session).view_statements("Hausbank (1200)")

        assert session.requests[-1]["selects"]["group_status"] == "-1"
        assert "group_datumVon" not in session.requests[-1]["fills"]  # Collmex's default stays

    def test_statements_are_normalized_with_warning_entries(self):
        statements = make_web(FakeSession()).get_statements("Hausbank (1200)")

        assert [s["status"] for s in statements] == ["booked", "pending", "warning", "deferred", "excluded"]
        assert statements[0]["booking_nr"] == 7
        assert statements[1] == {
            "date": "03.03.2031",
            "name": "Muster Kunde GmbH, DE00111122223333444466, Gutschrift",
            "purpose": "RE 2031-0042",
            "amount": "1.190,00",
            "balance": "11.571,00",
            "status": "pending",
            "booking_nr": None,
            "account": "Hausbank (1200)",
        }
        assert statements[2]["message"].startswith("Achtung: Saldo stimmt nicht!")

    def test_pending_bookings_ask_for_zu_buchen_without_date_limit(self):
        session = FakeSession()

        make_web(session).get_pending_bookings("Hausbank (1200)")

        assert session.requests[-1]["selects"]["group_status"] == "0"
        assert session.requests[-1]["fills"] == {"group_datumVon": "01.01.2000", "group_datumBis": ""}

    def test_last_statement_date_is_the_newest_row_date(self):
        found = make_web(FakeSession()).get_last_statement_date("Hausbank (1200)", today=date(2031, 3, 10))

        assert found == {"last_date": date(2031, 3, 4)}

    def test_last_statement_date_widens_the_range_to_the_whole_account(self):
        recent = "08.12.2030"

        def results(args):
            empty = args["fills"]["group_datumVon"] == recent
            return fixture("statement_view_empty.html" if empty else "statement_view_rows.html")

        found = make_web(FakeSession(results=results)).get_last_statement_date(
            "Hausbank (1200)", today=date(2031, 3, 10)
        )
        assert found["last_date"] == date(2031, 3, 4)

        session = FakeSession(results=lambda args: fixture("statement_view_empty.html"))
        nothing = make_web(session).get_last_statement_date("Festgeld (1230)", today=date(2031, 3, 10))
        assert nothing == {"reason": "No statement row since 2000-01-01"}
        assert session.requests[-1]["fills"]["group_datumVon"] == "01.01.2000"


class TestLogin:
    def test_open_logged_in_session_is_used_without_login(self):
        session = FakeSession(logged_in=True)
        notices: list[str] = []

        make_web(session, notices).view_statements("Hausbank (1200)")

        assert session.logins == []
        assert notices == []

    def test_login_happens_when_collmex_shows_the_login_form(self):
        session = FakeSession(logged_in=False)
        notices: list[str] = []

        rows = make_web(session, notices).view_statements("Hausbank (1200)")

        assert len(rows) == 5
        assert len(session.logins) == 1
        login = session.logins[0]
        assert (login["user"], login["password"]) == ("web-user", "web-secret")
        assert login["secrets"] == ("web-secret",)
        assert login["url"] == "https://www.collmex.de/cgi-bin/cgi.exe?12345,0"
        assert "any other session of this user" in notices[0]

    def test_rejected_login_is_an_error(self):
        with pytest.raises(CollmexWebError, match="Login failed"):
            make_web(FakeSession(logged_in=False, login_works=False)).view_statements("Hausbank (1200)")


class TestUpload:
    def test_upload_sends_the_file_to_the_resolved_account(self, tmp_path):
        statement = tmp_path / "statement.sta"
        statement.write_text(":20:TEST")
        session = FakeSession()

        result = make_web(session).upload_statement(statement, "Festgeld (1230)")

        assert result == {"imported": 57, "auto_booked": 2}
        submitted = session.requests[-1]
        assert submitted["url"].endswith(",1,umsimp")
        assert submitted["submit"] == "import"
        assert submitted["selects"] == {"group_bankkontoNr": "5"}
        assert submitted["files"] == {"group_fileName": str(statement.resolve())}

    def test_missing_file_is_refused_before_any_request(self, tmp_path):
        session = FakeSession()

        with pytest.raises(CollmexWebError, match="File not found"):
            make_web(session).upload_statement(tmp_path / "nope.sta", "Festgeld (1230)")
        assert session.requests == []


# =============================================================================
# playwright-cli process layer
# =============================================================================


LIST_OPEN = "### Browsers\n- collmex:\n  - status: open\n  - browser-type: chrome-for-testing\n"
LIST_OTHER = "### Browsers\n- other:\n  - status: open\n"
# `list --all` groups the sessions by workspace and appends further sections
LIST_ALL_ELSEWHERE = (
    "### Browsers\n0123abcd:\n- other:\n  - status: open\n../books:\n- collmex:\n  - status: open\n"
    '\n### Browser servers available for attach\n- browser "collmex":\n  - browser: chromium\n'
)
CHROME_MISSING = (
    "Error: Daemon pid=1: Daemon process exited with code 1\n"
    "[PlaywrightError: Chromium distribution 'chrome' is not found at /Applications/Google Chrome.app\n"
    'Run "npx playwright install chrome"] {\n  log: []\n}\n    at ChildProcess.onexit (node:internal)\n'
)


class FakeCli:
    """Records playwright-cli invocations and answers them from a script."""

    def __init__(self, listing: str = LIST_OTHER, open_results: dict | None = None, run_code=(0, '{"ok": true}', "")):
        self.listing = listing
        self.listing_all = LIST_OTHER
        self.open_results = open_results or {}
        self.run_code = run_code
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append({"cmd": cmd, **kwargs})
        code, out, err = 0, "", ""
        if "list" in cmd:
            out = self.listing_all if "--all" in cmd else self.listing
        elif "open" in cmd:
            browser = next(a for a in cmd if a.startswith("--browser=")).split("=", 1)[1]
            code, err = self.open_results.get(browser, (0, ""))
        elif "run-code" in cmd:
            code, out, err = self.run_code
        return subprocess.CompletedProcess(cmd, code, out, err)

    def commands(self) -> list[str]:
        return [next(a for a in call["cmd"][1:] if not a.startswith("-")) for call in self.calls]


@pytest.fixture
def cli(monkeypatch):
    fake = FakeCli()
    monkeypatch.setattr(web_module.subprocess, "run", fake)
    monkeypatch.delenv("PWTEST_SOCKETS_DIR", raising=False)
    return fake


class TestPlaywrightSession:
    def test_short_socket_directory_is_set_unless_the_caller_set_one(self, cli, monkeypatch):
        monkeypatch.setenv("TMPDIR", "/var/folders/zz/" + "x" * 90)
        session = PlaywrightSession("collmex")
        session.open()
        session.close()

        socket_dir = cli.calls[0]["env"]["PWTEST_SOCKETS_DIR"]
        assert len(socket_dir) < 40
        assert all(call["env"]["PWTEST_SOCKETS_DIR"] == socket_dir for call in cli.calls)

        monkeypatch.setenv("PWTEST_SOCKETS_DIR", "/custom/sockets")
        own = PlaywrightSession("collmex")
        assert own._env["PWTEST_SOCKETS_DIR"] == "/custom/sockets"

    def test_falls_back_to_the_next_installed_browser(self, cli):
        cli.open_results = {"chromium": (1, CHROME_MISSING), "chrome": (1, CHROME_MISSING)}
        session = PlaywrightSession("collmex")

        session.open()

        opened = [a for call in cli.calls for a in call["cmd"] if a.startswith("--browser=")]
        assert opened == ["--browser=chromium", "--browser=chrome", "--browser=msedge"]
        session.close()

    def test_no_browser_installed_names_what_was_tried_and_how_to_configure(self, cli):
        cli.open_results = dict.fromkeys(web_module.BROWSER_CANDIDATES, (1, CHROME_MISSING))

        with pytest.raises(PlaywrightCliError) as error:
            PlaywrightSession("collmex").open()

        message = str(error.value)
        assert "chromium: Chromium distribution 'chrome' is not found" in message
        assert "webkit:" in message
        assert "COLLMEX_WEB_BROWSER" in message and "[web] browser" in message
        assert "ChildProcess" not in message  # no stack trace

    def test_configured_browser_is_used_alone(self, cli):
        cli.open_results = {"firefox": (1, CHROME_MISSING)}

        with pytest.raises(PlaywrightCliError, match="configured browser 'firefox'"):
            PlaywrightSession("collmex", browser="firefox").open()

        assert [a for call in cli.calls for a in call["cmd"] if a.startswith("--browser=")] == ["--browser=firefox"]

    def test_startup_failure_that_is_no_missing_browser_stops_the_fallback(self, cli):
        cli.open_results = {"chromium": (1, "[PlaywrightError: Socket directory path is too long (113 bytes)]")}

        with pytest.raises(PlaywrightCliError, match="Socket directory path is too long"):
            PlaywrightSession("collmex").open()

        assert cli.commands().count("open") == 1

    def test_open_session_is_reused_and_left_open(self, cli):
        cli.listing = LIST_OPEN
        session = PlaywrightSession("collmex")

        session.open()
        session.run("return 1;")
        session.close()

        # `open` would replace the running browser, `close` would end somebody's login
        assert cli.commands() == ["list", "run-code"]

    def test_own_session_is_closed_unless_it_is_to_be_kept(self, cli):
        session = PlaywrightSession("collmex")
        session.open()
        session.close()
        assert cli.commands() == ["list", "list", "open", "close"]

        cli.calls.clear()
        kept = PlaywrightSession("collmex", keep_open=True)
        kept.open()
        kept.close()
        assert cli.commands() == ["list", "list", "open"]

    def test_session_open_in_another_workspace_stops_before_a_second_browser(self, cli):
        cli.listing_all = LIST_ALL_ELSEWHERE

        with pytest.raises(PlaywrightCliError, match=r"open in another workspace \(\.\./books\)"):
            PlaywrightSession("collmex").open()

        assert "open" not in cli.commands()

    def test_arguments_travel_in_a_private_file_not_on_the_command_line(self, cli):
        seen: dict = {}
        original = cli.__call__

        def capture(cmd, **kwargs):
            for arg in cmd:
                if arg.startswith("--filename="):
                    path = Path(arg.split("=", 1)[1])
                    seen["content"] = path.read_text()
                    seen["mode"] = path.stat().st_mode & 0o777
            return original(cmd, **kwargs)

        with patch.object(web_module.subprocess, "run", capture):
            session = PlaywrightSession("collmex")
            result = session.run("return args.password.length;", secrets=("hunter2-secret",), password="hunter2-secret")
            session.close()

        assert result == {"ok": True}
        assert "hunter2-secret" in seen["content"]
        assert seen["mode"] == 0o600
        assert not any("hunter2-secret" in arg for call in cli.calls for arg in call["cmd"])

    def test_secret_is_removed_from_error_text(self, cli):
        cli.run_code = (1, "", "### Error\nError: page.fill: Timeout filling 'hunter2-secret' into input")
        session = PlaywrightSession("collmex")

        with pytest.raises(PlaywrightCliError) as error:
            session.run("x", secrets=("hunter2-secret",), password="hunter2-secret")
        session.close()

        assert "hunter2-secret" not in str(error.value)
        assert "page.fill: Timeout filling '***'" in str(error.value)


# =============================================================================
# CLI commands
# =============================================================================


@pytest.fixture
def cli_web(monkeypatch):
    """Run CLI commands against the fake browser session."""
    session = FakeSession()
    monkeypatch.setattr("collmex_cli.main.load_config", lambda: APP_CONFIG)
    monkeypatch.setattr("collmex_cli.web.get_config", FakeCredentials)
    monkeypatch.setattr("collmex_cli.web.PlaywrightSession", lambda **_settings: session)
    return session


class TestCommands:
    def test_bank_statements_json_lists_rows_and_warnings(self, cli_web):
        result = runner.invoke(app, ["bank-statements", "--all", "--from", "01.03.2031", "--status", "all", "--json"])

        assert result.exit_code == 0, result.output
        statements = json.loads(result.stdout)
        assert len(statements) == 10  # two accounts, the fixture page each
        assert {s["account"] for s in statements} == {"Hausbank (1200)", "Festgeld (1230)"}
        assert sum(1 for s in statements if s["status"] == "warning") == 2
        assert cli_web.closed

    def test_bank_status_reports_the_last_statement_date_per_account(self, cli_web):
        result = runner.invoke(app, ["bank-status", "--account", "1200", "--json"])

        assert result.exit_code == 0, result.output
        status = json.loads(result.stdout)
        assert status["name"] == "Hausbank (1200)"
        assert status["account"] == 1200
        assert status["last_date"] == "2031-03-04"

    def test_pending_bookings_json_keeps_the_collmex_columns(self, cli_web):
        result = runner.invoke(app, ["pending-bookings", "--account", "Hausbank (1200)", "--json"])

        assert result.exit_code == 0, result.output
        bookings = json.loads(result.stdout)
        assert bookings[1]["Buchung Nr"] == "Zu buchen"
        assert bookings[2] == {"warning": "Achtung: Saldo stimmt nicht! Erwartet 11.571,00, im Auszug 11.471,00"}

    def test_web_failure_exits_with_the_error_message(self, cli_web):
        cli_web.results = lambda args: fixture("statement_view_form.html")

        result = runner.invoke(app, ["bank-statements", "--json"])

        assert result.exit_code == 1
        assert "layout may have changed" in result.output.replace("\n", " ")
        assert cli_web.closed

    def test_import_statements_starts_at_the_last_statement_row_and_compares_days(self, cli_web, monkeypatch):
        monkeypatch.setattr(
            "collmex_cli.main.load_config",
            lambda: APP_CONFIG.model_copy(update={"mm_accounts": {"MM Hausbank": "Hausbank (1200)"}}),
        )
        exports: list[list[str]] = []

        def fake_mm(cmd, **_kwargs):
            exports.append(cmd)
            # 04.03.2031 is in the statement view already, 05.03.2031 is new
            Path(cmd[cmd.index("-o") + 1]).write_text(
                ":20:X\n:25:1/2\n:28C:1/1\n:60F:C310303EUR100,00\n"
                ":61:3103040304D9,90NMSCNONREF\n:86:805?00Entgelt?20Kontofuehrung 02/2031?32Musterbank\n"
                ":61:3103050305C20,00NMSCNONREF\n:86:166?00Gutschrift?20Erstattung\n:62F:C310305EUR110,10\n-\n"
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_mm)

        result = runner.invoke(app, ["import-statements", "--dry-run", "--json"])

        assert result.exit_code == 0, result.output
        assert exports[0][:6] == ["mm", "export", "-a", "MM Hausbank", "--from", "2031-03-04"]
        plan = json.loads(result.stdout)[0]
        assert [(d["day"], d["action"]) for d in plan["days"]] == [("2031-03-04", "skip"), ("2031-03-05", "import")]
        assert not any(request["submit"] == "import" for request in cli_web.requests)

    def test_unchecked_upload_refuses_dry_run_before_any_request(self, cli_web, tmp_path):
        file = tmp_path / "export.sta"
        file.write_text("x")

        result = runner.invoke(app, ["upload-statement", str(file), "--unchecked", "--dry-run"])

        assert result.exit_code == 1
        assert cli_web.requests == []

    def test_import_statements_reports_a_failed_export(self, cli_web, monkeypatch):
        monkeypatch.setattr(
            "collmex_cli.main.load_config",
            lambda: APP_CONFIG.model_copy(update={"mm_accounts": {"MM Hausbank": "Hausbank (1200)"}}),
        )
        monkeypatch.setattr(
            subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, "", "Operation not permitted")
        )

        result = runner.invoke(app, ["import-statements"])

        assert result.exit_code == 1
        assert "mm export failed" in result.output and "Operation not permitted" in result.output
        assert not any(request["submit"] == "import" for request in cli_web.requests)
