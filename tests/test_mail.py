"""Email through the account set in Settings: how it connects, and telling apart why a message wasn't sent."""

import smtplib
import ssl

import pytest

from live_tracker import mail
from live_tracker.mail import MailAccount, MailError

ACCOUNT = MailAccount("smtp.example.com", 587, "starttls", "ponto@example.com", "segredo")


@pytest.mark.parametrize(("error", "problem"), [
    (smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), "unreachable"),
    (TimeoutError("timed out"), "unreachable"),
    (ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number"), "security"),
    (smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server."), "security"),
    (smtplib.SMTPSenderRefused(553, b"Sender not allowed", "ponto@example.com"), "sender"),
    (smtplib.SMTPDataError(552, b"Message too large"), "refused"),
])
def test_why_an_email_was_not_sent_is_told_apart(mail_server, error, problem):
    mail_server.connect_error = error
    with pytest.raises(MailError) as refused:
        mail.send(ACCOUNT, ["rh@example.com"], "Assunto", "Texto")
    assert refused.value.problem == problem and refused.value.problem in mail.PROBLEMS


def test_the_account_chooses_how_the_connection_is_protected(mail_server):
    mail.send(MailAccount("smtp.example.com", 465, "ssl", "ponto@example.com", "segredo"), ["a@example.com"], "A", "B")
    mail.send(MailAccount("mail.local", 25, "none", "", "", "ponto@example.com"), ["a@example.com"], "A", "B")
    assert mail_server.connections == [("smtp.example.com", 465, "ssl"), ("mail.local", 25, "none")]
    assert mail_server.logins == [("ponto@example.com", "segredo")]  # no user name: no signing in
    with pytest.raises(MailError) as refused:
        mail.send(MailAccount(), ["a@example.com"], "A", "B")
    assert refused.value.problem == "no-account"


def test_addresses_typed_in_one_field_are_told_apart():
    assert mail.addresses(" rh@example.com; Dono@Example.com,\nrh@example.com  caixa ") == (
        ["rh@example.com", "Dono@Example.com"], ["caixa"],
    )
    assert mail.addresses("") == ([], [])


def test_a_line_end_in_a_name_can_t_add_headings_to_the_message(mail_server):
    mail.send(ACCOUNT, ["rh@example.com"], "Assunto\r\nBcc: x@example.com", "Texto",
              sender_name="Padaria\nBcc: y@example.com")
    [message] = mail_server.messages
    assert message["Subject"] == "Assunto Bcc: x@example.com" and message["Bcc"] is None
    assert message["From"] == '"Padaria Bcc: y@example.com" <ponto@example.com>'
