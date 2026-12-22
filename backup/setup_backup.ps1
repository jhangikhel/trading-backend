# One-time setup (or update) of the nightly Google Drive backup on the API server.
# Run it yourself in a terminal on this PC - it asks for the passwords, so they
# never appear on screen or in any chat:
#   powershell -ExecutionPolicy Bypass -File backup\setup_backup.ps1 -RcloneConf <rclone.conf> -Rclone <rclone.exe>
#
#  1. asks for the backup password (encrypts every backup file), the Gmail address
#     that sends failure alerts, its Gmail app password, and where alerts go
#  2. sends backup.py, install_backup.sh and the settings to the server the same
#     way deploy_backend.ps1 does (temporary S3 object -> SSM), deleted right after
#  3. on the server: installs mysqldump + rclone, the backup script and the 23:00 IST
#     timer, sends a test alert email and runs the first backup now
#  4. downloads that first database backup from Google Drive and restores it into
#     a temporary MySQL on this PC (restore_test.ps1) to prove it can be restored
#  5. deletes the local copy of the Google Drive sign-in (-RcloneConf)
# Needs the AWS CLI profile "trading-mumbai". The trading API is not restarted.
param(
    [Parameter(Mandatory)] [string]$RcloneConf,
    [Parameter(Mandatory)] [string]$Rclone,
    [string]$LogFile = (Join-Path $env:TEMP "trading-backup-setup.log")
)
$ErrorActionPreference = "Stop"
$env:AWS_PROFILE = "trading-mumbai"; $env:AWS_REGION = "ap-south-1"; $env:AWS_PAGER = ""
$InstanceId = "i-00c96266f50cb8f7e"
$Bucket     = "trading-backend-deploy-641127253711-aps1"
$NoBom      = New-Object Text.UTF8Encoding $false

function Get-Plain([Security.SecureString]$s) {
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}
function Write-Lf([string]$Path, [string]$Text) { [IO.File]::WriteAllText($Path, ($Text -replace "`r`n", "`n"), $NoBom) }
function Write-Log([string]$Text) { Write-Host $Text; Add-Content -Path $LogFile -Value $Text -Encoding utf8 }

if (-not (Test-Path $RcloneConf)) { throw "Google Drive sign-in file not found: $RcloneConf" }
Set-Content -Path $LogFile -Value "trading backup setup $(Get-Date -Format s)" -Encoding utf8

# ---------------------------------------------------------------- questions
Write-Host ""
Write-Host "Backup password: encrypts every backup file. Without it a backup CANNOT be restored." -ForegroundColor Yellow
Write-Host "Save it in a password manager before you go on." -ForegroundColor Yellow
while ($true) {
    $pass1 = Read-Host "Backup password (at least 12 characters)" -AsSecureString
    $pass2 = Read-Host "Same password again" -AsSecureString
    $p1 = Get-Plain $pass1; $p2 = Get-Plain $pass2
    if ($p1 -ne $p2) { Write-Host "The two passwords differ - try again." -ForegroundColor Red; continue }
    if ($p1.Length -lt 12) { Write-Host "Too short - use at least 12 characters." -ForegroundColor Red; continue }
    break
}
$p2 = $null
do { $smtpUser = (Read-Host "Gmail address that sends the failure alerts").Trim() } until ($smtpUser -match '^[^@\s]+@[^@\s]+\.[^@\s]+$')
Write-Host "Gmail app password: Google account -> Security -> 2-Step Verification must be on ->"
Write-Host "https://myaccount.google.com/apppasswords -> create one named 'trading backup' (16 letters)."
do { $appPass = (Get-Plain (Read-Host "Gmail app password for $smtpUser" -AsSecureString)) -replace '\s', '' } until ($appPass.Length -ge 16)
$alertTo = (Read-Host "Send alerts to [$smtpUser]").Trim()
if (-not $alertTo) { $alertTo = $smtpUser }

