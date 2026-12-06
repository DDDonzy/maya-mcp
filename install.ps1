<#
.SYNOPSIS
Configure maya-agent to use the newest installed Maya's mayapy.exe (or a specified version/directory).

.EXAMPLE
.\install.ps1                    # Auto-detect latest installed Maya
.\install.ps1 -Version 2024      # Pin Maya 2024 as default
.\install.ps1 -MayaDir "D:\Autodesk\Maya2025"
#>
param(
    [string]$Version,
    [string]$MayaDir,
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$PackageRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

function Get-MayaInstallations {
    $map = @{}

    # 1. Registry: HKLM:\SOFTWARE\Autodesk\Maya\<year>\Setup\InstallPath
    $regRoot = "HKLM:\SOFTWARE\Autodesk\Maya"
    if (Test-Path $regRoot) {
        Get-ChildItem $regRoot -ErrorAction SilentlyContinue | ForEach-Object {
            $name = $_.PSChildName
            if ($name -match '^(\d{4}(?:\.\d+)*)$') {
                $ver = $Matches[1]
                $ip = Join-Path $_.PSPath "Setup\InstallPath"
                $loc = (Get-ItemProperty $ip -ErrorAction SilentlyContinue).MAYA_INSTALL_LOCATION
                if ($loc) {
                    $dir = $loc.TrimEnd('\', '/')
                    $mp = Join-Path $dir "bin\mayapy.exe"
                    if (Test-Path $mp) {
                        $map[$dir.ToLowerInvariant()] = [PSCustomObject]@{
                            Version = $ver
                            Dir     = $dir
                            Mayapy  = $mp
                        }
                    }
                }
            }
        }
    }

    # 2. Standard Program Files scan
    $bases = @("C:\Program Files\Autodesk")
    if ($env:ProgramFiles) {
        $pf = Join-Path $env:ProgramFiles "Autodesk"
        if ($bases -notcontains $pf) { $bases += $pf }
    }
    foreach ($base in $bases) {
        if (Test-Path $base) {
            Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | ForEach-Object {
                if ($_.Name -match '^Maya(\d{4}(?:\.\d+)*)$') {
                    $ver = $Matches[1]
                    $dir = $_.FullName
                    $mp = Join-Path $dir "bin\mayapy.exe"
                    if ((Test-Path $mp) -and (-not $map.ContainsKey($dir.ToLowerInvariant()))) {
                        $map[$dir.ToLowerInvariant()] = [PSCustomObject]@{
                            Version = $ver
                            Dir     = $dir
                            Mayapy  = $mp
                        }
                    }
                }
            }
        }
    }

    return $map.Values | Sort-Object {
        $parts = $_.Version.Split('.') | ForEach-Object { [int]$_ }
        $score = 0
        for ($i = 0; $i -lt $parts.Count; $i++) {
            $score = $score * 1000 + $parts[$i]
        }
        $score
    } -Descending
}

$installed = @(Get-MayaInstallations)
if ($installed.Count -gt 0) {
    Write-Host "Detected Autodesk Maya installations:"
    $installed | ForEach-Object { Write-Host ("  - Maya {0}: {1}" -f $_.Version, $_.Mayapy) }
}

$selected = $null
if ($MayaDir) {
    $dir = $MayaDir.TrimEnd('\', '/')
    $mp = Join-Path $dir "bin\mayapy.exe"
    if (-not (Test-Path $mp)) {
        throw "mayapy.exe not found under '$dir\bin\mayapy.exe'."
    }
    $ver = if ($dir -match 'Maya(\d{4}(?:\.\d+)*)') { $Matches[1] } else { "custom" }
    $selected = [PSCustomObject]@{ Version = $ver; Dir = $dir; Mayapy = $mp }
} elseif ($Version) {
    $norm = ($Version -replace '(?i)^maya\s*', '').Trim()
    $selected = $installed | Where-Object { $_.Version -eq $norm } | Select-Object -First 1
    if (-not $selected) {
        $selected = $installed | Where-Object { $_.Version -like "$norm.*" } | Select-Object -First 1
    }
    if (-not $selected) {
        $avail = ($installed | ForEach-Object { $_.Version }) -join ", "
        throw "Maya $norm not found. Detected versions: $avail"
    }
} else {
    $selected = $installed | Select-Object -First 1
    if (-not $selected) {
        throw "No Autodesk Maya installation with bin\mayapy.exe detected. Re-run with -MayaDir <path>."
    }
}

$mcpServerPath = Join-Path $PackageRoot "mcp_server.py"
$mcpConfigPath = Join-Path $PackageRoot "mcp_config.json"
$cfgPath       = Join-Path $PackageRoot "config.json"

$existingPort = 45719
if (Test-Path $cfgPath) {
    try {
        $old = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($old.port) { $existingPort = [int]$old.port }
    } catch {}
}
$targetPort = if ($Port -gt 0) { $Port } else { $existingPort }

$pinMode = if ($MayaDir) { "path" } elseif ($Version) { "version" } else { "auto" }

# Write tidy 2-space UTF-8 (no BOM) JSON files via the selected mayapy.exe
& $selected.Mayapy -c @"
import json, pathlib, sys
mcp_cfg = {
    'mcpServers': {
        'maya-agent': {
            'command': sys.argv[1],
            'args': [sys.argv[2]],
            'env': {'PYTHONUTF8': '1'},
        }
    }
}
pathlib.Path(sys.argv[3]).write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

cfg = {'port': int(sys.argv[5])}
if sys.argv[6] == 'path':
    cfg['mayapy_path'] = sys.argv[1]
elif sys.argv[6] == 'version':
    cfg['maya_version'] = sys.argv[7]
pathlib.Path(sys.argv[4]).write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
"@ $selected.Mayapy $mcpServerPath $mcpConfigPath $cfgPath $targetPort $pinMode $selected.Version

if ($LASTEXITCODE -ne 0) {
    throw "Failed to write configuration files via mayapy.exe"
}

Write-Host ""
Write-Host ("Configured maya-agent -> Maya {0} ({1})" -f $selected.Version, $selected.Mayapy)
Write-Host ("  mcp_config.json : {0}" -f $mcpConfigPath)
Write-Host ("  config.json     : {0} (port {1})" -f $cfgPath, $targetPort)
