"""The timecard: each person's first and last recognition of each day, at any camera, as a spreadsheet.

Settings downloads it for the days chosen. It is also saved by itself: every day at RUN_AT the recognition service
writes that day's file in the folder set in Settings and sends it to the addresses set there (TimecardAutomation).

The folder may be on the network and the mail server is somewhere else, so either can fail, and neither waits for
the other: the file is saved even when the email can't be sent, and the other way around. What came of each day is
a row of timecard_days, which Settings shows. A day that failed is tried again, less and less often, for
CATCH_UP_DAYS; a day that ended while the computer was off is done once the system starts again.
"""

from __future__ import annotations

import csv
import errno
import io
import json
import logging
import os
import threading
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from live_tracker import mail
from live_tracker.db import (
    TIMECARD_AUTOMATION, Camera, Database, Event, Person, TimecardDay, audit, get_setting, set_setting,
)
from live_tracker.events import in_period
from live_tracker.i18n import Translator
from live_tracker.mail import MailAccount, MailError

log = logging.getLogger(__name__)

RUN_AT = time(23, 30)  # when a day's file is saved and sent: late, so the day is as good as over
CATCH_UP_DAYS = 7  # how far back a day missed or failed is still done
CHECK_EVERY_S = 30.0
RETRY_AFTER = timedelta(minutes=10)  # then twice as long after each try that fails,
RETRY_AT_MOST = timedelta(hours=1)  # up to this: a mail server isn't asked the same wrong password all night
HISTORY_DAYS = 30  # the days Settings lists

WAITING, DONE, FAILED, OFF = "waiting", "done", "failed", "off"  # TimecardDay.file_state and mail_state

# Why a file wasn't saved, as people read it (SaveError.problem).
FILE_PROBLEMS = {
    "folder-missing": "The folder wasn't found. If it is on the network, check that this computer reaches it.",
    "folder-denied": "The system isn't allowed to save in this folder.",
    "file-open": "The file already there couldn't be replaced. It may be open in another program, such as Excel.",
    "disk-full": "There is no room left on the folder's disk.",
    "save-failed": "The file couldn't be saved.",
}


@dataclass(frozen=True)
class Entry:
    """One person's day: when and at which camera they were first and last recognized."""

    day: date
    name: str
    registration: str
    time_in: datetime
    camera_in: str
    time_out: datetime | None  # None: recognized only once that day
    camera_out: str


def entries(session: Session, first: date | None, last: date | None) -> list[Entry]:
    """The timecard from the day `first` to the day `last`, a missing one leaving that side open: in order of
    day, then name.

    Only people who were recognized: unidentified faces, suspected photos and things aren't anyone's time. A
    person deleted since then keeps the name their records have, with no registration number; a camera deleted
    since then has no name.
    """
    seen = session.execute(
        select(Event.person_id, Event.person_name, Event.at, Event.camera_id)
        .where(in_period(first, last), Event.kind == "recognized").order_by(Event.at)
    ).all()
    people = {id_: (name, registration) for id_, name, registration in
              session.execute(select(Person.id, Person.name, Person.registration))}
    cameras = {id_: name for id_, name in session.execute(select(Camera.id, Camera.name))}
    days: dict[tuple, list[tuple[datetime, int | None]]] = {}
    for person_id, person_name, at, camera_id in seen:
        person = person_id if person_id in people else person_name
        if person is not None:
            ends = days.setdefault((at.date(), person), [(at, camera_id)] * 2)
            ends[1] = (at, camera_id)
    found = []
    for (day, person), ((time_in, camera_in), (time_out, camera_out)) in days.items():
        name, registration = people.get(person) or (person, "")
        left = time_out > time_in
        found.append(Entry(day, name, registration, time_in, cameras.get(camera_in, ""),
                           time_out if left else None, cameras.get(camera_out, "") if left else ""))
    return sorted(found, key=lambda entry: (entry.day, entry.name.casefold()))


