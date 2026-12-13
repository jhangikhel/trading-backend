# Push the current backend code to the AWS server and restart it.
#   powershell -File deploy\deploy_backend.ps1
# Ships only *.py + requirements.txt. Server-side state (trading_data/,
# nginx/HTTPS config, admin token, CORS list) is never touched.
$ErrorActionPreference = "Stop"

$Server  = "ubuntu@13.237.16.113"
$KeyFile = Join-Path $env:USERPROFILE ".ssh\trading-api-aws.pem"
$ApiUrl  = "https://13-237-16-113.sslip.io"

$Root = Split-Path $PSScriptRoot -Parent
$Tmp  = Join-Path $env:TEMP "trading-backend-deploy"
New-Item -ItemType Directory -Force $Tmp | Out-Null

# Bash scripts must have LF line endings on the server.
$Updater = Join-Path $Tmp "update_code.sh"
$text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "server\update_code.sh")) -replace "`r`n", "`n"
[IO.File]::WriteAllText($Updater, $text)

$Archive = Join-Path $Tmp "backend.tgz"
tar -czf $Archive -C $Root *.py requirements.txt
if ($LASTEXITCODE -ne 0) { throw "packaging failed" }

$ssh = @("-i", $KeyFile, "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes")
scp @ssh $Archive $Updater "${Server}:"
if ($LASTEXITCODE -ne 0) { throw "upload failed (SSH is only allowed from the admin IP in the security group)" }
ssh @ssh $Server "bash ~/update_code.sh"
if ($LASTEXITCODE -ne 0) { throw "server update failed" }

$health = curl.exe -s "$ApiUrl/health"
Write-Host "Deployed. $ApiUrl/health -> $health"
