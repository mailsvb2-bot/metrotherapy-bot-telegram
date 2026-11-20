param(
    [string]$DeviceUdid = "",
    [string]$LiveHome = "$env:USERPROFILE\metrotherapy-mobile-e2e"
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$AppiumVersion = "3.7.0"
$UiAutomator2ModernVersion = "8.7.0"
$PythonInstallerVersion = "3.12.10"
$AndroidCommandToolsFile = "commandlinetools-win-15859902_latest.zip"
$AndroidCommandToolsSha256 = "90ae805d20434428bffcb699c290860f19bb5f66a67e6b330067e3de801fb04a"

function Add-CurrentPath([string]$PathValue) {
    if (-not $PathValue) { return }
    $parts = @($env:Path -split ";" | Where-Object { $_ })
    if ($parts -notcontains $PathValue) {
        $env:Path = "$PathValue;$env:Path"
    }
}

function Add-UserPath([string]$PathValue) {
    if (-not $PathValue) { return }
    $existing = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @($existing -split ";" | Where-Object { $_ })
    if ($parts -notcontains $PathValue) {
        $parts += $PathValue
        [Environment]::SetEnvironmentVariable("Path", ($parts -join ";"), "User")
    }
}

function Set-UserEnv([string]$Name, [string]$Value) {
    Set-Item -Path "Env:$Name" -Value $Value
    [Environment]::SetEnvironmentVariable($Name, $Value, "User")
}

function Invoke-Checked([string]$FilePath, [string[]]$Arguments) {
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "command failed: $FilePath $($Arguments -join ' ') exit=$LASTEXITCODE"
    }
}

