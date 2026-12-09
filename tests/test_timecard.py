"""The timecard saved and emailed by itself every night: the folder, the retries, the days missed, the email."""

import smtplib
import socket
import time
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from live_tracker import mail, timecard
from live_tracker.db import AuditEntry, Camera, Event, Person, TimecardDay
from live_tracker.i18n import Translator
from live_tracker.mail import MailAccount
from live_tracker.timecard import Automation, SaveError, TimecardAutomation, run_due, save_automation, save_file

PT = Translator("pt")
DAY = date(2026, 12, 9)
NIGHT = datetime(2026, 12, 9, 23, 30)  # when the day's file is due
ACCOUNT = MailAccount("smtp.example.com", 587, "starttls", "ponto@example.com", "segredo")


def _seen(db, at: datetime, name: str = "Ana", registration: str = "1042", camera: str = "Portaria") -> None:
    """A recognition, as the service records it, of a person and at a camera that are added when they're new."""
    with db.session() as session:
        person = session.scalar(select(Person).where(Person.name == name)) or Person(name=name, registration=registration)
        device = session.scalar(select(Camera).where(Camera.name == camera)) or Camera(name=camera, url=f"rtsp://{camera}")
        session.add_all([person, device])
        session.flush()
        session.add(Event(at=at, kind="recognized", person_id=person.id, person_name=name, camera_id=device.id,
                          score=0.7, action="", model="auraface", liveness="none"))


def _switch_on(db, folder, emails=(), since: date = DAY, account: MailAccount | None = None) -> None:
    with db.session() as session:
        save_automation(session, Automation(True, str(folder), tuple(emails), since.isoformat()))
        if account:
            mail.save_account(session, account)


def _day(db, day: date = DAY) -> TimecardDay | None:
    with db.session() as session:
        return session.get(TimecardDay, day)


def _lines(path) -> list[str]:
    return path.read_bytes().decode("utf-8-sig").splitlines()


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "ponto"
    path.mkdir()
    return path


def test_nothing_is_saved_until_the_automation_is_switched_on(db, folder):
    _seen(db, datetime(2026, 12, 9, 8, 0))
    run_due(db, PT, NIGHT)
    assert list(folder.iterdir()) == [] and _day(db) is None


def test_the_day_s_file_is_saved_at_half_past_eleven(db, folder):
    _seen(db, datetime(2026, 12, 9, 7, 58), camera="Portaria")
    _seen(db, datetime(2026, 12, 9, 17, 2), camera="Pátio")
    _seen(db, datetime(2026, 12, 9, 8, 5), name="Bia", registration="")  # once: no time out
    _seen(db, datetime(2026, 12, 8, 9, 0), name="Caio")  # the day before isn't in today's file
    _switch_on(db, folder)
    run_due(db, PT, datetime(2026, 12, 9, 23, 29))
    assert list(folder.iterdir()) == [] and _day(db) is None  # not yet
    run_due(db, PT, NIGHT)
    assert [path.name for path in folder.iterdir()] == ["Cartão_de_ponto_2026-12-09.csv"]  # nothing left half done
    assert _lines(folder / "Cartão_de_ponto_2026-12-09.csv") == [
        "Data;Nome;Matrícula;Hora de entrada;Câmera de entrada;Hora de saída;Câmera de saída",
        "2026-12-09;Ana;1042;07:58:00;Portaria;17:02:00;Pátio",
        "2026-12-09;Bia;;08:05:00;Portaria;Sem saída;",
    ]
    row = _day(db)
    assert (row.file_state, row.file_at, row.people, row.tries) == ("done", NIGHT, 2, 1)
    assert row.file_path == str(folder / "Cartão_de_ponto_2026-12-09.csv")
    assert row.mail_state == "off"  # no address set: only saved
    run_due(db, PT, NIGHT + timedelta(minutes=5))
    assert _day(db).tries == 1  # done is done