def spreadsheet(found: list[Entry], t: Translator) -> bytes:
    """The timecard as a spreadsheet. Excel in Portuguese expects semicolons, and the mark at the start for accents.

    Someone recognized only once in a day has no time out, which the row says in words, and no camera for it.
    """
    text = io.StringIO()
    rows = csv.writer(text, delimiter=";" if t.language == "pt" else ",")
    rows.writerow([
        t("Date"), t("Name"), t("Registration number"), t("Time in"), t("Camera in"), t("Time out"), t("Camera out"),
    ])
    for entry in found:
        rows.writerow([
            entry.day.isoformat(), entry.name, entry.registration, f"{entry.time_in:%H:%M:%S}", entry.camera_in,
            f"{entry.time_out:%H:%M:%S}" if entry.time_out else t("No time out"), entry.camera_out,
        ])
    return text.getvalue().encode("utf-8-sig")


def file_name(t: Translator, first: date, last: date | None = None) -> str:
    """The spreadsheet's name: the day it is of, or the first and the last when it is of several."""
    days = f"{first}_{last}" if last else f"{first}"
    return f"{t('Timecard').replace(' ', '_')}_{days}.csv"


# Saving in the folder

class SaveError(Exception):
    """A file that wasn't saved. `problem` is a key of FILE_PROBLEMS; `detail` is what the operating system said."""

    def __init__(self, problem: str, detail: str = "") -> None:
        super().__init__(f"{problem}: {detail}" if detail else problem)
        self.problem, self.detail = problem, detail


def save_file(folder: str, name: str, content: bytes) -> Path:
    """Writes the file whole or not at all: under another name first, then put in place of the one from before.
    A connection to the network that drops half way never leaves half a spreadsheet under the day's name.

    The folder must be there already: one created from a mistyped path would hide the mistake.
    """
    if not folder or not Path(folder).is_absolute():
        raise SaveError("folder-missing")
    target = Path(folder) / name
    partial = target.with_name(f"{name}.part")
    try:
        # Asked first: for a folder that isn't there, Windows then says why in its own words, such as "the
        # network path was not found" (WinError 53), where writing would only say that there is no such file.
        os.stat(folder)
        with open(partial, "wb") as out:
            out.write(content)
    except OSError as e:
        with suppress(OSError):
            partial.unlink()
        raise SaveError(_file_problem(e), _said(e)) from None
    try:
        os.replace(partial, target)
    except OSError as e:
        with suppress(OSError):
            partial.unlink()
        # The folder took the new file, so what is refused is taking the old one's place.
        raise SaveError("file-open" if isinstance(e, PermissionError) else _file_problem(e), _said(e)) from None
    return target


def check_folder(folder: str) -> None:
    """Raises SaveError unless a file can be saved in the folder right now."""
    probe = save_file(folder, f"live-tracker-{os.getpid()}.tmp", b"")
    with suppress(OSError):
        probe.unlink()


def _file_problem(error: OSError) -> str:
    if getattr(error, "winerror", None) in (32, 33):  # Windows: another program has the file open, or locked
        return "file-open"
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return "folder-missing"
    if isinstance(error, PermissionError):
        return "folder-denied"
    if error.errno == errno.ENOSPC:
        return "disk-full"
    return "save-failed"


def _said(error: OSError) -> str:
    """The operating system's own words, with Windows' error number: what to search for, or tell whoever helps."""
    words = str(error.strerror or error)
    code = getattr(error, "winerror", None)
    return f"{words} (WinError {code})" if code else words


# The automation: its settings, and what it does every day

@dataclass(frozen=True)
class Automation:
    enabled: bool = False
    folder: str = ""  # as the computer that runs the system sees it; on the network, \\server\share\folder
    emails: tuple[str, ...] = ()  # who the file is also sent to; nobody: it is only saved
    since: str = ""  # the first day it does, as 2026-12-09: the day it was switched on

    @property
    def first_day(self) -> date | None:
        with suppress(ValueError):
            return date.fromisoformat(self.since)
        return None