function Assert-Sha256([string]$Path, [string]$Expected) {
    $actual = (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToLowerInvariant()
    if ($actual -ne $Expected.ToLowerInvariant()) {
        throw "SHA-256 mismatch for $Path expected=$Expected actual=$actual"
    }
}

function Install-PlatformTools([string]$AndroidRoot) {
    $adb = Join-Path $AndroidRoot "platform-tools\adb.exe"
    if (Test-Path $adb) { return $adb }

    $zip = Join-Path $env:TEMP "platform-tools-latest-windows.zip"
    $url = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
    Write-Host "Downloading Android Platform Tools from Google..."
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip
    New-Item -ItemType Directory -Force -Path $AndroidRoot | Out-Null
    Expand-Archive -Path $zip -DestinationPath $AndroidRoot -Force
    Remove-Item $zip -Force -ErrorAction SilentlyContinue

    if (-not (Test-Path $adb)) {
        throw "adb.exe was not installed at $adb"
    }
    return $adb
}

function Select-PhysicalDevice([string]$Adb, [string]$RequestedUdid) {
    $lines = @(& $Adb devices -l)
    $unauthorized = @($lines | Where-Object { $_ -match "\sunauthorized(\s|$)" })
    if ($unauthorized.Count -gt 0) {
        throw "Android device is visible but unauthorized. Unlock the phone and accept 'Allow USB debugging'."
    }

    $online = @()
    foreach ($line in $lines) {
        if ($line -match "^([^\s]+)\s+device(\s|$)") {
            $serial = $Matches[1]
            if (-not $serial.StartsWith("emulator-")) {
                $online += $serial
            }
        }
    }

    if ($RequestedUdid) {
        if ($online -notcontains $RequestedUdid) {
            throw "Requested physical Android device is not online in adb: $RequestedUdid"
        }
        return $RequestedUdid
    }

    if ($online.Count -eq 0) {
        throw "No authorized physical Android device found in adb."
    }
    if ($online.Count -gt 1) {
        throw "More than one physical Android device is connected. Rerun with -DeviceUdid <serial>."
    }
    return $online[0]
}

function Install-Node22([string]$ToolchainRoot) {
    $nodeRoot = Join-Path $ToolchainRoot "node"
    $nodeExe = Join-Path $nodeRoot "node.exe"
    $npmCmd = Join-Path $nodeRoot "npm.cmd"

    if ((Test-Path $nodeExe) -and (Test-Path $npmCmd)) {
        return @{ Node = $nodeExe; Npm = $npmCmd; Root = $nodeRoot }
    }

    Write-Host "Resolving latest Node.js 22 x64 release..."
    $index = Invoke-RestMethod -Uri "https://nodejs.org/dist/index.json"
    $release = $index |
        Where-Object { $_.version -match "^v22\." -and $_.files -contains "win-x64-zip" } |
        Sort-Object { [Version]($_.version.TrimStart("v")) } -Descending |
        Select-Object -First 1
    if (-not $release) { throw "Could not resolve a Node.js 22 Windows x64 release." }

    $version = $release.version
    $name = "node-$version-win-x64.zip"
    $base = "https://nodejs.org/dist/$version"
    $zip = Join-Path $env:TEMP $name
    $sums = Invoke-WebRequest -UseBasicParsing -Uri "$base/SHASUMS256.txt"
    $line = @($sums.Content -split "\r?\n" | Where-Object { $_ -match [regex]::Escape($name) }) | Select-Object -First 1
    if (-not $line) { throw "Node.js checksum entry missing for $name" }
    $expected = ($line.Trim() -split "\s+")[0]

    Write-Host "Downloading Node.js $version..."
    Invoke-WebRequest -UseBasicParsing -Uri "$base/$name" -OutFile $zip
    Assert-Sha256 -Path $zip -Expected $expected

    $stage = Join-Path $env:TEMP "metro-node-$([Guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Expand-Archive -Path $zip -DestinationPath $stage -Force
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
    $inner = Get-ChildItem -Path $stage -Directory | Select-Object -First 1
    if (-not $inner) { throw "Node.js archive layout is unexpected." }

    Remove-Item $nodeRoot -Recurse -Force -ErrorAction SilentlyContinue
    Move-Item -Path $inner.FullName -Destination $nodeRoot
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue

    return @{ Node = $nodeExe; Npm = $npmCmd; Root = $nodeRoot }
}

function Install-AdoptiumJdk([int]$Major, [string]$ToolchainRoot) {
    $jdkRoot = Join-Path $ToolchainRoot "jdk$Major"
    $javaExe = Join-Path $jdkRoot "bin\java.exe"
    if (Test-Path $javaExe) { return $jdkRoot }

    $assetsUrl = "https://api.adoptium.net/v3/assets/latest/$Major/hotspot?architecture=x64&heap_size=normal&image_type=jdk&jvm_impl=hotspot&os=windows&vendor=eclipse"
    Write-Host "Resolving Eclipse Temurin JDK $Major..."
    $assets = Invoke-RestMethod -Uri $assetsUrl
    $asset = @($assets) | Select-Object -First 1
    if (-not $asset -or -not $asset.binary.package.link -or -not $asset.binary.package.checksum) {
        throw "Could not resolve Eclipse Temurin JDK $Major package metadata."
    }

    $zip = Join-Path $env:TEMP "metro-jdk$Major.zip"
    Invoke-WebRequest -UseBasicParsing -Uri $asset.binary.package.link -OutFile $zip
    Assert-Sha256 -Path $zip -Expected $asset.binary.package.checksum

    $stage = Join-Path $env:TEMP "metro-jdk-$([Guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Expand-Archive -Path $zip -DestinationPath $stage -Force
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
    $inner = Get-ChildItem -Path $stage -Directory | Select-Object -First 1
    if (-not $inner) { throw "JDK archive layout is unexpected." }

    Remove-Item $jdkRoot -Recurse -Force -ErrorAction SilentlyContinue
    Move-Item -Path $inner.FullName -Destination $jdkRoot
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
    return $jdkRoot
}

function Install-AndroidCommandTools([string]$AndroidRoot) {
    $sdkManager = Join-Path $AndroidRoot "cmdline-tools\latest\bin\sdkmanager.bat"
    if (Test-Path $sdkManager) { return $sdkManager }

    $zip = Join-Path $env:TEMP $AndroidCommandToolsFile
    $url = "https://dl.google.com/android/repository/$AndroidCommandToolsFile"
    Write-Host "Downloading Android command-line tools..."
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip
    Assert-Sha256 -Path $zip -Expected $AndroidCommandToolsSha256

    $stage = Join-Path $env:TEMP "metro-android-tools-$([Guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Expand-Archive -Path $zip -DestinationPath $stage -Force
    Remove-Item $zip -Force -ErrorAction SilentlyContinue

    $source = Join-Path $stage "cmdline-tools"
    if (-not (Test-Path $source)) { throw "Android command-line tools archive layout is unexpected." }
    $targetParent = Join-Path $AndroidRoot "cmdline-tools"
    $target = Join-Path $targetParent "latest"
    New-Item -ItemType Directory -Force -Path $targetParent | Out-Null
    Remove-Item $target -Recurse -Force -ErrorAction SilentlyContinue
    Move-Item -Path $source -Destination $target
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue

    if (-not (Test-Path $sdkManager)) { throw "sdkmanager.bat was not installed." }
    return $sdkManager
}

function Resolve-Python {
    $candidates = @()
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) { $candidates += $python.Source }
    $local = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
    if (Test-Path $local) { $candidates += $local }

    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        try {
            $version = & $candidate -c "import sys; print('%d.%d' % sys.version_info[:2])"
            if ([Version]$version -ge [Version]"3.11") { return $candidate }
        } catch {}
    }

    $installer = Join-Path $env:TEMP "python-$PythonInstallerVersion-amd64.exe"
    $url = "https://www.python.org/ftp/python/$PythonInstallerVersion/python-$PythonInstallerVersion-amd64.exe"
    Write-Host "Installing Python $PythonInstallerVersion for the current user..."
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $installer
    $proc = Start-Process -FilePath $installer -ArgumentList @(
        "/quiet",
        "InstallAllUsers=0",
        "PrependPath=1",
        "Include_launcher=1",
        "Include_pip=1",
        "Include_test=0"
    ) -Wait -PassThru
    Remove-Item $installer -Force -ErrorAction SilentlyContinue
    if ($proc.ExitCode -ne 0) { throw "Python installer failed with exit code $($proc.ExitCode)." }

    if (-not (Test-Path $local)) { throw "Python installation completed but python.exe was not found at $local" }
    Add-CurrentPath (Split-Path $local -Parent)
    Add-UserPath (Split-Path $local -Parent)
    return $local
}