# ---------------------------------------------------------------- bundle
$Tmp = Join-Path $env:TEMP ("trading-backup-setup-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force $Tmp | Out-Null
$S3Key = "tmp/backup-setup-$([guid]::NewGuid().ToString('N')).tgz"
try {
    Write-Lf (Join-Path $Tmp "backup.py")         ([IO.File]::ReadAllText((Join-Path $PSScriptRoot "backup.py")))
    Write-Lf (Join-Path $Tmp "install_backup.sh") ([IO.File]::ReadAllText((Join-Path $PSScriptRoot "install_backup.sh")))
    Write-Lf (Join-Path $Tmp "rclone.conf")       ([IO.File]::ReadAllText($RcloneConf))
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($p1))
    Write-Lf (Join-Path $Tmp "backup.env") (@(
        "# Trading backup settings (backup.py). Written by setup_backup.ps1.",
        "BACKUP_PASSPHRASE_B64=$b64",
        "ALERT_EMAIL_TO=$alertTo",
        "SMTP_USER=$smtpUser",
        "SMTP_PASSWORD=$appPass",
        "GDRIVE_FOLDER=TradingBackups",
        "KEEP=4", "") -join "`n")
    $b64 = $null; $appPass = $null
    Write-Lf (Join-Path $Tmp "setup_remote.sh") @'
#!/bin/bash
# Runs on the server as root from the setup bundle.
set -u
D="$(cd "$(dirname "$0")" && pwd)"
bash "$D/install_backup.sh" || { echo "INSTALL FAILED"; exit 1; }
install -m 600 -o root -g root "$D/backup.env"  /etc/trading-backup/backup.env
install -m 600 -o root -g root "$D/rclone.conf" /etc/trading-backup/rclone.conf
echo "settings installed"
echo "=== test email"
python3 /usr/local/lib/trading-backup/backup.py --test-email
echo "=== first backup (runs at low priority; trading is not affected)"
START="$(date '+%Y-%m-%d %H:%M:%S')"
systemctl start trading-backup.service; RC=$?
journalctl -u trading-backup --since "$START" -o cat --no-pager | grep -v -e '^Starting ' -e '^Finished ' | tail -40
echo "=== google drive"
python3 /usr/local/lib/trading-backup/backup.py --list
[ $RC = 0 ] && echo "FIRST BACKUP OK" || echo "FIRST BACKUP FAILED"
'@
    $Archive = Join-Path $env:TEMP "trading-backup-setup.tgz"
    & "$env:SystemRoot\System32\tar.exe" -czf $Archive -C $Tmp .
    if ($LASTEXITCODE -ne 0) { throw "packaging failed" }
    Remove-Item -Recurse -Force $Tmp

    Write-Log "Sending the setup to the server..."
    aws s3 cp $Archive "s3://$Bucket/$S3Key" --only-show-errors
    if ($LASTEXITCODE -ne 0) { throw "upload to S3 failed" }
    Remove-Item -Force $Archive
    $Url = aws s3 presign "s3://$Bucket/$S3Key" --expires-in 600

    $params = @{ commands = @(
        "set -eu",
        "D=`$(mktemp -d)",
        "curl -fsSL -o `"`$D/b.tgz`" `"$Url`"",
        "tar -xzf `"`$D/b.tgz`" -C `"`$D`"",
        "rc=0; bash `"`$D/setup_remote.sh`" || rc=`$?",
        "rm -rf `"`$D`"",
        "exit `$rc"
    ); executionTimeout = @("3600") } | ConvertTo-Json -Compress
    $ParamFile = Join-Path $env:TEMP "trading-backup-ssm.json"
    [IO.File]::WriteAllText($ParamFile, $params)
    $CmdId = aws ssm send-command --instance-ids $InstanceId --document-name AWS-RunShellScript `
        --comment "trading backup setup" --parameters "file://$ParamFile" --query Command.CommandId --output text
    Remove-Item -Force $ParamFile
    if ($LASTEXITCODE -ne 0) { throw "send-command failed" }
    Write-Log "Installing and running the first backup on the server (a few minutes)..."
    do {
        Start-Sleep 10
        $status = $null
        try { $status = aws ssm get-command-invocation --command-id $CmdId --instance-id $InstanceId --query Status --output text 2>$null } catch { }
    } while ($status -in @("Pending", "InProgress", "Delayed", $null, ""))
}
finally {
    # The bundle holds the settings: never leave it in S3.
    try { aws s3 rm "s3://$Bucket/$S3Key" --only-show-errors 2>$null } catch { }
    if (Test-Path $Tmp) { Remove-Item -Recurse -Force $Tmp }
}
$out = aws ssm get-command-invocation --command-id $CmdId --instance-id $InstanceId --query StandardOutputContent --output text
$err = aws ssm get-command-invocation --command-id $CmdId --instance-id $InstanceId --query StandardErrorContent --output text
Write-Log "----- server ($status) -----"
Write-Log ($out -join "`n")
if ($err -and ($err -join "").Trim()) { Write-Log "----- server stderr -----"; Write-Log ($err -join "`n") }

# ---------------------------------------------------------------- restore test
if (($out -join "`n") -match "FIRST BACKUP OK") {
    $dl = Join-Path $env:TEMP "trading-backup-restore-test"
    New-Item -ItemType Directory -Force $dl | Out-Null
    Write-Log "Downloading the new database backup from Google Drive..."
    & $Rclone --config $RcloneConf copy "gdrive:TradingBackups/database" $dl --max-age 3h --include "trading-db_*.sql.gpg" --stats 0
    $file = Get-ChildItem $dl -Filter "trading-db_*.sql.gpg" | Sort-Object Name -Descending | Select-Object -First 1
    if ($file) {
        & (Join-Path $PSScriptRoot "restore_test.ps1") -File $file.FullName -Passphrase $pass1 -LogFile $LogFile
        Remove-Item -Force $file.FullName
    } else { Write-Log "Could not download the backup from Google Drive - restore test skipped." }
} else { Write-Log "First backup did not succeed - restore test skipped." }

$p1 = $null
Remove-Item -Force $RcloneConf
Write-Log "Removed the local Google Drive sign-in file (the server keeps its own copy)."
Write-Log "Log (no passwords in it): $LogFile"
