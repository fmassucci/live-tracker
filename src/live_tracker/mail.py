"""Email the system sends, through the account set in Settings: a mailbox's outgoing server (SMTP).

Only the daily timecard uses it today (timecard.py). The account is a row of the settings table, with its password
as it is: the server needs it to sign in, so it can't be kept as a hash. It is never shown again or logged.
"""

from __future__ import annotations

import json
import re
import smtplib
import ssl
from dataclasses import asdict, dataclass, fields
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from sqlalchemy.orm import Session

from live_tracker.db import MAIL_ACCOUNT, get_setting, set_setting

TIMEOUT_S = 30.0  # for each step of talking to the server: one that doesn't answer mustn't hold whoever sends
ADDRESS = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+")

# How the connection to the server is protected, with the port servers usually use for it.
SECURITIES = {"starttls": "STARTTLS (port 587)", "ssl": "SSL/TLS (port 465)", "none": "None (port 25)"}

# Why a message wasn't sent, as people read it (MailError.problem).
PROBLEMS = {
    "no-account": "The account that sends the emails isn't filled in.",
    "login": "The mail server refused the user name or the password. Gmail and some others ask for an app password "
             "instead of the account's own.",
    "addresses": "The mail server refused the addresses the message goes to.",
    "sender": "The mail server refused the address the message comes from.",
    "security": "The protected connection to the mail server failed. Check the port and the security chosen.",
    "unreachable": "The mail server didn't answer. Check its address, the port and the internet.",
    "refused": "The mail server refused the message.",
}


class MailError(Exception):
    """A message that wasn't sent. `problem` is a key of PROBLEMS; `detail` is what the server or the system said."""

    def __init__(self, problem: str, detail: str = "") -> None:
        super().__init__(f"{problem}: {detail}" if detail else problem)
        self.problem, self.detail = problem, detail


@dataclass(frozen=True)
class MailAccount:
    host: str = ""  # the outgoing server; "": no account set
    port: int = 587
    security: str = "starttls"  # a key of SECURITIES
    username: str = ""
    password: str = ""
    sender: str = ""  # the address messages come from; "": the user name, which is what most servers expect

    @property
    def address(self) -> str:
        return self.sender or self.username

    @property
    def ready(self) -> bool:
        """Whether there is enough to try sending."""
        return bool(self.host and ADDRESS.fullmatch(self.address))


def load_account(session: Session) -> MailAccount:
    try:
        saved = json.loads(get_setting(session, MAIL_ACCOUNT) or "{}")
    except ValueError:
        saved = {}
    known = {f.name for f in fields(MailAccount)}
    return MailAccount(**{key: value for key, value in saved.items() if key in known})


def save_account(session: Session, account: MailAccount) -> None:
    set_setting(session, MAIL_ACCOUNT, json.dumps(asdict(account)))


def addresses(text: str) -> tuple[list[str], list[str]]:
    """The addresses typed in one field, split at commas, semicolons, spaces or line ends, each once: the ones
    that look like an address, and the ones that don't."""
    good, bad, seen = [], [], set()
    for address in re.split(r"[,;\s]+", text.strip()):
        if not address or address.casefold() in seen:
            continue
        seen.add(address.casefold())
        (good if ADDRESS.fullmatch(address) else bad).append(address)
    return good, bad


def send(account: MailAccount, to: list[str], subject: str, text: str, csv: tuple[str, bytes] | None = None,
         sender_name: str = "") -> list[str]:
    """Sends one message to everyone in `to`, with a spreadsheet attached when `csv` gives its name and content.

    Returns the addresses the server refused while accepting others: the message went out, so sending it again
    would only repeat it for those who got it. Raises MailError when nobody got it.
    """
    if not account.ready:
        raise MailError("no-account")
    message = EmailMessage()
    # On one line each: a line end in a heading would be refused, or read as the start of another heading.
    message["From"] = formataddr((" ".join(sender_name.split()), account.address))
    message["To"] = ", ".join(to)
    message["Subject"] = " ".join(subject.split())
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=account.address.rpartition("@")[2])
    message.set_content(text)
    if csv:
        name, content = csv
        message.add_attachment(content, maintype="text", subtype="csv", filename=name)
    try:
        with _connect(account) as server:
            if account.username:
                _sign_in(server, account.username, account.password)
            refused = server.send_message(message)
    except smtplib.SMTPAuthenticationError as e:
        raise MailError("login", _said(e)) from None
    except smtplib.SMTPRecipientsRefused as e:
        raise MailError("addresses", "; ".join(f"{who}: {_reply(*why)}" for who, why in e.recipients.items())) from None
    except smtplib.SMTPSenderRefused as e:
        raise MailError("sender", _said(e)) from None
    except smtplib.SMTPNotSupportedError as e:  # no STARTTLS, or no sign-in before the connection is protected
        raise MailError("security", str(e)) from None
    except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as e:
        raise MailError("unreachable", _said(e)) from None
    except smtplib.SMTPException as e:
        raise MailError("refused", _said(e)) from None
    except ssl.SSLError as e:  # such as SSL/TLS chosen for a port that expects STARTTLS
        raise MailError("security", str(e.strerror or e)) from None
    except OSError as e:  # no such server, no route, no answer in time
        raise MailError("unreachable", str(e.strerror or e)) from None
    return sorted(refused)


def _connect(account: MailAccount) -> smtplib.SMTP:
    if account.security == "ssl":
        return smtplib.SMTP_SSL(account.host, account.port, timeout=TIMEOUT_S, context=ssl.create_default_context())
    server = smtplib.SMTP(account.host, account.port, timeout=TIMEOUT_S)
    if account.security == "starttls":
        try:
            server.starttls(context=ssl.create_default_context())
        except BaseException:
            server.close()
            raise
    return server


def _sign_in(server: smtplib.SMTP, username: str, password: str) -> None:
    """Signs in, and still says what the server refused with when it hangs up after refusing.

    smtplib tries every way of signing in that the server offers and only tells the last answer. Gmail closes the
    connection after refusing the first, so the next try found it closed and all that was told was that the
    server didn't answer, when it had said "534 Application-specific password required".
    """
    refusals: list[smtplib.SMTPAuthenticationError] = []
    auth = server.auth

    def remembering(*args, **options):
        try:
            return auth(*args, **options)
        except smtplib.SMTPAuthenticationError as e:
            refusals.append(e)
            raise

    server.auth = remembering
    try:
        server.login(username, password)
    except smtplib.SMTPServerDisconnected:
        if not refusals:
            raise
        raise refusals[-1] from None


def _said(error: smtplib.SMTPException) -> str:
    """What the server answered, as "535 Authentication failed", or the error's own words."""
    if isinstance(error, smtplib.SMTPResponseException):
        return _reply(error.smtp_code, error.smtp_error)
    return str(error)


def _reply(code: int, words: bytes | str) -> str:
    text = words.decode("utf-8", "replace") if isinstance(words, bytes) else str(words)
    return f"{code} {' '.join(text.split())}"
