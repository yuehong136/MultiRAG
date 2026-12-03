"""The one-command setup scripts: what the data plane serves, and what each script does when it is run.

The scripts are run for real, by the shells this machine has: ``sh`` wherever there is one (every CI runner),
PowerShell where it is installed. A shell that is missing skips its cases; it does not make them pass.
"""

import http.server
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from api.model_gateway import installers
from tests.unit.test_model_gateway_relay import Gateway, _completion

KEY = "sk-mrag-0123456789abcdef0123456789abcdef-Secret_part-1"
_SHELLS = {"sh": shutil.which("sh"), "ps1": shutil.which("pwsh") or shutil.which("powershell")}
SHELLS = [pytest.param(shell, marks=pytest.mark.skipif(path is None, reason=f"no shell on this machine runs .{shell} scripts")) for shell, path in _SHELLS.items()]

EXISTING_SETTINGS = '{"theme": "dark", "permissions": {"allow": ["Bash(ls:*)"]}, "env": {"ANTHROPIC_API_KEY": "sk-ant-old", "HTTP_PROXY": "http://proxy:8080", "ANTHROPIC_MODEL": "old-model"}}'
EXISTING_CONFIG = """# my codex settings
model = "gpt-5-codex"
model_provider = "openai"
profile = "work"
approval_policy = "on-request"

[model_providers.gateway]
name = "old gateway"
base_url = "http://old.example/v1"

[model_providers.gateway.http_headers]
"X-Old" = "1"

[model_providers.other]
name = "Other"
base_url = "https://other.example/v1"
env_key = "OTHER_KEY"

[profiles.work]
model = "gpt-5"
model_provider = "other"

[mcp_servers.docs]
command = "npx"
"""


# --- what is served ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("client", installers.CLIENTS)
@pytest.mark.parametrize("shell", installers.SHELLS)
def test_every_client_has_a_script_for_every_shell_with_its_values_written_in(client: str, shell: str):
    script = installers.render(client, shell, gateway_url="https://gw.example.com/", model="qwen-max[1m]", fast_model="qwen-flash", name="Cairvo")

    assert "https://gw.example.com/" + ("claude-code" if client == "claude-code" else "codex") + f"/install.{shell}" in script
    assert "'qwen-max[1m]'" in script and "__" not in script
    # A script fetched on Windows must still run where it is piped to sh.
    assert "\r" not in script
    assert ("'Cairvo'" in script) == (client == "codex")


@pytest.mark.parametrize(
    "options",
    [
        {"model": "a'b"},
        {"model": "$(id)"},
        {"model": "x`id`"},
        {"model": "a b"},
        {"fast_model": 'x"y'},
        {"model": "m" * 129},
        {"name": "Mine'; rm -rf ~"},
        {"name": '"quoted"'},
        {"gateway_url": "https://gw.example.com/'; id; '"},
        {"gateway_url": "https://gw.example.com/a b"},
        {"gateway_url": "ftp://gw.example.com"},
    ],
)
def test_nothing_that_could_end_a_quoted_string_is_written_into_a_script(options: dict[str, str]):
    with pytest.raises(ValueError):
        installers.render("claude-code", "sh", **{"gateway_url": "https://gw.example.com", **options})


def test_an_unknown_client_or_shell_has_no_script():
    with pytest.raises(ValueError):
        installers.render("claude-code", "bat", gateway_url="https://gw.example.com")
    with pytest.raises(ValueError):
        installers.render("cursor", "sh", gateway_url="https://gw.example.com")


def test_the_data_plane_serves_the_scripts_to_anyone_and_names_itself_in_them():
    gateway = Gateway(_completion)

    script = gateway.call("GET", "/claude-code/install.sh", params={"model": "chat-default"})
    windows = gateway.call("GET", "/codex/install.ps1", params={"model": "chat-default", "name": "Cairvo"})

    assert (script.status_code, script.headers["content-type"], script.headers["cache-control"]) == (200, "text/x-shellscript; charset=utf-8", "no-store")
    # The address the request came in on, when no public one is configured.
    assert "GATEWAY_URL='http://testserver'" in script.text and "MODEL='chat-default'" in script.text
    assert windows.status_code == 200 and "$gateway = 'http://testserver'" in windows.text and "$name = 'Cairvo'" in windows.text
    # No key is in a script, and none was asked for to fetch it.
    assert "caller-key" not in script.text + windows.text