def load_automation(session: Session) -> Automation:
    try:
        saved = json.loads(get_setting(session, TIMECARD_AUTOMATION) or "{}")
    except ValueError:
        saved = {}
    known = {f.name for f in fields(Automation)}
    values = {key: value for key, value in saved.items() if key in known}
    return Automation(**{**values, "emails": tuple(values.get("emails", ()))})


def save_automation(session: Session, automation: Automation) -> None:
    """Also has the days still to do tried again right away: what was just changed may be what they waited for."""
    set_setting(session, TIMECARD_AUTOMATION, json.dumps(asdict(automation)))
    session.execute(update(TimecardDay).where(_unfinished()).values(retry_at=None))


@dataclass
class Attempt:
    """What came of saving and sending one day's file. `saved` and `sent` are None when that wasn't tried."""

    people: int = 0
    saved: bool | None = None
    path: str = ""  # the file, or the folder it couldn't go to
    file_problem: str = ""
    file_detail: str = ""
    sent: bool | None = None
    sent_to: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()  # addresses the server refused while it took the others
    mail_problem: str = ""
    mail_detail: str = ""


def deliver(db: Database, day: date, automation: Automation, account: MailAccount, t: Translator, *,
            save: bool = True, send: bool = True, test: bool = False) -> Attempt:
    """Saves the day's timecard in the automation's folder and sends it to its addresses, as asked. Neither waits
    for the other, and nothing is raised: the attempt says what came of each.

    `test`: sent from Settings to try the folder and the addresses, on a day that isn't over; the email says so.
    """
    with db.session() as session:
        found = entries(session, day, day)
        sender_name = get_setting(session, "display_name") or "Live Tracker"
    name, content = file_name(t, day), spreadsheet(found, t)
    attempt = Attempt(people=len(found))
    if save:
        try:
            attempt.path = str(save_file(automation.folder, name, content))
            attempt.saved = True
        except SaveError as e:
            attempt.saved, attempt.path = False, automation.folder
            attempt.file_problem, attempt.file_detail = e.problem, e.detail
    if send and automation.emails:
        when = t.short_date(day)
        subject = t("Timecard of {day} (test)", day=when) if test else t("Timecard of {day}", day=when)
        lines = [
            t("Attached is the timecard of {day}: the first and the last time each person was recognized by the "
              "cameras, and where.", day=when),
            t("People in the file: {count}.", count=len(found)),
        ]
        if test:
            lines.append(t("This is a test sent from Settings. The day isn't over, so the file only has what "
                           "happened until now."))
        try:
            refused = mail.send(account, list(automation.emails), subject, "\n\n".join([*lines, sender_name]),
                                csv=(name, content), sender_name=sender_name)
            attempt.sent, attempt.refused = True, tuple(refused)
            attempt.sent_to = tuple(address for address in automation.emails if address not in refused)
        except MailError as e:
            attempt.sent, attempt.mail_problem, attempt.mail_detail = False, e.problem, e.detail
    return attempt


def last_due(now: datetime) -> date:
    """The latest day whose file is due: today from RUN_AT on, yesterday until then."""
    return now.date() if now.time() >= RUN_AT else now.date() - timedelta(days=1)


def oldest_done(now: datetime) -> date:
    """The oldest day still done or tried again; older ones are left as they are."""
    return last_due(now) - timedelta(days=CATCH_UP_DAYS - 1)


def run_due(db: Database, t: Translator, now: datetime | None = None) -> None:
    """What the automation does each time it looks: a row for each day that came due, then every day still to do,
    saved and sent, unless it failed too recently to try again."""
    now = now or datetime.now()
    with db.session() as session:
        automation = load_automation(session)
        if not automation.enabled:
            return
        account = mail.load_account(session)
        _open_days(session, automation, now)
        rows = session.scalars(
            select(TimecardDay).where(_unfinished(), TimecardDay.day >= oldest_done(now)).order_by(TimecardDay.day)
        ).all()
        todo = [(row.day, row.file_state != DONE, row.mail_state in (WAITING, FAILED))
                for row in rows if row.retry_at is None or now >= row.retry_at]
    for day, save, send in todo:
        try:
            attempt = deliver(db, day, automation, account, t, save=save, send=send)
            with db.session() as session:
                _note(session, session.get(TimecardDay, day), attempt, automation, now, emailing=send)
        except Exception:  # one day going wrong in a way nobody foresaw must not hold the days after it
            log.exception("timecard of %s: saving and sending it failed", day)


