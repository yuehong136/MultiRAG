# Points Codex at the model gateway at __GATEWAY_URL__.
# It writes a provider table into Codex's config.toml, names that provider (and the model) at the top of the file,
# and keeps a copy of the file as it was.
#
#   $env:GATEWAY_API_KEY = 'sk-...'; irm __GATEWAY_URL__/codex/install.ps1 | iex
& {
    $ErrorActionPreference = 'Stop'
    $gateway = '__GATEWAY_URL__'
    $model = '__MODEL__'
    $name = '__NAME__'
    $key = $env:GATEWAY_API_KEY

    if (-not $key) {
        Write-Host 'Set GATEWAY_API_KEY to your gateway key, for example:' -ForegroundColor Yellow
        Write-Host "  `$env:GATEWAY_API_KEY = 'sk-...'; irm $gateway/codex/install.ps1 | iex"
        return
    }
    if ($key -notmatch '^[A-Za-z0-9._-]+$') {
        Write-Host 'GATEWAY_API_KEY holds characters a gateway key never has.' -ForegroundColor Red
        return
    }

    # The key is checked before anything is written.
    try {
        $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 20 -Uri "$gateway/v1/usage" -Headers @{ Authorization = "Bearer $key" }
    }
    catch {
        $status = 0
        if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
        if ($status -eq 401) {
            Write-Host "The gateway at $gateway does not accept this key." -ForegroundColor Red
            return
        }
        Write-Host "Could not check the key with $gateway (status $status); the configuration is written anyway." -ForegroundColor Yellow
    }

    $dir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
    $file = Join-Path $dir 'config.toml'
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $lines = @()
    $backup = $null
    if (Test-Path -LiteralPath $file) {
        $backup = "$file.before-gateway-$(Get-Date -Format 'yyyyMMddHHmmss')"
        Copy-Item -LiteralPath $file -Destination $backup
        $lines = @([System.IO.File]::ReadAllLines($file))
    }

    # The file is kept line for line except for what this setup owns: the provider's own table from an earlier run, and
    # the keys before the first table that say which provider, profile and (when one is given) model Codex starts with.
    $kept = New-Object System.Collections.Generic.List[string]
    $kept.Add('model_provider = "gateway"')
    if ($model) { $kept.Add("model = `"$model`"") }
    $top = $true
    $skipping = $false
    foreach ($line in $lines) {
        if ($line -match '^\s*\[') {
            $top = $false
            $skipping = $line -match '^\s*\[model_providers\.gateway[\].]'
        }
        if ($skipping) { continue }
        if ($top -and $line -match '^\s*(model_provider|profile)\s*=') { continue }
        if ($top -and $model -and $line -match '^\s*model\s*=') { continue }
        $kept.Add($line)
    }
    # Blank lines at the end would pile up from one run to the next.
    while ($kept.Count -gt 0 -and -not $kept[$kept.Count - 1].Trim()) { $kept.RemoveAt($kept.Count - 1) }
    # The key sits in the file, as Claude Code keeps its own: nothing has to be set in every shell.
    $kept.Add('')
    $kept.Add('[model_providers.gateway]')
    $kept.Add("name = `"$name`"")
    $kept.Add("base_url = `"$gateway/codex/v1`"")
    $kept.Add('wire_api = "responses"')
    $kept.Add("experimental_bearer_token = `"$key`"")
    $kept.Add("model_catalog_url = `"$gateway/codex/v1/models`"")
    [System.IO.File]::WriteAllText($file, ($kept -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))

    Write-Host "Codex now uses the gateway at $gateway." -ForegroundColor Green
    if ($backup) { Write-Host "The configuration as it was: $backup" }
    Write-Host 'Start it with: codex'
}
