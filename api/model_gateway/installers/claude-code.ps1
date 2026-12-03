# Points Claude Code at the model gateway at __GATEWAY_URL__.
# It puts a few entries into the "env" of Claude Code's settings.json and keeps a copy of the file as it was.
#
#   $env:GATEWAY_API_KEY = 'sk-...'; irm __GATEWAY_URL__/claude-code/install.ps1 | iex
& {
    $ErrorActionPreference = 'Stop'
    $gateway = '__GATEWAY_URL__'
    $model = '__MODEL__'
    $fastModel = '__FAST_MODEL__'
    $key = $env:GATEWAY_API_KEY

    if (-not $key) {
        Write-Host 'Set GATEWAY_API_KEY to your gateway key, for example:' -ForegroundColor Yellow
        Write-Host "  `$env:GATEWAY_API_KEY = 'sk-...'; irm $gateway/claude-code/install.ps1 | iex"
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
        Write-Host "Could not check the key with $gateway (status $status); the settings are written anyway." -ForegroundColor Yellow
    }

    $dir = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $HOME '.claude' }
    $file = Join-Path $dir 'settings.json'
    New-Item -ItemType Directory -Force -Path $dir | Out-Null

    $settings = New-Object PSObject
    $backup = $null
    if (Test-Path -LiteralPath $file) {
        $text = [System.IO.File]::ReadAllText($file)
        if ($text.Trim()) {
            try { $settings = $text | ConvertFrom-Json }
            catch {
                Write-Host 'settings.json is not valid JSON. Nothing was changed.' -ForegroundColor Red
                return
            }
        }
        if ($settings -isnot [System.Management.Automation.PSCustomObject]) {
            Write-Host 'settings.json does not hold a JSON object. Nothing was changed.' -ForegroundColor Red
            return
        }
        $backup = "$file.before-gateway-$(Get-Date -Format 'yyyyMMddHHmmss')"
        Copy-Item -LiteralPath $file -Destination $backup
    }

    $current = $settings.PSObject.Properties['env']
    if (-not $current -or $current.Value -isnot [System.Management.Automation.PSCustomObject]) {
        $settings | Add-Member -NotePropertyName 'env' -NotePropertyValue (New-Object PSObject) -Force
    }
    $target = $settings.env
    # What an earlier setup may have left there: replaced by the entries below, or taken out so it does not override them.
    $owned = 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_OPUS_MODEL',
        'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'ANTHROPIC_SMALL_FAST_MODEL', 'CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY'
    foreach ($name in $owned) { $target.PSObject.Properties.Remove($name) }

    $entries = [ordered]@{ ANTHROPIC_BASE_URL = "$gateway/claude-code"; ANTHROPIC_AUTH_TOKEN = $key }
    if ($model) {
        # Every model alias of Claude Code is named, so no call leaves under a Claude name.
        $entries.ANTHROPIC_MODEL = $model
        $entries.ANTHROPIC_DEFAULT_OPUS_MODEL = $model
        $entries.ANTHROPIC_DEFAULT_SONNET_MODEL = $model
        $entries.ANTHROPIC_DEFAULT_HAIKU_MODEL = if ($fastModel) { $fastModel } else { $model }
    }
    $entries.CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY = '1'
    foreach ($name in $entries.Keys) { $target | Add-Member -NotePropertyName $name -NotePropertyValue $entries[$name] -Force }

    $json = $settings | ConvertTo-Json -Depth 64
    [System.IO.File]::WriteAllText($file, $json + "`n", (New-Object System.Text.UTF8Encoding($false)))

    Write-Host "Claude Code now uses the gateway at $gateway." -ForegroundColor Green
    if ($backup) { Write-Host "The settings as they were: $backup" }
    Write-Host 'Start it with: claude'
}