function Get-InstalledPackage([string[]]$AllPackages, [string[]]$Candidates, [string]$DisplayName) {
    foreach ($candidate in $Candidates) {
        if ($AllPackages -contains $candidate) { return $candidate }
    }
    throw "$DisplayName is not installed in a supported package variant. Expected one of: $($Candidates -join ', ')"
}

function Get-LaunchActivity([string]$Adb, [string]$Udid, [string]$PackageName) {
    $out = @(& $Adb -s $Udid shell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p $PackageName 2>$null)
    $component = @($out | ForEach-Object { $_.Trim() } | Where-Object { $_ -match "^[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+" }) | Select-Object -Last 1
    if (-not $component) {
        throw "Could not resolve launcher activity for Android package $PackageName"
    }
    return ($component -split "/", 2)[1]
}

function Test-AppiumStatus([string]$Url) {
    try {
        $status = Invoke-RestMethod -UseBasicParsing -TimeoutSec 3 -Uri ($Url.TrimEnd("/") + "/status")
        return ($status.value.ready -eq $true)
    } catch {
        return $false
    }
}

function Start-AppiumAndWait([string]$Launcher, [string]$Url) {
    if (Test-AppiumStatus $Url) { return }

    Start-Process -FilePath "cmd.exe" -ArgumentList @("/d", "/c", ('"' + $Launcher + '"')) -WindowStyle Hidden | Out-Null
    $deadline = (Get-Date).AddSeconds(40)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 750
        if (Test-AppiumStatus $Url) { return }
    }
    throw "Appium did not become ready at $Url"
}

