"""One command that sets a coding agent up against the gateway.

The data plane serves a script for each client and shell:

    curl -fsSL <gateway>/claude-code/install.sh | GATEWAY_API_KEY=sk-... sh
    $env:GATEWAY_API_KEY = 'sk-...'; irm <gateway>/claude-code/install.ps1 | iex

and the same under ``/codex``. A script checks the key against ``/v1/usage``,
then writes the client's own configuration file the way a person following
the setup steps would, keeping a copy of the file as it was: Claude Code's
``settings.json`` gets its ``env`` entries, Codex's ``config.toml`` a provider
table and the provider's name at the top.

The key travels in an environment variable and never in the URL, which ends
up in access logs and shell history of other people's machines. What does
travel in the URL (the model names and the provider's display name) is put
into the script as text, so only values that cannot end a quoted string in
either shell are accepted.

The scripts are files beside this module so they can be read, linted and run
as what they are.
"""

import re
from pathlib import Path

CLIENTS = ("claude-code", "codex")
# The extension a script is asked for by, and the type it is served as.
SHELLS = {"sh": "text/x-shellscript", "ps1": "text/plain"}
DEFAULT_NAME = "Model Gateway"

# A call name, with the brackets of Claude Code's "[1m]" mark.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
# http(s), a host name or address with an optional port, and a path of plain segments.
_ADDRESS = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]{1,255}(/[A-Za-z0-9._~-]+)*")

_TEMPLATES = {(client, shell): (Path(__file__).parent / f"{client}.{shell}").read_text(encoding="utf-8").replace("\r\n", "\n") for client in CLIENTS for shell in SHELLS}


def render(client: str, shell: str, *, gateway_url: str, model: str = "", fast_model: str = "", name: str = "") -> str:
    """The setup script of ``client`` for ``shell``, pointing at ``gateway_url`` (the data plane's address without ``/v1``).

    Raises ``ValueError`` for a value that could not be written into the script as it is.
    """
    if (client, shell) not in _TEMPLATES:
        raise ValueError(f"There is no {shell} setup script for {client}.")
    gateway_url = gateway_url.rstrip("/")
    if not _ADDRESS.fullmatch(gateway_url):
        raise ValueError("The gateway's own address cannot be written into a script; set model_gateway.public_base_url.")
    for label, value, shape in (("model", model, _MODEL), ("fast_model", fast_model, _MODEL), ("name", name, _NAME)):
        if value and not shape.fullmatch(value):
            raise ValueError(f"'{label}' may only hold letters, digits and a few marks, and must start with a letter or digit.")
    text = _TEMPLATES[client, shell]
    for placeholder, value in (("__GATEWAY_URL__", gateway_url), ("__MODEL__", model), ("__FAST_MODEL__", fast_model), ("__NAME__", name or DEFAULT_NAME)):
        text = text.replace(placeholder, value)
    return text