def test_the_configured_public_address_is_the_one_written_in():
    gateway = Gateway(_completion, public_base_url="https://gw.example.com/llm/v1/")

    script = gateway.call("GET", "/codex/install.sh")

    assert "GATEWAY_URL='https://gw.example.com/llm'" in script.text


def test_a_value_that_cannot_be_written_in_is_refused_and_other_paths_do_not_exist():
    gateway = Gateway(_completion)

    refused = gateway.call("GET", "/codex/install.sh", params={"model": "a'; id; '"})

    assert (refused.status_code, refused.json()["error"]["code"], refused.headers["x-should-retry"]) == (400, "invalid_setup_option", "false")
    assert gateway.call("GET", "/claude-code/install.ps1", params={"fast_model": "$(id)"}).status_code == 400
    assert gateway.call("GET", "/claude-code/install.bat").status_code == 404
    assert gateway.call("GET", "/cursor/install.sh").status_code == 404


# --- what a script does --------------------------------------------------------------------------------------------


class _Usage(http.server.BaseHTTPRequestHandler):
    """Stands in for the gateway's ``/v1/usage``: one key is good."""

    def do_GET(self) -> None:
        good = self.path == "/v1/usage" and self.headers.get("authorization") == f"Bearer {KEY}"
        body = b"{}"
        self.send_response(200 if good else 401)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def address() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Usage)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(10)


def _run(client: str, shell: str, home: Path, address: str, *, key: str | None = KEY, model: str = "qwen-plus", fast_model: str = "") -> subprocess.CompletedProcess[str]:
    """Run a setup script as its one-liner would: fetched text, handed to the shell, the key in the environment."""
    script = installers.render(client, shell, gateway_url=address, model=model, fast_model=fast_model, name="Cairvo")
    environment = {name: value for name, value in os.environ.items() if name.upper() not in ("GATEWAY_API_KEY", "CLAUDE_CONFIG_DIR", "CODEX_HOME")}
    environment.update({"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost", "CLAUDE_CONFIG_DIR" if client == "claude-code" else "CODEX_HOME": home.as_posix()})
    if key is not None:
        environment["GATEWAY_API_KEY"] = key
    executable = _SHELLS[shell]
    assert executable is not None
    # On Windows a process that has imported the app cannot open a console for a child any more (exit 0xC0000142);
    # the shells run here need none.
    windowless = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if shell == "sh":
        return subprocess.run([executable], input=script, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False, creationflags=windowless)
    saved = home.parent / f"{home.name}-{client}.ps1"
    saved.write_text(script, encoding="utf-8")
    # ``irm ... | iex``: the script's text evaluated in the caller's own session.
    command = f"Invoke-Expression ([System.IO.File]::ReadAllText('{saved}')); 'session still open'"
    arguments = [executable, "-NoProfile", "-NonInteractive", "-Command", command]
    return subprocess.run(arguments, env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False, creationflags=windowless)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _backups(directory: Path) -> list[Path]:
    return sorted(path for path in directory.iterdir() if ".before-gateway-" in path.name)


