param(
    [string]$Repository = "https://github.com/mailsvb2-bot/metrotherapy-bot-telegram",
    [ValidateSet("10", "11")]
    [string]$WindowsVersion = "11",
    [string]$RunnerToken = "",
    [string]$RunnerName = "",
    [string]$RunnerAccount = "",
    [string]$RunnerPassword = "",
    [string]$LiveHome = "C:\\metrotherapy-e2e"
)

$ErrorActionPreference = "Stop"

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Run this script from an elevated PowerShell window."
    }
}

function Assert-Winget {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is required. Update/install Microsoft App Installer first."
    }
}

function Install-WingetPackage([string]$Id) {
    $existing = winget list --id $Id -e --source winget 2>$null
    if ($LASTEXITCODE -eq 0 -and ($existing -join [Environment]::NewLine) -match [regex]::Escape($Id)) {
        Write-Host "already installed: $Id"
        return
    }
    & winget install --id $Id -e --source winget --silent --disable-interactivity --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { throw "winget install failed: $Id" }
}

function Protect-LiveHome([string]$PathValue, [string]$Account) {
    if (-not $Account) { return }
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $inherit = "ContainerInherit,ObjectInherit"
    $identities = @(
        [Security.Principal.NTAccount]::new($Account),
        [Security.Principal.SecurityIdentifier]::new("S-1-5-18"),
        [Security.Principal.SecurityIdentifier]::new("S-1-5-32-544")
    )
    foreach ($identity in $identities) {
        $rule = New-Object Security.AccessControl.FileSystemAccessRule(
            $identity,
            "FullControl",
            $inherit,
            "None",
            "Allow"
        )
        $acl.AddAccessRule($rule)
    }
    Set-Acl -Path $PathValue -AclObject $acl
}

Assert-Administrator
Assert-Winget

$os = Get-CimInstance Win32_OperatingSystem
$arch = $env:PROCESSOR_ARCHITECTURE
$expectedCaption = "Windows $WindowsVersion"
if ($os.Caption -notmatch [regex]::Escape($expectedCaption)) {
    throw "$expectedCaption x64 is required; detected: $($os.Caption)"
}
if ($arch -notin @("AMD64", "x86_64")) {
    throw "x64 Windows is required; detected architecture: $arch"
}

if (-not $RunnerName) {
    $RunnerName = "metrotherapy-win$WindowsVersion-live"
}
$runnerLabel = "metrotherapy-win$WindowsVersion-live"
$versionLabel = "windows$WindowsVersion-x64"

New-Item -ItemType Directory -Force -Path $LiveHome | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $LiveHome "profiles") | Out-Null

Install-WingetPackage "Git.Git"
Install-WingetPackage "Python.Python.3.12"
Install-WingetPackage "OpenJS.NodeJS.LTS"
Install-WingetPackage "Telegram.TelegramDesktop"

$edgeCandidates = @(
    "$env:ProgramFiles(x86)\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
)
$edge = $edgeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $edge) { throw "Microsoft Edge is required for the real-client web E2E lane." }

$links = @{
    "Telegram Web.lnk" = "https://web.telegram.org/k/"
    "VK Messenger.lnk" = "https://vk.com/im"
    "MAX Web.lnk" = "https://web.max.ru"
}
$desktop = [Environment]::GetFolderPath("CommonDesktopDirectory")
$ws = New-Object -ComObject WScript.Shell
foreach ($entry in $links.GetEnumerator()) {
    $shortcut = $ws.CreateShortcut((Join-Path $desktop $entry.Key))
    $shortcut.TargetPath = $edge
    $shortcut.Arguments = "--app=$($entry.Value)"
    $shortcut.Save()
}

Protect-LiveHome -PathValue $LiveHome -Account $RunnerAccount

$runnerDir = "C:\\actions-runner"
$configured = Test-Path (Join-Path $runnerDir ".runner")
if ($configured) {
    $services = Get-Service "actions.runner.*" -ErrorAction SilentlyContinue
    if ($services) { $services | Start-Service }
    Write-Host "WINDOWS_LIVE_E2E_MACHINE_READY os=windows$WindowsVersion runner_registered=1 existing=1 label=$runnerLabel live_home=$LiveHome"
    exit 0
}

if (-not $RunnerToken) {
    Write-Host "WINDOWS_LIVE_E2E_MACHINE_READY os=windows$WindowsVersion runner_registered=0 label=$runnerLabel"
    Write-Host "Obtain a one-hour runner registration token in GitHub Settings > Actions > Runners, then rerun with -RunnerToken."
    exit 0
}
if (-not $RunnerAccount -or -not $RunnerPassword) {
    throw "RunnerAccount and RunnerPassword are required so the runner service and persistent messenger profiles use the same Windows account."
}

Protect-LiveHome -PathValue $LiveHome -Account $RunnerAccount

$oldServices = Get-Service "actions.runner.*" -ErrorAction SilentlyContinue
if ($oldServices) { $oldServices | Stop-Service -Force }
New-Item -ItemType Directory -Force -Path $runnerDir | Out-Null
Get-ChildItem $runnerDir -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

$headers = @{ "User-Agent" = "Metrotherapy-Windows-Live-E2E" }
$release = Invoke-RestMethod -Headers $headers -Uri "https://api.github.com/repos/actions/runner/releases/latest"
$asset = $release.assets | Where-Object { $_.name -match "^actions-runner-win-x64-.*\.zip$" } | Select-Object -First 1
if (-not $asset) { throw "Could not resolve the current GitHub Actions Windows x64 runner asset." }
$zip = Join-Path $env:TEMP $asset.name
Invoke-WebRequest -Headers $headers -Uri $asset.browser_download_url -OutFile $zip

try {
    Expand-Archive -Path $zip -DestinationPath $runnerDir -Force
} finally {
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
}

Push-Location $runnerDir
try {
    $configArgs = @(
        "--unattended",
        "--replace",
        "--url", $Repository,
        "--token", $RunnerToken,
        "--name", $RunnerName,
        "--labels", "metrotherapy-live-e2e,$runnerLabel,$versionLabel",
        "--work", "_work",
        "--runasservice",
        "--windowslogonaccount", $RunnerAccount,
        "--windowslogonpassword", $RunnerPassword
    )
    & .\config.cmd @configArgs
    if ($LASTEXITCODE -ne 0) { throw "GitHub runner registration failed." }
} finally {
    Pop-Location
}

Get-Service "actions.runner.*" | Start-Service
Write-Host "WINDOWS_LIVE_E2E_MACHINE_READY os=windows$WindowsVersion runner_registered=1 existing=0 label=$runnerLabel live_home=$LiveHome"
Write-Host "Next: sign in once as $RunnerAccount and run npm --prefix tools/live-e2e install, then npm --prefix tools/live-e2e run seed."