def _open_days(session: Session, automation: Automation, now: datetime) -> None:
    """A row for each day that came due since the automation was switched on, as far back as oldest_done. A day
    with no address set when it comes due isn't emailed later, when one is added: nobody asked for it then."""
    first, last = max(oldest_done(now), automation.first_day or last_due(now)), last_due(now)
    have = set(session.scalars(select(TimecardDay.day).where(TimecardDay.day >= first)))
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        if day not in have:
            session.add(TimecardDay(day=day, file_state=WAITING, mail_state=WAITING if automation.emails else OFF))


def _unfinished():
    """The days with a file still to save or an email still to send."""
    return or_(TimecardDay.file_state != DONE, TimecardDay.mail_state.in_((WAITING, FAILED)))


def _wait(tries: int) -> timedelta:
    """How long after a try that failed the next one comes."""
    return min(RETRY_AFTER * 2 ** min(max(tries - 1, 0), 10), RETRY_AT_MOST)


def _note(session: Session, row: TimecardDay, attempt: Attempt, automation: Automation, now: datetime,
          emailing: bool) -> None:
    """Writes what came of an attempt in the day's row, and in the service's messages."""
    row.people, row.tries, row.tried_at = attempt.people, row.tries + 1, now
    row.retry_at = now + _wait(row.tries)
    if attempt.saved:
        row.file_state, row.file_at, row.file_path = DONE, now, attempt.path
        row.file_problem = row.file_detail = ""
        log.info("timecard of %s saved: %s", row.day, attempt.path)
    elif attempt.saved is False:
        row.file_state, row.file_path = FAILED, attempt.path
        row.file_problem, row.file_detail = attempt.file_problem, attempt.file_detail[:300]
        log.warning("timecard of %s not saved in %s: %s (%s)", row.day, attempt.path, attempt.file_problem,
                    attempt.file_detail)
    if attempt.sent:
        row.mail_state, row.mail_at, row.mail_to = DONE, now, ", ".join(attempt.sent_to)[:500]
        row.mail_problem, row.mail_detail = "", ", ".join(attempt.refused)[:300]  # refused: said beside "sent"
        audit(session, "system", "timecard emailed", f"{row.day}: {row.mail_to}")
        log.info("timecard of %s sent to %s", row.day, row.mail_to)
    elif attempt.sent is False:
        row.mail_state, row.mail_to = FAILED, ", ".join(automation.emails)[:500]
        row.mail_problem, row.mail_detail = attempt.mail_problem, attempt.mail_detail[:300]
        log.warning("timecard of %s not sent: %s (%s)", row.day, attempt.mail_problem, attempt.mail_detail)
    elif emailing:  # the addresses were taken away since: there is nobody to send it to any more
        row.mail_state = OFF
        row.mail_problem = row.mail_detail = ""


def history(session: Session) -> list[TimecardDay]:
    """The latest days, newest first."""
    return list(session.scalars(select(TimecardDay).order_by(TimecardDay.day.desc()).limit(HISTORY_DAYS)))


class TimecardAutomation:
    """The automation inside the recognition service, on a thread of its own: a folder on the network or a mail
    server that doesn't answer holds it for a while, and must never hold the cameras."""

    def __init__(self, db: Database, t: Translator) -> None:
        self._db = db
        self._t = t
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="timecard", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                run_due(self._db, self._t)
            except Exception:  # tomorrow's file must not depend on today's going well
                log.exception("timecard: saving and sending the files failed")
            self._stop.wait(CHECK_EVERY_S)