function Test-AppiumSession([string]$Url, [System.Collections.IDictionary]$Capabilities, [string]$Name) {
    $payload = @{ capabilities = @{ alwaysMatch = $Capabilities } } | ConvertTo-Json -Depth 12
    $response = Invoke-RestMethod -UseBasicParsing -TimeoutSec 60 -Method Post -ContentType "application/json" -Body $payload -Uri ($Url.TrimEnd("/") + "/session")
    $sessionId = $null
    if ($response.value -and $response.value.sessionId) { $sessionId = [string]$response.value.sessionId }
    if (-not $sessionId -and $response.sessionId) { $sessionId = [string]$response.sessionId }
    if (-not $sessionId) { throw "Appium session did not start for $Name" }

    try {
        Write-Host "Appium launch proof passed: $Name session=$sessionId"
    } finally {
        try {
            Invoke-RestMethod -UseBasicParsing -TimeoutSec 20 -Method Delete -Uri ($Url.TrimEnd("/") + "/session/$sessionId") | Out-Null
        } catch {}
    }
}

$os = Get-CimInstance Win32_OperatingSystem
if ($os.Caption -notmatch "Windows 10|Windows 11|Windows Server 2016|Windows Server 2019|Windows Server 2022|Windows Server 2025") {
    throw "Windows 10/11 or supported Windows Server is required; detected: $($os.Caption)"
}
if ($env:PROCESSOR_ARCHITECTURE -notin @("AMD64", "x86_64")) {
    throw "x64 Windows is required; detected architecture: $env:PROCESSOR_ARCHITECTURE"
}

New-Item -ItemType Directory -Force -Path $LiveHome | Out-Null
$ToolchainRoot = Join-Path $LiveHome "toolchain"
$TargetsRoot = Join-Path $LiveHome "targets"
New-Item -ItemType Directory -Force -Path $ToolchainRoot | Out-Null
New-Item -ItemType Directory -Force -Path $TargetsRoot | Out-Null

$AndroidRoot = Join-Path $env:LOCALAPPDATA "Android"
$Adb = Install-PlatformTools -AndroidRoot $AndroidRoot
Add-CurrentPath (Split-Path $Adb -Parent)
Add-UserPath (Split-Path $Adb -Parent)
Set-UserEnv -Name "ANDROID_HOME" -Value $AndroidRoot
Set-UserEnv -Name "ANDROID_SDK_ROOT" -Value $AndroidRoot

$DeviceUdid = Select-PhysicalDevice -Adb $Adb -RequestedUdid $DeviceUdid
$qemu = (& $Adb -s $DeviceUdid shell getprop ro.kernel.qemu).Trim()
if ($qemu -eq "1") { throw "Emulator detected; a physical Android device is required." }

$Api = [int]((& $Adb -s $DeviceUdid shell getprop ro.build.version.sdk).Trim())
$AndroidVersion = (& $Adb -s $DeviceUdid shell getprop ro.build.version.release).Trim()
$Manufacturer = (& $Adb -s $DeviceUdid shell getprop ro.product.manufacturer).Trim()
$Model = (& $Adb -s $DeviceUdid shell getprop ro.product.model).Trim()
if ($Api -lt 21) { throw "Android API $Api is too old for UiAutomator2 live automation." }
Write-Host "Physical Android detected: $Manufacturer $Model Android=$AndroidVersion API=$Api UDID=$DeviceUdid"

$PythonExe = Resolve-Python
Write-Host "Python: $(& $PythonExe --version)"

$node = Install-Node22 -ToolchainRoot $ToolchainRoot
Add-CurrentPath $node.Root
Add-UserPath $node.Root
Write-Host "Node: $(& $node.Node --version)"
Write-Host "npm: $(& $node.Npm --version)"

$Jdk17 = Install-AdoptiumJdk -Major 17 -ToolchainRoot $ToolchainRoot
Set-UserEnv -Name "JAVA_HOME" -Value $Jdk17
Add-CurrentPath (Join-Path $Jdk17 "bin")
Add-UserPath (Join-Path $Jdk17 "bin")

