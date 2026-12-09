"""Settings, Timecard: downloading the timecard of the days chosen, and setting up the automation that saves and
sends each day's by itself (live_tracker.timecard), with what came of each day.

Only administrators: it has people's names and when they came and went, and the mail account's password.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from live_tracker import mail
from live_tracker.db import Database, audit
from live_tracker.i18n import Translator
from live_tracker.mail import MailAccount
from live_tracker.timecard import (
    FILE_PROBLEMS, RUN_AT, Automation, SaveError, check_folder, deliver, entries, file_name, history, load_automation,
    oldest_done, save_automation, spreadsheet,
)
from live_tracker.web.common import flash, fragment, require_admin, services, translator

router = APIRouter()

PROBLEMS = {**FILE_PROBLEMS, **mail.PROBLEMS}
DEFAULT_PORTS = {"starttls": 587, "ssl": 465, "none": 25}
FOLDER_EXAMPLES = ("C:\\Ponto", "\\\\servidor\\Ponto")
DRAFT = "timecard_draft"  # in the session: what was typed in a form that was refused, to show it again
DETAIL_SHOWN = 160  # of what the system or the server said, in a message: the session travels in a cookie


def panel(request: Request) -> dict:
    """What Settings shows in its Timecard part."""
    s = services(request)
    draft = request.session.pop(DRAFT, None)
    with s.db.session() as session:
        automation, account = load_automation(session), mail.load_account(session)
    form = draft or {
        "enabled": automation.enabled, "folder": automation.folder, "emails": ", ".join(automation.emails),
        "host": account.host, "port": account.port if account.host else "", "security": account.security,
        "username": account.username, "sender": account.sender,
    }
    return {"form": form, "password_set": bool(account.password), "securities": mail.SECURITIES,
            "run_at": f"{RUN_AT:%H:%M}", "folder_examples": FOLDER_EXAMPLES, **_days(s.db)}


def _days(db: Database) -> dict:
    """The latest days and what came of each, for the list in Settings."""
    with db.session() as session:
        automation, days = load_automation(session), history(session)
    return {"days": days, "problems": PROBLEMS, "on": automation.enabled, "tried_from": oldest_done(datetime.now())}


@router.get("/settings/timecard/history", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def timecard_history(request: Request) -> HTMLResponse:
    """The list alone: Settings asks for it again while the page is open, since the days change by themselves."""
    return fragment(request, "_timecard_history.html", timecard=_days(services(request).db))


@router.post("/settings/timecard/download")
def download_timecard(
    request: Request, start: str = Form(""), end: str = Form(""), user: str = Depends(require_admin)
) -> Response:
    """A spreadsheet with each person's first and last recognition of each day chosen, at any camera."""
    try:
        first, last = (date.fromisoformat(start) if start else None, date.fromisoformat(end) if end else None)
    except ValueError:  # text that isn't a date is refused, never read as "every day"
        raise HTTPException(400) from None
    with services(request).db.session() as session:
        found = entries(session, first, last)
        if found:
            period = f"{first or '...'} to {last or '...'}" if first or last else "all"
            audit(session, user, "timecard downloaded", f"{period}: {len(found)}")
    if not found:
        flash(request, "No one was recognized in this period.", "bad")
        return RedirectResponse("/settings#timecard", status_code=303)
    t = translator(request)
    # Named after the days chosen; a side left open takes the first or the last day someone was recognized.
    name = file_name(t, first or found[0].day, last or found[-1].day)
    return Response(
        spreadsheet(found, t), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


@router.post("/settings/timecard/automation")
def save_timecard_automation(
    request: Request, enabled: bool = Form(False), folder: str = Form(""), emails: str = Form(""),
    host: str = Form(""), port: str = Form(""), security: str = Form("starttls"), username: str = Form(""),
    password: str = Form(""), sender: str = Form(""), test: bool = Form(False), user: str = Depends(require_admin),
) -> RedirectResponse:
    """Saves the automation and the account that sends its emails, which are one form: what is typed in one is
    never lost by saving the other. With `test`, also saves today's file and sends it right away.

    A folder that can't be reached now, or addresses with no account to send from, are saved all the same, with
    a warning: the system keeps trying, and the list below the form says what came of each day.
    """
    if security not in mail.SECURITIES:
        raise HTTPException(400)
    folder = folder.strip().strip('"')  # Windows' "Copy as path" puts quotes around it
    host, port, username, sender = host.strip(), port.strip(), username.strip(), sender.strip()
    to, not_addresses = mail.addresses(emails)
    s, back = services(request), RedirectResponse("/settings#timecard", status_code=303)
    with s.db.session() as session:
        before, account_before = load_automation(session), mail.load_account(session)
    password = password or (account_before.password if host else "")
    error = _form_error(enabled or test, folder, not_addresses, host, port, username, password, sender)
    if error:
        request.session[DRAFT] = {"enabled": enabled, "folder": folder, "emails": emails.strip(), "host": host,
                                  "port": port, "security": security, "username": username, "sender": sender}
        flash(request, error, "bad", address=", ".join(not_addresses))
        return back
    since = before.since if before.enabled and before.since else date.today().isoformat()
    automation = Automation(enabled, folder, tuple(to), since if enabled else "")
    account = MailAccount()
    if host:
        account = MailAccount(host, int(port or DEFAULT_PORTS[security]), security, username, password, sender)
    with s.db.session() as session:
        save_automation(session, automation)
        mail.save_account(session, account)
        if automation != before:
            audit(session, user, "timecard automation changed",
                  f"{'on' if enabled else 'off'}, {folder}, {', '.join(to)}")
        if account != account_before:  # never the password
            audit(session, user, "mail account changed", f"{host}:{account.port}, {username}" if host else "removed")
    flash(request, "Timecard settings saved.")
    t = translator(request)
    if test:
        _try_now(request, s.db, automation, account, t)
        with s.db.session() as session:
            audit(session, user, "timecard tested", f"{folder}, {', '.join(to)}")
        return back
    if folder:
        try:
            check_folder(folder)
        except SaveError as e:
            flash(request, "The folder can't be used right now. {why}", "warn", why=_why(t, e.problem, e.detail))
    if to and not account.ready:
        flash(request, "To send the file by email, fill in the account that sends the emails.", "warn")
    return back


def _form_error(needs_folder: bool, folder: str, not_addresses: list[str], host: str, port: str, username: str,
                password: str, sender: str) -> str:
    if needs_folder and not folder:
        return "Fill in the folder where the file is saved."
    if folder and not Path(folder).is_absolute():
        return "Write the folder's whole path, starting at the drive or at the server's name."
    if not_addresses:
        return "This isn't an email address: {address}"
    if not host:
        return "Fill in the outgoing mail server." if username or sender else ""
    if port and not (port.isdigit() and 1 <= int(port) <= 65535):
        return "The port must be a number from 1 to 65535."
    if not mail.ADDRESS.fullmatch(sender or username):
        return "Fill in the address the emails come from."
    if username and not password:
        return "Fill in the mail account's password."
    return ""


def _try_now(request: Request, db: Database, automation: Automation, account: MailAccount, t: Translator) -> None:
    """Saves today's timecard, as it is so far, in the folder and sends it to the addresses, and says what came
    of each. The day's own file, at RUN_AT, takes this one's place."""
    attempt = deliver(db, date.today(), automation, account, t, test=True)
    if attempt.saved:
        flash(request, "Test: the file was saved as {path}.", path=attempt.path)
    else:
        flash(request, "Test: the file wasn't saved. {why}", "bad",
              why=_why(t, attempt.file_problem, attempt.file_detail))
    if attempt.sent:
        flash(request, "Test: the email was sent to {addresses}.", addresses=", ".join(attempt.sent_to))
        if attempt.refused:
            flash(request, "The mail server refused these addresses: {addresses}", "warn",
                  addresses=", ".join(attempt.refused))
    elif attempt.sent is False:
        flash(request, "Test: the email wasn't sent. {why}", "bad",
              why=_why(t, attempt.mail_problem, attempt.mail_detail))


def _why(t: Translator, problem: str, detail: str) -> str:
    """A problem as people read it, followed by what the system or the server said."""
    return " ".join(part for part in (t(PROBLEMS.get(problem, problem)), detail[:DETAIL_SHOWN]) if part)
