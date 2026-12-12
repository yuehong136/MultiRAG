# MultiRAG Go CLI installation

The release workflow prepares CLI binaries for Linux, macOS, and Windows on
`amd64` and `arm64`. It uploads the binaries, `SHA256SUMS`, and both
installers to the selected GitHub Release.

The Python admin client also installs a command named `multirag-cli`. If you use
both, choose a separate install directory below and invoke the Go binary by its
full path. Check the destination before installing, as an existing executable
there will be replaced after verification.

## Linux and macOS

Download `install.sh` from the [MultiRAG Releases page](https://github.com/yuehong136/MultiRAG/releases) and run:

```sh
INSTALL_DIR="$HOME/.local/bin" sh ./install.sh
VERSION=nightly INSTALL_DIR="$HOME/.local/bin" sh ./install.sh
```

The default install directory is `/usr/local/bin`. The installer uses
`sha256sum` or `shasum` and confirms the CLI starts before replacing it.

## Windows

Download `install.ps1` from the same release page and run it in PowerShell:

```powershell
.\install.ps1
.\install.ps1 -Version nightly -InstallDir "$env:USERPROFILE\bin"
```

The default install directory is `%LOCALAPPDATA%\Programs\MultiRAG`. The
installer verifies the checksum and starts the downloaded CLI before copying
it into place. Open a new terminal after it updates the user PATH.

## Release assets

Both installers default to the latest stable GitHub Release. Use `VERSION`
or `-Version` to select a specific tag. A pushed `nightly` tag uses a
prerelease, so it requires an explicit selection.

```text
multirag-cli-<tag>-linux-amd64
multirag-cli-<tag>-linux-arm64
multirag-cli-<tag>-darwin-amd64
multirag-cli-<tag>-darwin-arm64
multirag-cli-<tag>-windows-amd64.exe
multirag-cli-<tag>-windows-arm64.exe
SHA256SUMS
install.sh
install.ps1
```

After installing, `multirag-cli --version` prints the tag and source commit.

## Runtime requirements

Each release build enables CGO and statically links PCRE2 and the pinned
`office_oxide` parser. Local `PARSE FILE` for Office documents uses that
parser. The CLI uses the operating system's runtime libraries. Use Ubuntu 24.04
or a compatible glibc-based runtime for Linux. Installation needs no separate
`office_oxide` library, headers, or compiler.

Ordinary source builds keep the settings in [Development](../../docs/development.md).
