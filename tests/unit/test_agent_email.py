"""Both production email entry points use controlled SMTP transports only."""

import smtplib
import ssl
from collections.abc import Iterator
from unittest.mock import ANY, MagicMock, call

import pytest

from agent.canvas import Canvas
from agent.tools.email import Email, EmailParam
from api.utils import web_utils
from common import settings


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    plain, secure = MagicMock(), MagicMock()
    monkeypatch.setattr(smtplib, "SMTP", plain)
    monkeypatch.setattr(smtplib, "SMTP_SSL", secure)
    for transport in plain, secure:
        transport.return_value.__enter__.return_value.send_message.return_value = {}
    return plain, secure


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch) -> Iterator[Email]:
    canvas = Canvas('{"components": {}, "path": [], "retrieval": [], "variables": {}}')
    monkeypatch.setattr(canvas, "is_canceled", lambda: False)
    param = EmailParam()
    param.smtp_server = "smtp.invalid"
    param.email = "sender@example.test"
    param.sender_name = "Example"
    param.password = "unused"
    param.max_retries = 1
    param.delay_after_error = 0
    try:
        yield Email(canvas, "Email:test", param)
    finally:
        canvas._thread_pool.shutdown(wait=True)


@pytest.mark.parametrize(("port", "username"), [(465, ""), ("465", "agent"), (587, "smtp"), ("2525", "")])
def test_email_transport(tool: Email, smtp: tuple[MagicMock, MagicMock], port: int | str, username: str) -> None:
    tool._param.smtp_port = port
    tool._param.smtp_username = username
    assert tool.invoke(to_email="to@example.test", cc_email="cc@example.test, other@example.test", content="hello") is True
    assert tool.output("success") is True
    plain, secure = smtp
    connection = secure if int(port) == 465 else plain
    server = connection.return_value.__enter__.return_value
    if int(port) == 465:
        plain.assert_not_called()
        secure.assert_called_once_with("smtp.invalid", 465, timeout=10, context=ANY)
        context = secure.call_args.kwargs["context"]
        before_login = [call.ehlo()]
    else:
        secure.assert_not_called()
        plain.assert_called_once_with("smtp.invalid", int(port), timeout=10)
        context = server.starttls.call_args.kwargs["context"]
        before_login = [call.ehlo(), call.starttls(context=context), call.ehlo()]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert server.method_calls == [
        *before_login,
        call.login(username or "sender@example.test", "unused"),
        call.send_message(ANY, "sender@example.test", ["to@example.test", "cc@example.test", "other@example.test"]),
    ]
    connection.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("phase", ["starttls", "login", "send_message", "partial", "quit", "cancel"])
def test_email_failure_and_cancellation(tool: Email, smtp: tuple[MagicMock, MagicMock], phase: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    tool._param.smtp_port = 587
    plain, secure = smtp
    server = plain.return_value.__enter__.return_value
    if phase == "cancel":
        server.login.side_effect = lambda *_: monkeypatch.setattr(tool._canvas, "is_canceled", lambda: True)
    elif phase == "quit":
        plain.return_value.__exit__.side_effect = smtplib.SMTPResponseException(500, b"quit failed")
    elif phase == "login":
        server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"diagnostic-only")
    elif phase == "partial":
        server.send_message.return_value = {"failed@example.test": (550, b"diagnostic-only")}
    else:
        getattr(server, phase).side_effect = smtplib.SMTPServerDisconnected("diagnostic-only")

    result = tool.invoke(to_email="to@example.test", cc_email="failed@example.test")
    secure.assert_not_called()
    assert plain.call_count == (2 if phase == "starttls" else 1)
    assert plain.return_value.__exit__.call_count == plain.call_count
    assert server.send_message.call_count == int(phase in {"send_message", "quit", "partial"})
    if phase == "starttls":
        server.login.assert_not_called()
    server.sendmail.assert_not_called()
    if phase == "quit":
        assert result is True and tool.output("success") is True and not tool.error()
    else:
        assert result is (None if phase == "cancel" else False)
        assert tool.output("success") is False and tool.error()
        assert "diagnostic-only" not in tool.error()
    assert "diagnostic-only" not in caplog.text


def test_invalid_or_cancelled_input_never_connects(tool: Email, smtp: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch) -> None:
    assert tool.invoke() == ""
    tool._param.smtp_port = "invalid"
    assert tool.invoke(to_email="to@example.test") is False
    assert tool.error() == "Invalid SMTP port"
    tool._param.smtp_port = 465
    monkeypatch.setattr(tool._canvas, "is_canceled", lambda: True)
    assert tool.invoke(to_email="to@example.test") is None
    assert "canceled" in tool.error()
    for transport in smtp:
        transport.assert_not_called()


@pytest.mark.parametrize(("use_ssl", "use_tls"), [(True, False), (False, True), (False, False)])
async def test_system_email_follows_config(monkeypatch: pytest.MonkeyPatch, smtp: tuple[MagicMock, MagicMock], use_ssl: bool, use_tls: bool) -> None:
    for key, value in {
        "SMTP_CONF": {"enabled": True},
        "MAIL_DEFAULT_SENDER": ("Example", "sender@example.test"),
        "MAIL_SERVER": "smtp.invalid",
        "MAIL_PORT": 2525,
        "MAIL_USE_SSL": use_ssl,
        "MAIL_USE_TLS": use_tls,
        "MAIL_USERNAME": "notify" if use_tls or use_ssl else "",
        "MAIL_PASSWORD": "unused",
    }.items():
        monkeypatch.setitem(vars(settings), key, value)
    await web_utils.send_email_html("Invitation", "to@example.test", "invite")
    plain, secure = smtp
    used, unused = (secure, plain) if use_ssl else (plain, secure)
    unused.assert_not_called()
    used.assert_called_once_with("smtp.invalid", 2525, timeout=10, **({"context": ANY} if use_ssl else {}))
    server = used.return_value.__enter__.return_value
    if use_tls:
        server.starttls.assert_called_once_with(context=ANY)
        assert server.starttls.call_args.kwargs["context"].check_hostname
    else:
        server.starttls.assert_not_called()
    if use_ssl or use_tls:
        server.login.assert_called_once_with("notify", "unused")
    else:
        server.login.assert_not_called()
    server.send_message.assert_called_once()
    assert server.send_message.call_args.args[0]["To"] == "to@example.test"
