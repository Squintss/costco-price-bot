<#
.SYNOPSIS
    Idempotent Google Cloud deployment script for the Costco 30-Day Price Adjustment Bot.
    Scale-to-zero Free-Tier architecture: Cloud Run Job + Cloud Scheduler + Firestore Native +
    Secret Manager + Artifact Registry (2-image cleanup policy) + Cloud Build.

.EXAMPLE
    .\infra\deploy.ps1 -ProjectId "my-gcp-project" -Region "us-west1" -Timezone "America/Los_Angeles"
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,

    [ValidateSet("us-west1", "us-central1")]
    [string]$Region = "us-west1",

    [string]$Timezone = "America/Los_Angeles",

    [ValidateSet("ntfy", "discord", "slack", "email")]
    [string]$AlertChannel = "ntfy",

    [ValidateSet("manual", "gmail")]
    [string]$IntakeMode = "manual",

    [string]$MinRefundThreshold = "5.00",

    [string]$PriceAdjustmentUrl = "https://customerservice.costco.com/app/answers/answer_view/a_id/628",

    [switch]$SkipTestExecution
)

$ErrorActionPreference = "Stop"

$GcloudBin = @(
    (Get-Command "gcloud.cmd" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
    "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    "C:\Program Files (x86)\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd",
    "C:\Program Files\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

function Invoke-Gcloud {
    param([string[]]$ArgsList)
    & $GcloudBin @ArgsList
    if ($LASTEXITCODE -ne 0) {
        throw "gcloud command failed (exit $LASTEXITCODE): gcloud $($ArgsList -join ' ')"
    }
}

$RepoName = "costco-price-bot"
$ImageName = "costco-price-bot"
$JobName = "costco-price-bot"
$SchedulerName = "costco-price-bot-daily"
$RunnerSaName = "costco-bot-runner"
$SchedulerSaName = "costco-bot-scheduler"
$RunnerSaEmail = "$RunnerSaName@$ProjectId.iam.gserviceaccount.com"
$SchedulerSaEmail = "$SchedulerSaName@$ProjectId.iam.gserviceaccount.com"
$NotifySecret = "costco-notify-config"
$GmailSecret = "costco-gmail-token"

Write-Host "=== Costco 30-Day Price Adjustment Bot: GCP Deployment ===" -ForegroundColor Cyan
Write-Host "Project: $ProjectId | Region: $Region | Timezone: $Timezone | Intake: $IntakeMode | Alerts: $AlertChannel"

# 1. Verify gcloud and active project
if (-not $GcloudBin) {
    throw "gcloud.cmd not found. Install Google Cloud SDK with: winget install Google.CloudSDK"
}
Invoke-Gcloud @("config", "set", "project", $ProjectId)

# 2. Enable minimum required Google Cloud APIs
Write-Host "`n[1/8] Enabling required Google Cloud APIs..." -ForegroundColor Yellow
$Apis = @(
    "run.googleapis.com",
    "cloudscheduler.googleapis.com",
    "firestore.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com"
)
if ($IntakeMode -eq "gmail") {
    $Apis += "gmail.googleapis.com"
}
Invoke-Gcloud (@("services", "enable", "--project=$ProjectId") + $Apis)

# 3. Ensure Firestore (Native mode, default database) exists
Write-Host "`n[2/8] Ensuring Cloud Firestore Native (default) database exists..." -ForegroundColor Yellow
& $GcloudBin firestore databases describe --database="(default)" --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @(
        "firestore", "databases", "create",
        "--database=(default)",
        "--location=$Region",
        "--type=firestore-native",
        "--project=$ProjectId"
    )
} else {
    Write-Host "Firestore (default) database already exists."
}

# 4. Ensure Artifact Registry repo exists & apply 2-image cleanup policy (stay under 0.5 GB free tier)
Write-Host "`n[3/8] Configuring Artifact Registry & 2-image cleanup policy..." -ForegroundColor Yellow
& $GcloudBin artifacts repositories describe $RepoName --location="$Region" --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @(
        "artifacts", "repositories", "create", $RepoName,
        "--repository-format=docker",
        "--location=$Region",
        "--description=Costco 30-Day Price Adjustment Bot container images",
        "--project=$ProjectId"
    )
}
Invoke-Gcloud @(
    "artifacts", "repositories", "set-cleanup-policies", $RepoName,
    "--location=$Region",
    "--policy=infra/ar-cleanup-policy.json",
    "--no-dry-run",
    "--project=$ProjectId"
)

# 5. Create least-privilege Service Accounts
Write-Host "`n[4/8] Creating least-privilege service accounts..." -ForegroundColor Yellow
& $GcloudBin iam service-accounts describe $RunnerSaEmail --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @(
        "iam", "service-accounts", "create", $RunnerSaName,
        "--display-name=Costco Bot Cloud Run Runner",
        "--project=$ProjectId"
    )
}
& $GcloudBin iam service-accounts describe $SchedulerSaEmail --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @(
        "iam", "service-accounts", "create", $SchedulerSaName,
        "--display-name=Costco Bot Cloud Scheduler Invoker",
        "--project=$ProjectId"
    )
}

# Grant Runner SA ONLY Firestore access + per-secret Secret Manager access
Invoke-Gcloud @(
    "projects", "add-iam-policy-binding", $ProjectId,
    "--member=serviceAccount:$RunnerSaEmail",
    "--role=roles/datastore.user",
    "--condition=None"
)