$SdkManager = Install-AndroidCommandTools -AndroidRoot $AndroidRoot
Write-Host "Installing Android SDK platform for API $Api..."
$licenseAnswers = 1..30 | ForEach-Object { "y" }
$licenseAnswers | & $SdkManager "--sdk_root=$AndroidRoot" "platform-tools" "platforms;android-$Api"
if ($LASTEXITCODE -ne 0) { throw "sdkmanager failed for Android API $Api" }

$AppiumJdk = $Jdk17
if ($Api -lt 30) {
    $AppiumJdk = Install-AdoptiumJdk -Major 8 -ToolchainRoot $ToolchainRoot
}
Set-UserEnv -Name "JAVA_HOME" -Value $AppiumJdk
Add-CurrentPath (Join-Path $AppiumJdk "bin")
Add-UserPath (Join-Path $AppiumJdk "bin")
Write-Host "Java: $(& (Join-Path $AppiumJdk 'bin\java.exe') -version 2>&1 | Select-Object -First 1)"

$AppiumRuntime = Join-Path $LiveHome "appium-runtime"
$AppiumHome = Join-Path $LiveHome "appium-home"
New-Item -ItemType Directory -Force -Path $AppiumRuntime | Out-Null
New-Item -ItemType Directory -Force -Path $AppiumHome | Out-Null
Set-UserEnv -Name "APPIUM_HOME" -Value $AppiumHome

Write-Host "Installing Appium $AppiumVersion in the dedicated live runtime..."
Invoke-Checked -FilePath $node.Npm -Arguments @(
    "install", "--prefix", $AppiumRuntime, "--no-audit", "--no-fund", "--save-exact", "appium@$AppiumVersion"
)
$AppiumCmd = Join-Path $AppiumRuntime "node_modules\.bin\appium.cmd"
if (-not (Test-Path $AppiumCmd)) { throw "Appium CLI was not installed at $AppiumCmd" }

$DriverSpec = if ($Api -ge 26) { "uiautomator2@$UiAutomator2ModernVersion" } else { "uiautomator2@5" }
$installed = (& $AppiumCmd driver list --installed 2>&1 | Out-String)
if ($installed -notmatch [regex]::Escape($DriverSpec.Split("@")[-1])) {
    & $AppiumCmd driver uninstall uiautomator2 *> $null
    Write-Host "Installing Appium driver $DriverSpec..."
    Invoke-Checked -FilePath $AppiumCmd -Arguments @("driver", "install", $DriverSpec)
}

Write-Host "Running UiAutomator2 doctor..."
Invoke-Checked -FilePath $AppiumCmd -Arguments @("driver", "doctor", "uiautomator2")

$rawPackages = @(& $Adb -s $DeviceUdid shell pm list packages)
$AllPackages = @($rawPackages | ForEach-Object { $_.Trim() -replace "^package:", "" })
$TelegramPackage = Get-InstalledPackage -AllPackages $AllPackages -Candidates @("org.telegram.messenger", "org.telegram.messenger.web") -DisplayName "Telegram"
$VkPackage = Get-InstalledPackage -AllPackages $AllPackages -Candidates @("com.vkontakte.android") -DisplayName "VK"
$MaxPackage = Get-InstalledPackage -AllPackages $AllPackages -Candidates @("ru.oneme.app") -DisplayName "MAX"

$TelegramActivity = Get-LaunchActivity -Adb $Adb -Udid $DeviceUdid -PackageName $TelegramPackage
$VkActivity = Get-LaunchActivity -Adb $Adb -Udid $DeviceUdid -PackageName $VkPackage
$MaxActivity = Get-LaunchActivity -Adb $Adb -Udid $DeviceUdid -PackageName $MaxPackage

function New-Capabilities([string]$PackageName, [string]$Activity) {
    return [ordered]@{
        "platformName" = "Android"
        "appium:automationName" = "UiAutomator2"
        "appium:udid" = $DeviceUdid
        "appium:platformVersion" = $AndroidVersion
        "appium:appPackage" = $PackageName
        "appium:appActivity" = $Activity
        "appium:noReset" = $true
        "appium:newCommandTimeout" = 600
    }
}

