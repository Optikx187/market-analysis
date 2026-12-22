$ErrorActionPreference = "Stop"
$SourceRoot = (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
$TempRoot = Join-Path ([IO.Path]::GetTempPath()) "manage-ps-$([Guid]::NewGuid())"
$BinDir = Join-Path $TempRoot "bin"
$CommandLog = Join-Path $TempRoot "commands.log"
$Commands = @(
    "install", "start", "stop", "restart", "status", "logs",
    "backup", "verify-backup", "restore", "migrate", "migration-status",
    "import-postgresql", "postgres-backup", "postgres-restore-drill",
    "postgres-status", "postgres-maintain", "postgres-retention",
    "upgrade", "verify"
)

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) {
        throw $Message
    }
}

function Invoke-Manage([string[]]$Arguments) {
    $output = & pwsh -NoLogo -NoProfile -File (Join-Path $TempRoot "manage.ps1") @Arguments 2>&1
    return @{
        ExitCode = $LASTEXITCODE
        Output = ($output -join "`n")
    }
}

try {
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
    Copy-Item (Join-Path $SourceRoot "manage.ps1") $TempRoot
    Copy-Item (Join-Path $SourceRoot ".env.example") $TempRoot
    Copy-Item (Join-Path $SourceRoot "docker-compose.yml") $TempRoot
    New-Item -ItemType Directory -Path (Join-Path $TempRoot "scripts") | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $TempRoot "deploy") | Out-Null
    Copy-Item `
        (Join-Path $SourceRoot "deploy/compose.postgresql.yml") `
        (Join-Path $TempRoot "deploy/compose.postgresql.yml")
    Copy-Item `
        (Join-Path $SourceRoot "scripts/backup_manifest.py") `
        (Join-Path $TempRoot "scripts/backup_manifest.py")

    @'
#!/bin/sh
printf '%s\n' "$*" >> "$MOCK_LOG"
if [ "$1" = "compose" ]; then
  printf 'compose-project=%s\n' "${COMPOSE_PROJECT_NAME:-default}" >> "$MOCK_LOG"
fi
if [ "$1" = "compose" ] && [ "$2" = "ps" ] && [ "$3" = "--services" ]; then
  printf 'data-ingestion\nportfolio-engine\n'
fi
if [ "$1" = "compose" ] && [ "$2" = "ps" ] && [ "$3" = "-aq" ]; then
  printf '%s-container\n' "$4"
fi
if [ "$1" = "compose" ] && [ "$2" = "run" ] && [ "$3" = "-d" ]; then
  printf 'transient-volume-container\n'
fi
if [ "$1" = "inspect" ]; then
  if [ "${MOCK_MISSING_NOTIFICATION_MOUNT:-0}" = "1" ] &&
     [ "$2" = "notification-gateway-container" ]; then
    exit 0
  fi
  if [ "$2" = "transient-volume-container" ]; then
    printf 'notification-gateway-volume\n'
    exit 0
  fi
  printf '%s\n' "${2%-container}-volume"
fi
if [ "$1" = "run" ] && [ "${MOCK_ARCHIVE_FAIL:-0}" = "1" ] &&
   printf '%s\n' "$*" | grep -q 'quant-engine-db.tgz'; then
  exit 1
fi
if [ "$1" = "run" ] && printf '%s\n' "$*" | grep -q '/tool.py create'; then
  printf '%s\n' '{"format_version":1,"volumes":[]}'
  exit 0
fi
if [ "$1" = "run" ] && [ "$2" = "--rm" ] && [ "$3" = "python:3.12-slim" ]; then
  cat <<'EOF'
CREDENTIAL_ENCRYPTION_KEYS=mock-fernet-secret
INTERNAL_SERVICE_TOKEN=mock-internal-secret
EDGE_INTERNAL_TOKEN=mock-edge-secret
DATA_INGESTION_INTERNAL_TOKEN=mock-data-secret
QUANT_ENGINE_INTERNAL_TOKEN=mock-quant-secret
PORTFOLIO_ENGINE_INTERNAL_TOKEN=mock-portfolio-secret
NOTIFICATION_GATEWAY_INTERNAL_TOKEN=mock-notification-secret
SETTINGS_OPERATOR_TOKEN=mock-settings-secret
JWT_SECRET=mock-jwt-secret
LIVE_OPERATOR_TOKEN=mock-live-secret
EOF
fi
backup_dir=""
previous=""
for argument in "$@"; do
  if [ "$previous" = "--volume" ] && printf '%s\n' "$argument" | grep -q ':/backup$'; then
    backup_dir="${argument%:/backup}"
  fi
  previous="$argument"