def test_a_day_nobody_was_recognized_still_gets_its_file(db, folder):
    """So a day without a file always means something went wrong."""
    _switch_on(db, folder)
    run_due(db, PT, NIGHT)
    assert _lines(folder / "Cartão_de_ponto_2026-12-09.csv") == [
        "Data;Nome;Matrícula;Hora de entrada;Câmera de entrada;Hora de saída;Câmera de saída",
    ]
    assert _day(db).people == 0


def test_a_folder_that_can_t_be_reached_is_logged_and_tried_again_less_and_less_often(db, tmp_path):
    _seen(db, datetime(2026, 12, 9, 8, 0))
    folder = tmp_path / "rede" / "ponto"  # the network is down: the folder isn't there
    _switch_on(db, folder)
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert (row.file_state, row.file_problem, row.file_path, row.tries) == ("failed", "folder-missing", str(folder), 1)
    assert row.file_detail and row.file_at is None  # what the operating system said
    tries = {}
    for minutes in (9, 10, 25, 30, 60, 70, 129, 130):  # after 10 minutes, then 20, 40, and an hour at most
        run_due(db, PT, NIGHT + timedelta(minutes=minutes))
        tries[minutes] = _day(db).tries
    assert tries == {9: 1, 10: 2, 25: 2, 30: 3, 60: 3, 70: 4, 129: 4, 130: 5}
    folder.mkdir(parents=True)  # the network is back
    back = NIGHT + timedelta(minutes=190)
    run_due(db, PT, back)
    row = _day(db)
    assert (row.file_state, row.file_at, row.file_problem, row.file_detail, row.tries) == ("done", back, "", "", 6)
    assert (folder / "Cartão_de_ponto_2026-12-09.csv").is_file()


def test_saving_the_settings_again_tries_the_failed_days_right_away(db, tmp_path, folder):
    _switch_on(db, tmp_path / "errada")
    run_due(db, PT, NIGHT)
    assert _day(db).file_state == "failed"
    _switch_on(db, folder)  # the folder is corrected a minute later
    run_due(db, PT, NIGHT + timedelta(minutes=1))
    assert _day(db).file_state == "done" and (folder / "Cartão_de_ponto_2026-12-09.csv").is_file()


def test_days_that_ended_while_the_computer_was_off_are_saved_when_it_starts_again(db, folder):
    for day in (1, 4, 6, 8):
        _seen(db, datetime(2026, 12, day, 8, 0))
    _switch_on(db, folder, since=date(2026, 11, 20))
    run_due(db, PT, datetime(2026, 12, 9, 7, 0))  # back on in the morning: yesterday is the latest day due
    saved = sorted(path.name for path in folder.iterdir())
    assert saved == [f"Cartão_de_ponto_2026-12-0{day}.csv" for day in range(2, 9)]  # a week back, no further
    assert _lines(folder / "Cartão_de_ponto_2026-12-08.csv")[1:] == ["2026-12-08;Ana;1042;08:00:00;Portaria;Sem saída;"]
    assert len(_lines(folder / "Cartão_de_ponto_2026-12-07.csv")) == 1


def test_no_day_from_before_the_automation_was_switched_on_is_saved(db, folder):
    _switch_on(db, folder, since=date(2026, 12, 8))
    run_due(db, PT, NIGHT)
    assert sorted(path.name for path in folder.iterdir()) == ["Cartão_de_ponto_2026-12-08.csv",
                                                              "Cartão_de_ponto_2026-12-09.csv"]


def test_a_day_that_keeps_failing_is_left_after_a_week(db, tmp_path, folder):
    _switch_on(db, tmp_path / "errada")
    run_due(db, PT, NIGHT)
    _switch_on(db, folder, since=DAY)  # corrected too late
    run_due(db, PT, datetime(2026, 12, 17, 9, 0))
    assert _day(db).file_state == "failed"
    assert not (folder / "Cartão_de_ponto_2026-12-09.csv").exists()
    assert (folder / "Cartão_de_ponto_2026-12-16.csv").is_file()  # the days since are done


