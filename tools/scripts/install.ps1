#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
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

param(
    [string]$Version = 'latest',
    [string]$InstallDir = "$env:LOCALAPPDATA\Programs\MultiRAG",
    [string]$GitHubRepo = 'yuehong136/MultiRAG',
    [ValidatePattern('^[a-zA-Z0-9_-]+$')]
    [string]$CliName = 'multirag_cli'
)

$ErrorActionPreference = 'Stop'

function Get-Platform {
    $arch = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) {
        $arch = $env:PROCESSOR_ARCHITEW6432
    }
    switch ($arch) {
        'AMD64' { return 'amd64' }
        'ARM64' { return 'arm64' }
        default { throw "Unsupported Windows architecture: $arch" }
    }
}

function Get-ReleaseVersion {
    param([string]$RequestedVersion)

    if ($RequestedVersion -eq 'latest') {
        $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$GitHubRepo/releases/latest" -TimeoutSec 30
        $RequestedVersion = $release.tag_name
    }
    if ($RequestedVersion -notmatch '^[a-zA-Z0-9][a-zA-Z0-9.-]*$') {
        throw "Invalid release tag: $RequestedVersion"
    }
    return $RequestedVersion
}

function Get-DownloadInfo {
    param([string]$ResolvedVersion, [string]$Arch)

    $fileName = "$CliName-$ResolvedVersion-windows-$Arch.exe"
    $baseUrl = "https://github.com/$GitHubRepo/releases/download/$ResolvedVersion"
    return @{
        FileName = $fileName
        BinaryUrl = "$baseUrl/$fileName"
        ChecksumUrl = "$baseUrl/SHA256SUMS"
    }
}

function Download-File {
    param([string]$Url, [string]$OutputPath)

    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $OutputPath -TimeoutSec 120
}

function Test-Checksum {
    param([string]$BinaryPath, [string]$ChecksumPath, [string]$FileName)

    $entries = @(Get-Content -LiteralPath $ChecksumPath | Where-Object {
        $parts = $_ -split '\s+'
        $parts.Count -eq 2 -and $parts[1] -ceq $FileName
    })
    if ($entries.Count -ne 1) {
        throw "Expected one checksum for $FileName in SHA256SUMS"
    }
    $expected = ($entries[0] -split '\s+')[0]
    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $BinaryPath).Hash
    if ($actual -ne $expected) {
        throw "Checksum verification failed for $FileName"
    }
    Write-Host "Verified SHA-256 for $FileName"
}

function Install-CLI {
    param([string]$TempFile, [string]$TargetDir)

    [IO.Directory]::CreateDirectory($TargetDir) | Out-Null
    $targetFile = Join-Path $TargetDir "$CliName.exe"
    [IO.File]::Copy($TempFile, $targetFile, $true)

    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (($userPath -split ';') -notcontains $TargetDir) {
        $newPath = if ($userPath) { "$userPath;$TargetDir" } else { $TargetDir }
        [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
        Write-Host 'Open a new terminal for PATH changes to take effect.'
    }
    Write-Host "Installed $targetFile"
}

function Test-Installation {
    param([string]$CliPath, [string]$ResolvedVersion)

    $reported = & $CliPath --version
    $pattern = '^{0} {1} \([^)]+\)$' -f [regex]::Escape($CliName), [regex]::Escape($ResolvedVersion)
    if ($LASTEXITCODE -ne 0 -or $reported -isnot [string] -or $reported -cnotmatch $pattern) {
        throw "Downloaded CLI could not report its expected version: $ResolvedVersion"
    }
    Write-Host $reported
}

function Main {
    $arch = Get-Platform
    $resolvedVersion = Get-ReleaseVersion -RequestedVersion $Version
    $downloadInfo = Get-DownloadInfo -ResolvedVersion $resolvedVersion -Arch $arch
    $tempDir = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())

    try {
        [IO.Directory]::CreateDirectory($tempDir) | Out-Null
        $tempBinary = Join-Path $tempDir "$CliName.exe"
        $tempSums = Join-Path $tempDir 'SHA256SUMS'
        Download-File -Url $downloadInfo.BinaryUrl -OutputPath $tempBinary
        Download-File -Url $downloadInfo.ChecksumUrl -OutputPath $tempSums
        Test-Checksum -BinaryPath $tempBinary -ChecksumPath $tempSums -FileName $downloadInfo.FileName
        Test-Installation -CliPath $tempBinary -ResolvedVersion $resolvedVersion
        $targetDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
        Install-CLI -TempFile $tempBinary -TargetDir $targetDir
    }
    finally {
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Main