# Verify notification secret exists before binding IAM
Write-Host "`n[5/8] Checking Secret Manager secrets..." -ForegroundColor Yellow
& $GcloudBin secrets describe $NotifySecret --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Secret '$NotifySecret' does not exist yet. Create it first (never hardcode secrets). See README.md for exact command."
}
Invoke-Gcloud @(
    "secrets", "add-iam-policy-binding", $NotifySecret,
    "--member=serviceAccount:$RunnerSaEmail",
    "--role=roles/secretmanager.secretAccessor",
    "--project=$ProjectId"
)

if ($IntakeMode -eq "gmail") {
    & $GcloudBin secrets describe $GmailSecret --project="$ProjectId" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Secret '$GmailSecret' does not exist yet. Run 'costco-bot auth-burner-gmail' and upload token to Secret Manager first."
    }
    Invoke-Gcloud @(
        "secrets", "add-iam-policy-binding", $GmailSecret,
        "--member=serviceAccount:$RunnerSaEmail",
        "--role=roles/secretmanager.secretAccessor",
        "--project=$ProjectId"
    )
}

# 6. Build slim container image remotely with Cloud Build (no local Docker required)
Write-Host "`n[6/8] Building container image via Cloud Build..." -ForegroundColor Yellow
$Tag = (Get-Date -Format "yyyyMMdd-HHmmss")
$InstallGmail = if ($IntakeMode -eq "gmail") { "true" } else { "false" }
$Subs = "_REGION=$Region,_REPO_NAME=$RepoName,_IMAGE_NAME=$ImageName,_IMAGE_TAG=$Tag,_INSTALL_GMAIL=$InstallGmail"
Invoke-Gcloud @(
    "builds", "submit",
    "--config=cloudbuild.yaml",
    "--substitutions=$Subs",
    "--project=$ProjectId",
    "."
)

$ImageUri = "$Region-docker.pkg.dev/$ProjectId/$RepoName/$ImageName`:$Tag"

# 7. Deploy Cloud Run Job (scale-to-zero, 1 vCPU, 512Mi RAM, max-retries=0)
Write-Host "`n[7/8] Deploying Cloud Run Job '$JobName'..." -ForegroundColor Yellow
$EnvVars = @(
    "COSTCO_BOT_STORAGE_BACKEND=firestore",
    "COSTCO_BOT_GCP_PROJECT_ID=$ProjectId",
    "COSTCO_BOT_GCP_REGION=$Region",
    "COSTCO_BOT_TIMEZONE=$Timezone",
    "COSTCO_BOT_INTAKE_MODE=$IntakeMode",
    "COSTCO_BOT_ALERT_CHANNEL=$AlertChannel",
    "COSTCO_BOT_NOTIFY_SECRET_NAME=$NotifySecret",
    "COSTCO_BOT_GMAIL_SECRET_NAME=$GmailSecret",
    "COSTCO_BOT_MIN_REFUND_THRESHOLD=$MinRefundThreshold",
    "COSTCO_BOT_COSTCO_PRICE_ADJUSTMENT_URL=$PriceAdjustmentUrl"
) -join ","

Invoke-Gcloud @(
    "run", "jobs", "deploy", $JobName,
    "--image=$ImageUri",
    "--region=$Region",
    "--service-account=$RunnerSaEmail",
    "--cpu=1",
    "--memory=512Mi",
    "--max-retries=0",
    "--task-timeout=10m",
    "--set-env-vars=$EnvVars",
    "--project=$ProjectId"
)

# Grant Scheduler SA ONLY roles/run.invoker on THIS single Cloud Run Job
Invoke-Gcloud @(
    "run", "jobs", "add-iam-policy-binding", $JobName,
    "--region=$Region",
    "--member=serviceAccount:$SchedulerSaEmail",
    "--role=roles/run.invoker",
    "--project=$ProjectId"
)

# 8. Create or update daily 8:00 AM Cloud Scheduler trigger
Write-Host "`n[8/8] Configuring Cloud Scheduler (daily 8:00 AM $Timezone)..." -ForegroundColor Yellow
$JobRunUri = "https://run.googleapis.com/v2/projects/$ProjectId/locations/$Region/jobs/$JobName`:run"
& $GcloudBin scheduler jobs describe $SchedulerName --location="$Region" --project="$ProjectId" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @(
        "scheduler", "jobs", "create", "http", $SchedulerName,
        "--location=$Region",
        "--schedule=0 8 * * *",
        "--time-zone=$Timezone",
        "--uri=$JobRunUri",
        "--http-method=POST",
        "--oauth-service-account-email=$SchedulerSaEmail",
        "--project=$ProjectId"
    )
} else {
    Invoke-Gcloud @(
        "scheduler", "jobs", "update", "http", $SchedulerName,
        "--location=$Region",
        "--schedule=0 8 * * *",
        "--time-zone=$Timezone",
        "--uri=$JobRunUri",
        "--http-method=POST",
        "--oauth-service-account-email=$SchedulerSaEmail",
        "--project=$ProjectId"
    )
}

if (-not $SkipTestExecution) {
    Write-Host "`nTriggering one manual Cloud Run Job test execution..." -ForegroundColor Cyan
    Invoke-Gcloud @(
        "run", "jobs", "execute", $JobName,
        "--region=$Region",
        "--wait",
        "--project=$ProjectId"
    )
}

Write-Host "`nDeployment complete! Your bot runs automatically every morning at 8:00 AM ($Timezone)." -ForegroundColor Green