def test_the_file_goes_by_email_too(db, folder, mail_server):
    _seen(db, datetime(2026, 12, 9, 8, 0))
    _switch_on(db, folder, ["rh@example.com", "dono@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT)
    assert mail_server.connections == [("smtp.example.com", 587, "starttls")]
    assert mail_server.logins == [("ponto@example.com", "segredo")]
    [message] = mail_server.messages
    assert message["To"] == "rh@example.com, dono@example.com"
    assert message["From"] == "Live Tracker <ponto@example.com>"
    assert message["Subject"] == "Cartão de ponto de 09/12/2026"
    body = message.get_body(("plain",)).get_content()
    assert "Em anexo, o cartão de ponto de 09/12/2026" in body and "Pessoas no arquivo: 1." in body
    [attachment] = message.iter_attachments()
    assert attachment.get_filename() == "Cartão_de_ponto_2026-12-09.csv"
    assert attachment.get_payload(decode=True) == (folder / "Cartão_de_ponto_2026-12-09.csv").read_bytes()
    row = _day(db)
    assert (row.mail_state, row.mail_at, row.mail_to) == ("done", NIGHT, "rh@example.com, dono@example.com")
    with db.session() as session:  # who it left for is on record
        sent = session.scalar(select(AuditEntry.detail).where(AuditEntry.action == "timecard emailed"))
    assert sent == "2026-12-09: rh@example.com, dono@example.com"


def test_an_email_that_can_t_be_sent_does_not_keep_the_file_from_being_saved(db, folder, mail_server):
    mail_server.login_error = smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")
    _switch_on(db, folder, ["rh@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert row.file_state == "done" and (folder / "Cartão_de_ponto_2026-12-09.csv").is_file()
    assert (row.mail_state, row.mail_problem, row.mail_to) == ("failed", "login", "rh@example.com")
    assert row.mail_detail == "535 5.7.8 Authentication failed"
    mail_server.login_error = None  # the password is corrected
    (folder / "Cartão_de_ponto_2026-12-09.csv").unlink()
    run_due(db, PT, NIGHT + timedelta(minutes=10))
    row = _day(db)
    assert (row.mail_state, row.mail_problem, row.mail_detail) == ("done", "", "") and len(mail_server.messages) == 1
    assert not (folder / "Cartão_de_ponto_2026-12-09.csv").exists()  # the file was done: only the email went again


def test_a_folder_that_can_t_be_reached_does_not_keep_the_email_from_being_sent(db, tmp_path, mail_server):
    _switch_on(db, tmp_path / "rede", ["rh@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert (row.file_state, row.mail_state) == ("failed", "done") and len(mail_server.messages) == 1
    run_due(db, PT, NIGHT + timedelta(minutes=10))
    assert len(mail_server.messages) == 1  # the email isn't sent again while the folder is tried again


def test_addresses_with_no_account_to_send_from_are_logged(db, folder):
    _switch_on(db, folder, ["rh@example.com"])
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert (row.file_state, row.mail_state, row.mail_problem) == ("done", "failed", "no-account")


def test_an_address_added_later_does_not_get_the_days_already_done(db, folder, mail_server):
    _switch_on(db, folder)
    run_due(db, PT, NIGHT)
    _switch_on(db, folder, ["rh@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT + timedelta(hours=1))
    assert _day(db).mail_state == "off" and mail_server.messages == []
    run_due(db, PT, NIGHT + timedelta(days=1))
    assert _day(db, date(2026, 12, 10)).mail_state == "done" and len(mail_server.messages) == 1


def test_addresses_taken_away_leave_nothing_to_send(db, folder, mail_server):
    mail_server.connect_error = socket.gaierror(11001, "getaddrinfo failed")
    _switch_on(db, folder, ["rh@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert (row.mail_state, row.mail_problem, row.mail_detail) == ("failed", "unreachable", "getaddrinfo failed")
    _switch_on(db, folder)
    run_due(db, PT, NIGHT + timedelta(minutes=1))
    row = _day(db)
    assert (row.mail_state, row.mail_problem) == ("off", "")


def test_a_message_some_addresses_refuse_still_counts_as_sent(db, folder, mail_server):
    """Sending it again would repeat it for everyone who got it."""
    mail_server.refused = ["saiu@example.com"]
    _switch_on(db, folder, ["rh@example.com", "saiu@example.com"], account=ACCOUNT)
    run_due(db, PT, NIGHT)
    row = _day(db)
    assert (row.mail_state, row.mail_to, row.mail_detail) == ("done", "rh@example.com", "saiu@example.com")
    mail_server.refused = ["rh@example.com", "saiu@example.com"]  # nobody takes the next day's
    run_due(db, PT, NIGHT + timedelta(days=1))
    row = _day(db, date(2026, 12, 10))
    assert (row.mail_state, row.mail_problem) == ("failed", "addresses") and "saiu@example.com: 550" in row.mail_detail


def test_a_file_is_put_in_place_whole_or_not_at_all(folder, monkeypatch):
    path = save_file(str(folder), "ponto.csv", b"first")
    assert path == folder / "ponto.csv" and path.read_bytes() == b"first"
    save_file(str(folder), "ponto.csv", b"second")  # the next one takes its place
    assert path.read_bytes() == b"second"

    def refused(source, target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(timecard.os, "replace", refused)  # as when Excel has the file open
    with pytest.raises(SaveError) as error:
        save_file(str(folder), "ponto.csv", b"third")
    assert error.value.problem == "file-open" and "Access is denied" in error.value.detail
    assert path.read_bytes() == b"second" and [p.name for p in folder.iterdir()] == ["ponto.csv"]  # nothing left over


def test_why_a_file_was_not_saved_is_told_apart(tmp_path, folder):
    with pytest.raises(SaveError) as missing:
        save_file(str(tmp_path / "nenhuma"), "ponto.csv", b"")
    assert missing.value.problem == "folder-missing" and missing.value.detail
    for not_a_whole_path in ("", "ponto"):  # never a folder under wherever the system happens to run
        with pytest.raises(SaveError) as relative:
            save_file(not_a_whole_path, "ponto.csv", b"")
        assert relative.value.problem == "folder-missing"
    timecard.check_folder(str(folder))
    assert list(folder.iterdir()) == []  # the check leaves nothing behind
    assert all(problem in timecard.FILE_PROBLEMS for problem in ("folder-denied", "disk-full", "save-failed"))


def test_a_day_that_goes_wrong_unforeseen_does_not_hold_the_days_after_it(db, folder, monkeypatch):
    real = timecard.deliver

    def deliver(database, day, *args, **kwargs):
        if day == date(2026, 12, 8):
            raise RuntimeError("nobody foresaw this")
        return real(database, day, *args, **kwargs)

    monkeypatch.setattr(timecard, "deliver", deliver)
    _switch_on(db, folder, since=date(2026, 12, 8))
    run_due(db, PT, NIGHT)
    assert [path.name for path in folder.iterdir()] == ["Cartão_de_ponto_2026-12-09.csv"]
    assert _day(db, date(2026, 12, 8)).file_state == "waiting"  # still to do, the next time


def test_the_automation_runs_inside_the_service_and_survives_a_bad_night(db, folder, monkeypatch):
    calls = []

    def flaky(database, t):
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("the database was busy")

    monkeypatch.setattr(timecard, "run_due", flaky)
    monkeypatch.setattr(timecard, "CHECK_EVERY_S", 0.01)
    automation = TimecardAutomation(db, PT)
    automation.start()
    deadline = time.monotonic() + 5
    while len(calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    automation.stop()
    assert len(calls) >= 3  # it looked again after the one that failed