@pytest.mark.parametrize("shell", SHELLS)
def test_claude_code_is_set_up_from_nothing(shell: str, tmp_path: Path, address: str):
    home = tmp_path / "claude"

    done = _run("claude-code", shell, home, address, fast_model="qwen-flash")

    assert done.returncode == 0, done.stderr
    assert json.loads(_text(home / "settings.json")) == {
        "env": {
            "ANTHROPIC_BASE_URL": f"{address}/claude-code",
            "ANTHROPIC_AUTH_TOKEN": KEY,
            "ANTHROPIC_MODEL": "qwen-plus",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "qwen-plus",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "qwen-plus",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "qwen-flash",
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        }
    }
    assert "Claude Code now uses the gateway" in done.stdout and _backups(home) == []
    # The key is not echoed back.
    assert KEY not in done.stdout + done.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_claude_codes_own_settings_are_kept_and_what_would_override_the_gateway_is_taken_out(shell: str, tmp_path: Path, address: str):
    home = tmp_path / "claude"
    home.mkdir()
    (home / "settings.json").write_text(EXISTING_SETTINGS, encoding="utf-8")

    done = _run("claude-code", shell, home, address, model="")

    assert done.returncode == 0, done.stderr
    settings = json.loads(_text(home / "settings.json"))
    assert (settings["theme"], settings["permissions"]) == ("dark", {"allow": ["Bash(ls:*)"]})
    # With no model named, the model routes decide; an Anthropic key left beside the token would be sent instead of it.
    assert settings["env"] == {"HTTP_PROXY": "http://proxy:8080", "ANTHROPIC_BASE_URL": f"{address}/claude-code", "ANTHROPIC_AUTH_TOKEN": KEY, "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"}
    (backup,) = _backups(home)
    assert backup.read_text(encoding="utf-8") == EXISTING_SETTINGS and backup.name in done.stdout


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
def test_settings_that_cannot_be_merged_into_are_left_as_they_are(shell: str, content: str, tmp_path: Path, address: str):
    home = tmp_path / "claude"
    home.mkdir()
    (home / "settings.json").write_text(content, encoding="utf-8")

    done = _run("claude-code", shell, home, address)

    assert "Nothing was changed." in done.stdout + done.stderr
    assert (home / "settings.json").read_text(encoding="utf-8") == content


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("client", installers.CLIENTS)
@pytest.mark.parametrize(("key", "says"), [("sk-not-the-key", "does not accept this key"), (None, "Set GATEWAY_API_KEY"), ("sk-with space", "characters a gateway key never has")])
def test_nothing_is_written_without_a_key_the_gateway_accepts(client: str, shell: str, key: str | None, says: str, tmp_path: Path, address: str):
    home = tmp_path / "home"

    done = _run(client, shell, home, address, key=key)

    assert says in done.stdout + done.stderr
    assert not home.exists() or list(home.iterdir()) == []
    if shell == "sh":
        assert done.returncode != 0
    else:
        # Evaluated in the caller's session, the script must stop itself without closing that session.
        assert "session still open" in done.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_codex_is_set_up_from_nothing_with_the_key_where_it_needs_no_export(shell: str, tmp_path: Path, address: str):
    home = tmp_path / "codex"

    done = _run("codex", shell, home, address)

    assert done.returncode == 0, done.stderr
    assert _text(home / "config.toml") == (
        'model_provider = "gateway"\n'
        'model = "qwen-plus"\n'
        "\n"
        "[model_providers.gateway]\n"
        'name = "Cairvo"\n'
        f'base_url = "{address}/codex/v1"\n'
        'wire_api = "responses"\n'
        f'experimental_bearer_token = "{KEY}"\n'
        f'model_catalog_url = "{address}/codex/v1/models"\n'
    )


@pytest.mark.parametrize("shell", SHELLS)
def test_codexs_own_configuration_is_kept_line_for_line_around_what_the_setup_owns(shell: str, tmp_path: Path, address: str):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text(EXISTING_CONFIG, encoding="utf-8")

    done = _run("codex", shell, home, address)

    assert done.returncode == 0, done.stderr
    written = _text(home / "config.toml")
    assert written == (
        # The provider and the model Codex starts with; the profile that named another provider is gone with them.
        'model_provider = "gateway"\n'
        'model = "qwen-plus"\n'
        "# my codex settings\n"
        'approval_policy = "on-request"\n'
        "\n"
        # The table an earlier setup wrote, and its sub-table, were replaced; every other table is as it was.
        "[model_providers.other]\n"
        'name = "Other"\n'
        'base_url = "https://other.example/v1"\n'
        'env_key = "OTHER_KEY"\n'
        "\n"
        "[profiles.work]\n"
        'model = "gpt-5"\n'
        'model_provider = "other"\n'
        "\n"
        "[mcp_servers.docs]\n"
        'command = "npx"\n'
        "\n"
        "[model_providers.gateway]\n"
        'name = "Cairvo"\n'
        f'base_url = "{address}/codex/v1"\n'
        'wire_api = "responses"\n'
        f'experimental_bearer_token = "{KEY}"\n'
        f'model_catalog_url = "{address}/codex/v1/models"\n'
    )
    (backup,) = _backups(home)
    assert _text(backup) == EXISTING_CONFIG

    # Run again, it arrives at the same file.
    assert _run("codex", shell, home, address).returncode == 0
    assert _text(home / "config.toml") == written


@pytest.mark.parametrize("shell", SHELLS)
def test_codex_keeps_its_model_when_the_setup_names_none(shell: str, tmp_path: Path, address: str):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text(EXISTING_CONFIG, encoding="utf-8")

    assert _run("codex", shell, home, address, model="").returncode == 0

    assert _text(home / "config.toml").splitlines()[:3] == ['model_provider = "gateway"', "# my codex settings", 'model = "gpt-5-codex"']
