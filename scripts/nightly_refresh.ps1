# Scheduled refresh: FX, price snapshot (Skinport bulk, CSFloat when keyed),
# fair value, contract evaluation, export, then the dashboard data files.
# Runs in a few minutes.
#
# Register with Task Scheduler (see README, "Scheduled refresh").
# Output goes to data\logs\refresh_<date>.log with -v on; several runs a day
# append to the same file.
#
#   -Publish   after export-site, commit site\data\ and push it, which is what
#              triggers the GitHub Pages deploy. Without the switch the files
#              are regenerated locally and nothing leaves the machine.
#
# Only site\data\ is ever staged. The commit is made with an explicit pathspec,
# so anything else that happens to be modified or staged in the working tree
# stays out of it.
#
# Redirection is handed to cmd.exe on purpose. Windows PowerShell 5.1 wraps a
# native command's stderr in NativeCommandError records and writes redirected
# text as UTF-16, which turned the first log into unreadable noise. cmd.exe
# appends the bytes Python wrote, which with PYTHONIOENCODING=utf-8 is UTF-8.

param([switch] $Publish)

$ErrorActionPreference = "Continue"
$root   = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "data\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null

$stamp = Get-Date -Format "yyyy-MM-dd"
$log   = Join-Path $logDir "refresh_$stamp.log"
$utf8  = New-Object System.Text.UTF8Encoding($false)

function Write-Log([string] $line) {
    [System.IO.File]::AppendAllText($log, $line + "`r`n", $utf8)
}

function Invoke-Logged([string] $command) {
    cmd.exe /c "$command >> `"$log`" 2>&1"
    return $LASTEXITCODE
}

$env:PYTHONIOENCODING = "utf-8"
Set-Location $root

Write-Log "=== refresh started $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ==="
$code = Invoke-Logged "`"$python`" -m cs2skins.cli refresh -v"
Write-Log "=== refresh finished $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') exit $code ==="

# The dashboard files are rebuilt even after a partly failed refresh: the page
# then shows the older price time, and its stale banner does the explaining.
$siteCode = Invoke-Logged "`"$python`" -m cs2skins.cli export-site"
Write-Log "=== export-site exit $siteCode ==="

if ($Publish -and $siteCode -eq 0) {
    Invoke-Logged "git add -- site/data" | Out-Null
    cmd.exe /c "git diff --cached --quiet -- site/data"
    if ($LASTEXITCODE -ne 0) {
        # No spaces in the message: it travels through cmd.exe, and nested
        # quotes there are the kind of thing that works until it does not.
        $message = "site-data-$(Get-Date -Format 'yyyy-MM-ddTHHmm')"
        $commit = Invoke-Logged "git commit -m $message -- site/data"
        $push = 1
        if ($commit -eq 0) { $push = Invoke-Logged "git push origin HEAD" }
        Write-Log "=== publish: commit exit $commit, push exit $push ==="
        if ($push -ne 0) { $code = [Math]::Max($code, 1) }
    } else {
        Write-Log "=== publish: site data unchanged, nothing to push ==="
    }
} elseif (-not $Publish) {
    Write-Log "=== publish skipped (run with -Publish to push site\data) ==="
}

exit ([Math]::Max($code, $siteCode))
