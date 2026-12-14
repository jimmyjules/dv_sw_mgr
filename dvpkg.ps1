<#
.SYNOPSIS
  dvpkg - minimal CLI for the d.velop software repository (PowerShell port of dvpkg.py).

.DESCRIPTION
  Reads feeds.json, <feed>/packages.json and <feed>/products.json and downloads
  .ddp packages. Works with Windows PowerShell 5.1 and PowerShell 7+.
  Uses the Windows system proxy with the logged-on user's credentials.

.EXAMPLE
  .\dvpkg.ps1 feeds
  .\dvpkg.ps1 list -Feed annual_2026 -Grep identity
  .\dvpkg.ps1 info -Feed annual_2026 actions
  .\dvpkg.ps1 download -Feed annual_2026 actions -Deps -Out C:\ddp
  .\dvpkg.ps1 diff -Feed annual_2026 -Out D:\dvelop-feed
  .\dvpkg.ps1 mirror -Feed annual_2026 -Out D:\dvelop-feed -Only identityprovider,actions
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0, Mandatory = $true)]
    [ValidateSet('feeds', 'list', 'info', 'download', 'mirror', 'diff')]
    [string]$Command,
    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$Ids = @(),
    [Alias('f')][string]$Feed = 'current',
    [Alias('g')][string]$Grep,
    [Alias('o')][string]$Out = '.',
    [string[]]$Only = @(),
    [switch]$Deps
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$Base = if ($env:DVPKG_BASE) { $env:DVPKG_BASE } else { 'https://repository.d-velop.de' }
# Fix "-Only a,b" when called through powershell.exe -File (arrives as one string)
$Ids = @($Ids | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$Only = @($Only | ForEach-Object { $_ -split ',' } | Where-Object { $_ })

function New-Client {
    $wc = New-Object System.Net.WebClient
    $wc.Headers['User-Agent'] = 'dvpkg/0.1'
    if ($env:DV_SERIAL) { $wc.Headers['x-dv-serial'] = $env:DV_SERIAL }
    $proxy = [System.Net.WebRequest]::GetSystemWebProxy()
    $proxy.Credentials = [System.Net.CredentialCache]::DefaultNetworkCredentials
    $wc.Proxy = $proxy
    $wc.Encoding = [System.Text.Encoding]::UTF8
    return $wc
}

function Get-Text([string]$Path) {
    $wc = New-Client
    try { return $wc.DownloadString("$Base/$($Path.TrimStart('/'))") } finally { $wc.Dispose() }
}

function Get-Json([string]$Path) { return (Get-Text $Path | ConvertFrom-Json) }

function Save-Url([string]$Url, [string]$Dest) {
    $tmp = "$Dest.part"
    $wc = New-Client
    try { $wc.DownloadFile($Url, $tmp) } finally { $wc.Dispose() }
    Move-Item -LiteralPath $tmp -Destination $Dest -Force
}

function Resolve-FeedPath([string]$Name) {
    if ($Name -cmatch '^[a-z0-9_/]+$') { return $Name.Trim('/') }
    foreach ($f in (Get-Json 'feeds.json')) {
        if ($f.Id -eq $Name) { return ($f.Source.TrimEnd('/') -split '/')[-1] }
    }
    throw "unknown feed '$Name'"
}

function Get-Index([string]$FeedPath) {
    $h = [ordered]@{}
    try { $idx = Get-Json "$FeedPath/packages.json" }
    catch { throw "cannot load feed '$FeedPath' ($($_.Exception.InnerException.Message)). Try: dvpkg.ps1 feeds" }
    foreach ($p in $idx.Packages) { $h[$p.id] = $p }
    return $h
}

function Resolve-Deps($Pkgs, [string[]]$Roots) {
    $out = New-Object System.Collections.Generic.List[string]
    $seen = @{}
    $walk = {
        param($i)
        if ($seen.ContainsKey($i)) { return }
        $seen[$i] = $true
        if (-not $Pkgs.Contains($i)) { Write-Warning "dependency '$i' not in feed"; return }
        foreach ($d in @($Pkgs[$i].dependencies)) { if ($d) { & $walk $d.id } }
        $out.Add($i)
    }
    foreach ($r in $Roots) { & $walk $r }
    return , $out.ToArray()
}

function Format-MB($bytes) { return ('{0,8:N1} MB' -f ([double]$bytes / 1e6)) }

function Save-Package([string]$FeedPath, $P, [string]$Dir) {
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    $path = Join-Path $Dir $P.package
    if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -eq [int64]$P.packagesize) {
        Write-Host "= $($P.id) $($P.version) (up to date)"
        return $false
    }
    Write-Host ("v {0} {1} ({2:N1} MB)" -f $P.id, $P.version, ([double]$P.packagesize / 1e6))
    Save-Url "$Base/$FeedPath/$($P.package)" $path
    $len = (Get-Item -LiteralPath $path).Length
    if ($P.packagesize -and $len -ne [int64]$P.packagesize) { throw "size mismatch for $($P.package): $len != $($P.packagesize)" }
    return $true
}