$TelegramCaps = New-Capabilities -PackageName $TelegramPackage -Activity $TelegramActivity
$VkCaps = New-Capabilities -PackageName $VkPackage -Activity $VkActivity
$MaxCaps = New-Capabilities -PackageName $MaxPackage -Activity $MaxActivity

$Launcher = Join-Path $LiveHome "start-appium.cmd"
$launcherContent = @"
@echo off
set "ANDROID_HOME=$AndroidRoot"
set "ANDROID_SDK_ROOT=$AndroidRoot"
set "JAVA_HOME=$AppiumJdk"
set "APPIUM_HOME=$AppiumHome"
set "PATH=$($node.Root);$AppiumJdk\bin;$AndroidRoot\platform-tools;%PATH%"
"$AppiumCmd" --address 127.0.0.1 --port 4723
"@
Set-Content -Path $Launcher -Value $launcherContent -Encoding ASCII

$AppiumUrl = "http://127.0.0.1:4723"
Start-AppiumAndWait -Launcher $Launcher -Url $AppiumUrl
Test-AppiumSession -Url $AppiumUrl -Capabilities $TelegramCaps -Name "telegram"
Test-AppiumSession -Url $AppiumUrl -Capabilities $VkCaps -Name "vk"
Test-AppiumSession -Url $AppiumUrl -Capabilities $MaxCaps -Name "max"

$ProbePath = "scripts/android_live_device_probe.py"
function New-ProbeCommand([string]$CheckName) {
    return @(
        $PythonExe,
        $ProbePath,
        "--check", $CheckName,
        "--udid", $DeviceUdid,
        "--telegram-package", $TelegramPackage,
        "--vk-package", $VkPackage,
        "--max-package", $MaxPackage
    )
}

$config = [ordered]@{
    target = "android-phone"
    driver = "appium"
    platform_name = "Android"
    device_udid = $DeviceUdid
    appium_url = $AppiumUrl
    messengers = [ordered]@{
        telegram = [ordered]@{ capabilities = $TelegramCaps }
        vk = [ordered]@{ capabilities = $VkCaps }
        max = [ordered]@{ capabilities = $MaxCaps }
    }
    device_checks = [ordered]@{
        notifications = [ordered]@{ command = (New-ProbeCommand "notifications") }
        app_switch = [ordered]@{ command = (New-ProbeCommand "app_switch") }
        deep_link = [ordered]@{ command = (New-ProbeCommand "deep_link") }
        state_restore = [ordered]@{ command = (New-ProbeCommand "state_restore") }
    }
}

$ConfigPath = Join-Path $TargetsRoot "android-phone.json"
$config | ConvertTo-Json -Depth 12 | Set-Content -Path $ConfigPath -Encoding UTF8

$manifest = [ordered]@{
    generated_at_utc = [DateTime]::UtcNow.ToString("o")
    udid = $DeviceUdid
    manufacturer = $Manufacturer
    model = $Model
    android_version = $AndroidVersion
    android_api = $Api
    node = (& $node.Node --version)
    npm = (& $node.Npm --version)
    appium = $AppiumVersion
    uiautomator2 = $DriverSpec
    python = $PythonExe
    java_home = $AppiumJdk
    telegram_package = $TelegramPackage
    vk_package = $VkPackage
    max_package = $MaxPackage
}
$manifest | ConvertTo-Json -Depth 6 | Set-Content -Path (Join-Path $LiveHome "bootstrap-manifest.json") -Encoding UTF8

Write-Host ""
Write-Host "ANDROID_LIVE_BOOTSTRAP_OK target=android-phone udid=$DeviceUdid api=$Api appium=$AppiumVersion"
Write-Host "Config: $ConfigPath"
Write-Host "Appium launcher: $Launcher"
Write-Host "Keep the phone unlocked for the first live run; enable its network/VPN before messenger journeys."
