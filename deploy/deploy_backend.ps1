# Manually push the current backend code to the AWS server and restart it.
# Normally not needed: every push to main deploys via GitHub Actions
# (.github/workflows/deploy.yml). Use this for a deploy from your PC.
#   powershell -File deploy\deploy_backend.ps1
# Needs the AWS CLI with profile "trading-mumbai" (account 641127253711).
# Ships only *.py + requirements.txt (+ the update script). Server-side state
# (trading_data/, nginx/HTTPS config, admin token, CORS list) is never touched.
$ErrorActionPreference = "Stop"

$env:AWS_PROFILE = "trading-mumbai"
$env:AWS_REGION  = "ap-south-1"
$env:AWS_PAGER   = ""
$InstanceId = "i-00c96266f50cb8f7e"
$Bucket     = "trading-backend-deploy-641127253711-aps1"
$ApiUrl     = "https://15-206-50-15.sslip.io"

$Root = Split-Path $PSScriptRoot -Parent
$Tmp  = Join-Path $env:TEMP "trading-backend-deploy"
Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force (Join-Path $Tmp "deploy\server") | Out-Null

Copy-Item (Join-Path $Root "*.py"), (Join-Path $Root "requirements.txt") $Tmp
# Bash scripts must have LF line endings on the server.
$text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "server\update_code.sh")) -replace "`r`n", "`n"
[IO.File]::WriteAllText((Join-Path $Tmp "deploy\server\update_code.sh"), $text)

$Archive = Join-Path $env:TEMP "trading-backend.tgz"
tar --force-local -czf $Archive -C $Tmp .
if ($LASTEXITCODE -ne 0) { throw "packaging failed" }

$Key = "releases/manual-$(Get-Date -Format yyyyMMddHHmmss).tgz"
aws s3 cp $Archive "s3://$Bucket/$Key" --only-show-errors
if ($LASTEXITCODE -ne 0) { throw "upload failed" }
$Url = aws s3 presign "s3://$Bucket/$Key" --expires-in 900

$params = @{ commands = @(
    "set -eu",
    "curl -fsSL -o /home/ubuntu/backend.tgz `"$Url`"",
    "chown ubuntu:ubuntu /home/ubuntu/backend.tgz",
    "sudo -u ubuntu -H bash -c `"tar -xzf ~/backend.tgz -C ~/app ./deploy/server/update_code.sh && bash ~/app/deploy/server/update_code.sh`""
); executionTimeout = @("900") } | ConvertTo-Json -Compress
$ParamFile = Join-Path $env:TEMP "trading-ssm-params.json"
[IO.File]::WriteAllText($ParamFile, $params)

$CmdId = aws ssm send-command --instance-ids $InstanceId --document-name AWS-RunShellScript `
    --comment "manual deploy" --parameters "file://$ParamFile" --query Command.CommandId --output text
if ($LASTEXITCODE -ne 0) { throw "send-command failed" }
Write-Host "SSM command $CmdId - waiting..."
do {
    Start-Sleep 10
    $status = aws ssm get-command-invocation --command-id $CmdId --instance-id $InstanceId --query Status --output text 2>$null
} while ($status -in @("Pending", "InProgress", "Delayed", $null, ""))
aws ssm get-command-invocation --command-id $CmdId --instance-id $InstanceId --query StandardOutputContent --output text
if ($status -ne "Success") { throw "server update failed: $status" }

$health = curl.exe -s "$ApiUrl/health"
Write-Host "Deployed. $ApiUrl/health -> $health"