done
eval "last_argument=\${$#}"
if [ -n "$backup_dir" ] && printf '%s\n' "$*" | grep -q "tarfile.open('/backup/'"; then
  : > "$backup_dir/$last_argument"
fi
exit 0
'@ | Set-Content -Path (Join-Path $BinDir "docker") -Encoding utf8NoBOM

    @'
#!/bin/sh
printf 'git %s\n' "$*" >> "$MOCK_LOG"
exit 0
'@ | Set-Content -Path (Join-Path $BinDir "git") -Encoding utf8NoBOM

    & chmod +x (Join-Path $BinDir "docker") (Join-Path $BinDir "git")
    if ($LASTEXITCODE -ne 0) { throw "Unable to create test executables." }
    $env:PATH = "$BinDir$([IO.Path]::PathSeparator)$($env:PATH)"
    $env:MOCK_LOG = $CommandLog

    foreach ($command in $Commands) {
        $result = Invoke-Manage @($command, "--help")
        Assert-True ($result.ExitCode -eq 0) "$command --help failed: $($result.Output)"
        Assert-True ($result.Output.Contains("Usage:")) "$command --help omitted usage."
    }

    $install = Invoke-Manage @(
        "install",
        "--base-url", "https://market.lab.example",
        "--bind-address", "192.0.2.10",
        "--enable-auth"
    )
    Assert-True ($install.ExitCode -eq 0) "PowerShell install failed: $($install.Output)"
    Assert-True (-not $install.Output.Contains("mock-fernet-secret")) "Secret was printed."
    $envContents = Get-Content (Join-Path $TempRoot ".env") -Raw
    Assert-True ($envContents.Contains("PUBLIC_BASE_URL=https://market.lab.example")) "Base URL was not stored."
    Assert-True ($envContents.Contains("ALLOWED_ORIGINS=https://market.lab.example")) "Allowed origin was not stored."
    Assert-True ($envContents.Contains("HOST_BIND_ADDRESS=192.0.2.10")) "Bind address was not stored."
    Assert-True ($envContents.Contains("AUTH_ENABLED=true")) "Authentication was not enabled."
    Assert-True ($envContents.Contains("CREDENTIAL_ENCRYPTION_KEYS=mock-fernet-secret")) "Secret was not generated."
    Assert-True ($envContents.Contains("EDGE_INTERNAL_TOKEN=mock-edge-secret")) "Edge secret was not generated."
    Assert-True ($envContents.Contains("DATA_INGESTION_INTERNAL_TOKEN=mock-data-secret")) "Data secret was not generated."
    Assert-True ($envContents.Contains("QUANT_ENGINE_INTERNAL_TOKEN=mock-quant-secret")) "Quant secret was not generated."
    Assert-True ($envContents.Contains("PORTFOLIO_ENGINE_INTERNAL_TOKEN=mock-portfolio-secret")) "Portfolio secret was not generated."
    Assert-True ($envContents.Contains("NOTIFICATION_GATEWAY_INTERNAL_TOKEN=mock-notification-secret")) "Notification secret was not generated."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True ($commandLogContents.Contains("compose build")) "Install did not build Compose."
    Assert-True (
        $commandLogContents.Contains(
            "compose run --rm --no-deps data-ingestion alembic upgrade head"
        )
    ) "Install did not migrate data-ingestion."
    Assert-True ($commandLogContents.Contains("compose up -d")) "Install did not start Compose."

    $backupDir = Join-Path $TempRoot "backup"
    $backup = Invoke-Manage @("backup", $backupDir)
    Assert-True ($backup.ExitCode -eq 0) "PowerShell backup failed: $($backup.Output)"
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains("compose stop data-ingestion portfolio-engine")
    ) "Backup did not stop exactly the running services."
    Assert-True (
        $commandLogContents.Contains("compose start data-ingestion portfolio-engine")
    ) "Backup did not restart exactly the running services."
    Assert-True (
        Test-Path (Join-Path $backupDir "manifest.json") -PathType Leaf
    ) "Backup manifest was not created."
    Assert-True (
        $backup.Output.Contains("Encryption keys are not included")
    ) "Backup omitted the encryption-key recovery warning."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $env:MOCK_MISSING_NOTIFICATION_MOUNT = "1"
    $staleContainerBackup = Invoke-Manage @(
        "backup", (Join-Path $TempRoot "stale-container-backup")
    )
    Remove-Item Env:MOCK_MISSING_NOTIFICATION_MOUNT
    Assert-True (
        $staleContainerBackup.ExitCode -eq 0
    ) "Backup failed for a newly configured volume."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains(
            "compose run -d --no-deps --entrypoint sleep notification-gateway 300"
        )
    ) "Backup did not resolve the new volume from current Compose config."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $env:MOCK_ARCHIVE_FAIL = "1"
    $failedBackup = Invoke-Manage @("backup", (Join-Path $TempRoot "failed-backup"))
    Remove-Item Env:MOCK_ARCHIVE_FAIL
    Assert-True ($failedBackup.ExitCode -ne 0) "Failed backup unexpectedly succeeded."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains("compose start data-ingestion portfolio-engine")
    ) "Failed backup did not restart the previously running services."

    $isolatedBackupDir = Join-Path $TempRoot "isolated-backup"
    New-Item -ItemType Directory -Path $isolatedBackupDir | Out-Null
    foreach ($file in @(
        "data-ingestion-db.tgz",
        "quant-engine-db.tgz",
        "portfolio-db.tgz",
        "notification-gateway-db.tgz",
        "manifest.json"
    )) {
        New-Item -ItemType File -Path (Join-Path $isolatedBackupDir $file) | Out-Null
    }
    $isolatedRestore = Invoke-Manage @(
        "restore",
        $isolatedBackupDir,
        "--project-name", "restore-check",
        "--no-start"
    )
    Assert-True (
        $isolatedRestore.ExitCode -eq 0
    ) "Isolated restore failed: $($isolatedRestore.Output)"
    Assert-True (
        $isolatedRestore.Output.Contains("isolated Compose project 'restore-check'")
    ) "Isolated restore did not identify its target project."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains("compose-project=restore-check")
    ) "Isolated restore did not use its requested Compose project."

    $legacyBackupDir = Join-Path $TempRoot "legacy-backup"
    New-Item -ItemType Directory -Path $legacyBackupDir | Out-Null
    foreach ($file in @(
        "data-ingestion-db.tgz",
        "quant-engine-db.tgz",
        "portfolio-db.tgz"
    )) {
        New-Item -ItemType File -Path (Join-Path $legacyBackupDir $file) | Out-Null
    }
    $legacyRefused = Invoke-Manage @("restore", $legacyBackupDir, "--no-start")
    Assert-True (
        $legacyRefused.ExitCode -ne 0
    ) "Restore accepted a legacy backup without explicit override."
    $legacyAllowed = Invoke-Manage @(
        "restore", $legacyBackupDir, "--no-start", "--allow-legacy"
    )
    Assert-True (
        $legacyAllowed.ExitCode -eq 0
    ) "Restore rejected the explicit legacy-backup override."
    Assert-True (
        $legacyAllowed.Output.Contains("legacy backup")
    ) "Legacy restore omitted its reconciliation warning."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains(
            "compose build notification-gateway"
        )
    ) "Legacy restore did not build the notification migration image."
    Assert-True (
        $commandLogContents.Contains(
            "compose run --rm --no-deps notification-gateway alembic upgrade head"
        )
    ) "Legacy restore did not initialize notification storage."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $migrationBackup = Join-Path $TempRoot "migration-backup"
    $migration = Invoke-Manage @(
        "migrate", "--backup-dir", $migrationBackup
    )
    Assert-True (
        $migration.ExitCode -eq 0
    ) "Database migration failed: $($migration.Output)"
    $commandLogContents = Get-Content $CommandLog -Raw
    $verifyPosition = $commandLogContents.IndexOf("/tool.py verify")
    $migrationPosition = $commandLogContents.IndexOf(
        "compose run --rm --no-deps data-ingestion alembic upgrade head"
    )
    Assert-True (
        $verifyPosition -ge 0 -and $verifyPosition -lt $migrationPosition
    ) "Database migration did not verify its backup first."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $migrationStatus = Invoke-Manage @("migration-status")
    Assert-True (
        $migrationStatus.ExitCode -eq 0
    ) "Migration status failed: $($migrationStatus.Output)"
    $commandLogContents = Get-Content $CommandLog -Raw
    foreach ($service in @(
        "data-ingestion",
        "quant-engine",
        "portfolio-engine"
    )) {
        Assert-True (
            $commandLogContents.Contains(
                "compose run --rm --no-deps $service alembic current --check-heads"
            )
        ) "Migration status omitted $service."
    }

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $importReport = Join-Path $TempRoot "import-report"
    $postgresImport = Invoke-Manage @(
        "import-postgresql",
        "--report-dir", $importReport,
        "--accept-deferred", "market.price_alerts"
    )
    Assert-True (
        $postgresImport.ExitCode -eq 0
    ) "PostgreSQL import dry run failed: $($postgresImport.Output)"
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains("migration-runner")
    ) "PostgreSQL import did not run the migration container."
    Assert-True (
        $commandLogContents.Contains("--dry-run")
    ) "PostgreSQL import did not default to dry-run mode."
    Assert-True (
        $commandLogContents.Contains(
            "--notification-sqlite /sources/notifications/notifications.db"
        )
    ) "PostgreSQL import used the wrong notification database path."
    Assert-True (
        -not $commandLogContents.Contains("--apply")
    ) "PostgreSQL import dry run unexpectedly applied writes."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $postgresRetention = Invoke-Manage @(
        "postgres-retention",
        "--as-of", "2030-01-01T00:00:00+00:00"
    )
    Assert-True (
        $postgresRetention.ExitCode -eq 0
    ) "PostgreSQL retention dry run failed: $($postgresRetention.Output)"
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains(
            "postgresql-operations retention --as-of 2030-01-01T00:00:00+00:00"
        )
    ) "PostgreSQL retention did not invoke the operations container."
    Assert-True (
        -not $commandLogContents.Contains("--apply")
    ) "PostgreSQL retention unexpectedly applied writes."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $env:MOCK_ARCHIVE_FAIL = "1"
    $blockedUpgrade = Invoke-Manage @("upgrade")
    Assert-True ($blockedUpgrade.ExitCode -ne 0) "Upgrade ignored a failed backup."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        -not $commandLogContents.Contains("git pull --ff-only")
    ) "Upgrade pulled code after a failed backup."

    Set-Content -Path $CommandLog -Value "" -Encoding utf8NoBOM
    $envPath = Join-Path $TempRoot ".env"
    $legacyEnv = (Get-Content $envPath) |
        Where-Object { -not $_.Contains("INTERNAL_TOKEN=") }
    Set-Content -Path $envPath -Value $legacyEnv -Encoding utf8NoBOM
    $overriddenUpgrade = Invoke-Manage @("upgrade", "--allow-backup-failure")
    Remove-Item Env:MOCK_ARCHIVE_FAIL
    Assert-True (
        $overriddenUpgrade.ExitCode -eq 0
    ) "Explicit backup-failure override did not continue the upgrade."
    $commandLogContents = Get-Content $CommandLog -Raw
    Assert-True (
        $commandLogContents.Contains("git pull --ff-only")
    ) "Explicit override did not continue to the Git update."
    $upgradedEnv = Get-Content $envPath -Raw
    Assert-True (
        $upgradedEnv.Contains("EDGE_INTERNAL_TOKEN=mock-edge-secret")
    ) "Upgrade did not add the edge service token."
    Assert-True (
        $upgradedEnv.Contains(
            "NOTIFICATION_GATEWAY_INTERNAL_TOKEN=mock-notification-secret"
        )
    ) "Upgrade did not add the notification service token."

    Write-Output "PowerShell management tests passed"
}
finally {
    Remove-Item $TempRoot -Recurse -Force -ErrorAction SilentlyContinue
}
