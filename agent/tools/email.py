#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import logging
import os
import re
import smtplib
import ssl
import time
from abc import ABC
from email.errors import HeaderParseError
from email.header import Header
from email.headerregistry import Address
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase, current_tool_call
from common.connection_utils import timeout


class EmailParam(ToolParamBase):
    """
    Define the Email component parameters.
    """

    def __init__(self):
        self.meta: ToolMeta = {
            "name": "email",
            "description": "The email is a method of electronic communication for sending and receiving information through the Internet. This tool helps users to send emails to one person or to multiple recipients with support for CC, BCC, file attachments, and markdown-to-HTML conversion.",
            "parameters": {
                "to_email": {"type": "string", "description": "The target email address.", "default": "{sys.query}", "required": True},
                "cc_email": {"type": "string", "description": "The other email addresses needs to be send to. Comma splited.", "default": "", "required": False},
                "content": {"type": "string", "description": "The content of the email.", "default": "", "required": False},
                "subject": {"type": "string", "description": "The subject/title of the email.", "default": "", "required": False},
            },
        }
        super().__init__()
        # Fixed configuration parameters
        self.smtp_server = ""  # SMTP server address
        self.smtp_port = 465  # SMTP port
        self.email = ""  # Sender email
        self.smtp_username = ""  # Optional SMTP login username, fallback to sender email
        self.password = ""  # Email authorization code
        self.sender_name = ""  # Sender name

    def check(self):
        # Check required parameters
        self.check_empty(self.smtp_server, "SMTP Server")
        self.check_empty(self.email, "Email")
        self.check_empty(self.password, "Password")
        self.check_empty(self.sender_name, "Sender Name")

    def get_input_form(self) -> dict[str, dict]:
        return {
            "to_email": {"name": "To", "type": "line"},
            "subject": {"name": "Subject", "type": "line", "optional": True},
            "cc_email": {"name": "CC To", "type": "line", "optional": True},
        }


class Email(ToolBase, ABC):
    component_name = "Email"

    def _field(self, key: str, kwargs: dict[str, Any]) -> str:
        # The scheduler already resolved supplied values. Only fill missing
        # debug fields from the saved node, never from model arguments.
        if key in kwargs or current_tool_call() is not None:
            return str(kwargs.get(key) or "")
        template = str(self.get_param(key) or "")
        fields = self.get_input_elements_from_text(template)
        return self.string_format(template, {key: item["value"] for key, item in fields.items()})

    @staticmethod
    def _addresses(text: str) -> list[str]:
        addresses = [address.strip() for address in re.split(r"[,;\r\n]", text) if address.strip()]
        for address in addresses:
            parsed = Address(addr_spec=address)
            if not parsed.username or not parsed.domain:
                raise ValueError("Invalid email address")
        return addresses

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 60)))
    def _invoke(self, **kwargs: Any) -> bool | str | None:
        self.set_output("success", False)
        if self.check_if_canceled("Email processing"):
            return None
        if not kwargs.get("to_email"):
            self.set_output("_ERROR", "Recipient is required")
            return ""

        try:
            raw_port = self._param.smtp_port
            if isinstance(raw_port, bool) or not isinstance(raw_port, (str, int)) or not str(raw_port).strip().isascii() or not str(raw_port).strip().isdigit():
                raise ValueError
            port = int(raw_port)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self.set_output("_ERROR", "Invalid SMTP port")
            return False

        try:
            to = self._addresses(self._field("to_email", kwargs))
            cc = self._addresses(self._field("cc_email", kwargs))
            if not to or self._addresses(self._param.email) != [self._param.email] or any(c in self._param.sender_name for c in "\r\n"):
                raise ValueError
        except (ValueError, IndexError, HeaderParseError):
            self.set_output("_ERROR", "Invalid email address or sender")
            return False
        recipients = to + cc
        msg = MIMEMultipart("alternative")
        msg["From"] = formataddr((str(Header(self._param.sender_name, "utf-8")), self._param.email))
        msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        subject = self._field("subject", kwargs).replace("\r", "").replace("\n", "")
        msg["Subject"] = Header(subject or "No Subject", "utf-8").encode()
        msg.attach(MIMEText(self._field("content", kwargs), "html", "utf-8"))

        context = ssl.create_default_context()
        error_msg = "SMTP connection failed"
        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("Email processing"):
                return None
            sending = accepted = False
            try:
                if port == 465:
                    connection = smtplib.SMTP_SSL(self._param.smtp_server, port, timeout=10, context=context)
                else:
                    connection = smtplib.SMTP(self._param.smtp_server, port, timeout=10)
                with connection as server:
                    server.ehlo()
                    if port != 465:
                        server.starttls(context=context)
                        server.ehlo()
                    if self.check_if_canceled("Email processing"):
                        return None
                    server.login(self._param.smtp_username or self._param.email, self._param.password)
                    if self.check_if_canceled("Email processing"):
                        return None
                    # Once DATA is in flight, repeating the call can deliver twice.
                    sending = True
                    refused = server.send_message(msg, self._param.email, recipients)
                    if refused:
                        self.set_output("_ERROR", "SMTP rejected some recipients")
                        return False
                    accepted = True
            except smtplib.SMTPAuthenticationError:
                error_msg = "SMTP Authentication failed. Please check your email and authorization code."
                break
            except (smtplib.SMTPException, OSError) as error:
                if accepted:
                    logging.warning("SMTP close failed after accepted DATA: %s", type(error).__name__)
                elif sending:
                    error_msg = "SMTP delivery could not be confirmed"
                    break
                elif attempt < self._param.max_retries:
                    time.sleep(self._param.delay_after_error)
                    continue
                else:
                    break
            self.set_output("success", True)
            return True

        self.set_output("_ERROR", error_msg)
        return False

    def thoughts(self) -> str:
        inputs = self.get_input()
        return """
To: {}
Subject: {}
Your email is on its way—sit tight!
""".format(inputs.get("to_email", "-_-!"), inputs.get("subject", "-_-!"))
