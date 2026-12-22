# Restore test: decrypt a database backup and load it into a throwaway MySQL on
# this PC (its own data folder and port 3399 - your normal MySQL is not touched),
# count the rows of every table, then delete everything it made.
#   powershell -ExecutionPolicy Bypass -File backup\restore_test.ps1 -File <trading-db_...sql.gpg>
# Download the file from Google Drive (TradingBackups/database) first. Asks for the
# backup password unless setup_backup.ps1 passes it in.
param(
    [Parameter(Mandatory)] [string]$File,
    [Security.SecureString]$Passphrase,
    [string]$LogFile  = (Join-Path $env:TEMP "trading-backup-restore-test.log"),
    [string]$MySqlBin = "C:\Program Files\MySQL\MySQL Server 8.0\bin",
    [string]$Gpg      = "C:\Program Files\Git\usr\bin\gpg.exe",
    [int]$Port        = 3399
)
# Native tools write progress to stderr; check exit codes instead of stopping on it.
$ErrorActionPreference = "Continue"
function Write-Log([string]$Text) { Write-Host $Text; Add-Content -Path $LogFile -Value $Text -Encoding utf8 }
function Fwd([string]$p) { $p -replace '\\', '/' }

foreach ($t in @($Gpg, (Join-Path $MySqlBin "mysqld.exe"), $File)) { if (-not (Test-Path $t)) { Write-Log "Not found: $t"; exit 1 } }
if (-not $Passphrase) { $Passphrase = Read-Host "Backup password" -AsSecureString }
$mysqld = Join-Path $MySqlBin "mysqld.exe"; $mysql = Join-Path $MySqlBin "mysql.exe"; $mysqladmin = Join-Path $MySqlBin "mysqladmin.exe"
$conn = @("--no-defaults", "-uroot", "-h127.0.0.1", "--port=$Port")
$Work = Join-Path $env:TEMP ("trading-restore-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$Data = Join-Path $Work "data"; $Sql = Join-Path $Work "dump.sql"
New-Item -ItemType Directory -Force $Work | Out-Null
$server = $null
$ok = $false
try {
    Write-Log "Restore test of $(Split-Path $File -Leaf)"
    # Exact UTF-8 bytes in a file (as the server encrypts); piping text would mangle non-ASCII characters.
    $PassFile = Join-Path $Work "pass"
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Passphrase)
    try {
        [IO.File]::WriteAllBytes($PassFile, [Text.Encoding]::UTF8.GetBytes([Runtime.InteropServices.Marshal]::PtrToStringBSTR($b)))
        & $Gpg --batch --yes --quiet --no-symkey-cache --pinentry-mode loopback --passphrase-file (Fwd $PassFile) --decrypt --output (Fwd $Sql) (Fwd $File)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b)
        Remove-Item -Force $PassFile -ErrorAction SilentlyContinue
    }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Sql)) { throw "decrypt failed - wrong password or damaged file" }
    $tail = Get-Content $Sql -Tail 1
    Write-Log ("decrypted: {0:N1} MB of SQL, last line: {1}" -f ((Get-Item $Sql).Length / 1MB), $tail)
    if ($tail -notmatch "Dump completed") { throw "the dump is incomplete" }

    Write-Log "starting a temporary MySQL on port $Port..."
    $p = Start-Process $mysqld -ArgumentList @("--no-defaults", "--initialize-insecure", "--datadir=`"$Data`"", "--console") `
        -NoNewWindow -Wait -PassThru -RedirectStandardError (Join-Path $Work "init.log") -RedirectStandardOutput (Join-Path $Work "init.out")
    if ($p.ExitCode -ne 0) { throw "mysqld --initialize failed: $(Get-Content (Join-Path $Work 'init.log') -Tail 5)" }
    $server = Start-Process $mysqld -ArgumentList @("--no-defaults", "--datadir=`"$Data`"", "--port=$Port", "--bind-address=127.0.0.1",
        "--mysqlx=OFF", "--skip-log-bin", "--max-allowed-packet=1G", "--innodb-buffer-pool-size=512M",
        "--innodb-flush-log-at-trx-commit=0", "--innodb-doublewrite=OFF", "--console") `
        -NoNewWindow -PassThru -RedirectStandardError (Join-Path $Work "mysqld.log") -RedirectStandardOutput (Join-Path $Work "mysqld.out")
    $up = $false
    for ($i = 0; $i -lt 90 -and -not $up; $i++) {
        Start-Sleep 1
        & $mysqladmin @conn ping 2>$null | Out-Null
        $up = ($LASTEXITCODE -eq 0)
    }
    if (-not $up) { throw "temporary MySQL did not start: $(Get-Content (Join-Path $Work 'mysqld.log') -Tail 5)" }

    & $mysql @conn -e "CREATE DATABASE trading CHARACTER SET utf8mb4"
    Write-Log "loading the dump..."
    $t0 = Get-Date
    & $mysql @conn --default-character-set=utf8mb4 --max-allowed-packet=1G trading -e "source $(Fwd $Sql)"
    if ($LASTEXITCODE -ne 0) { throw "loading the dump failed" }
    Write-Log ("loaded in {0:N0}s" -f ((Get-Date) - $t0).TotalSeconds)

    $tables = @(& $mysql @conn -N -B -e "SELECT table_name FROM information_schema.tables WHERE table_schema='trading' ORDER BY table_name")
    $bt = [char]96
    $q = ($tables | ForEach-Object { "SELECT '$_', COUNT(*) FROM trading.$bt$_$bt" }) -join " UNION ALL "
    $rows = @(& $mysql @conn -N -B -e $q | ForEach-Object { $c = $_ -split "`t"; [pscustomobject]@{ Table = $c[0]; Rows = [long]$c[1] } })
    Write-Log ("restored {0} tables, {1:N0} rows:" -f $rows.Count, ($rows | Measure-Object Rows -Sum).Sum)
    Write-Log (($rows | Sort-Object Rows -Descending | Format-Table -AutoSize | Out-String).TrimEnd())
    $ok = $rows.Count -gt 0
}
catch { Write-Log "RESTORE TEST FAILED: $_" }
finally {
    if ($server -and -not $server.HasExited) {
        & $mysqladmin @conn shutdown 2>$null | Out-Null
        if (-not $server.WaitForExit(60000)) { Stop-Process -Id $server.Id -Force }
    }
    Start-Sleep 1
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue   # decrypted SQL + temporary MySQL
}
if ($ok) { Write-Log "RESTORE TEST OK - the backup can be restored." } else { exit 1 }