try {
    switch ($Command) {
        'feeds' {
            Get-Json 'feeds.json' | ForEach-Object { '{0,-12} {1,-45} {2}' -f $_.Id, $_.Source, $_.Description }
        }
        'list' {
            $pkgs = Get-Index (Resolve-FeedPath $Feed)
            foreach ($p in ($pkgs.Values | Sort-Object id)) {
                if ($Grep -and ("$($p.id) $($p.name)" -notlike "*$Grep*")) { continue }
                '{0,-32} {1,-14} {2}  {3}' -f $p.id, $p.version, (Format-MB $p.packagesize), $p.name
            }
        }
        'info' {
            $pkgs = Get-Index (Resolve-FeedPath $Feed)
            foreach ($i in $Ids) {
                if ($pkgs.Contains($i)) { $pkgs[$i] | ConvertTo-Json -Depth 5 } else { Write-Warning "$i not found" }
            }
        }
        'download' {
            if (-not $Ids) { throw 'download: package id(s) required' }
            $fp = Resolve-FeedPath $Feed
            $pkgs = Get-Index $fp
            $list = if ($Deps) { Resolve-Deps $pkgs $Ids } else { $Ids }
            foreach ($i in $list) {
                if (-not $pkgs.Contains($i)) { Write-Warning "$i not found"; continue }
                [void](Save-Package $fp $pkgs[$i] $Out)
            }
        }
        'mirror' {
            $fp = Resolve-FeedPath $Feed
            New-Item -ItemType Directory -Force -Path $Out | Out-Null
            $raw = Get-Text "$fp/packages.json"
            $pkgs = [ordered]@{}
            foreach ($p in ($raw | ConvertFrom-Json).Packages) { $pkgs[$p.id] = $p }
            $list = if ($Only) { Resolve-Deps $pkgs $Only } else { @($pkgs.Keys | Sort-Object) }
            $changed = 0
            foreach ($i in $list) {
                $p = $pkgs[$i]
                if (Save-Package $fp $p $Out) { $changed++ }
                foreach ($key in 'changelog', 'changelog-de') {
                    $rel = $p.$key
                    if (-not $rel) { continue }
                    $dst = Join-Path $Out ($rel -replace '/', [IO.Path]::DirectorySeparatorChar)
                    New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
                    try { Save-Url "$Base/$fp/$rel" $dst } catch { }
                }
            }
            foreach ($extra in 'products.json', 'EULA.html', 'EULA_en.html') {
                try { Save-Url "$Base/$fp/$extra" (Join-Path $Out $extra) } catch { }
            }
            # write index last, byte-identical to upstream
            [IO.File]::WriteAllText((Join-Path $Out 'packages.json'), $raw, (New-Object System.Text.UTF8Encoding $false))
            Write-Host "$changed package(s) updated in $Out"
        }
        'diff' {
            $up = Get-Index (Resolve-FeedPath $Feed)
            $loc = @{}
            $idx = Join-Path $Out 'packages.json'
            if (Test-Path -LiteralPath $idx) {
                foreach ($p in ([IO.File]::ReadAllText($idx) | ConvertFrom-Json).Packages) { $loc[$p.id] = $p }
            }
            $all = @($up.Keys) + @($loc.Keys) | Sort-Object -Unique
            foreach ($i in $all) {
                $u = if ($up.Contains($i)) { $up[$i] } else { $null }
                $l = if ($loc.ContainsKey($i)) { $loc[$i] } else { $null }
                if (-not $l) { '+ {0,-32} {1}' -f $i, $u.version }
                elseif (-not $u) { '- {0,-32} {1}' -f $i, $l.version }
                elseif ($u.version -ne $l.version) { '~ {0,-32} {1} -> {2}' -f $i, $l.version, $u.version }
            }
        }
    }
}
catch {
    Write-Error $_.Exception.Message -ErrorAction Continue
    exit 1
}
