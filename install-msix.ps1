param(
    [switch]$ForceReinstall,
    [switch]$Elevated
)

$ErrorActionPreference = "Stop"
$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-DistRoot {
    param(
        [Parameter(Mandatory = $true)]
        [string]$BasePath
    )

    $candidates = @(
        (Join-Path $BasePath "dist\msix"),
        $BasePath,
        (Split-Path -Parent $BasePath)
    ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -Unique

    foreach ($candidate in $candidates) {
        if (Test-Path (Join-Path $candidate "AI-Runs-Local-Dev.cer")) {
            return $candidate
        }
    }

    return (Join-Path $BasePath "dist\msix")
}

$distRoot = Resolve-DistRoot -BasePath $scriptRoot
$certPath = Join-Path $distRoot "AI-Runs-Local-Dev.cer"
$packageFolder = Get-ChildItem $distRoot -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "ModelInventoryAgent.WinUI_*_x64_Test" } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1

if (-not $packageFolder -and ((Split-Path $scriptRoot -Leaf) -like "ModelInventoryAgent.WinUI_*_x64_Test")) {
    $packageFolder = Get-Item $scriptRoot
    $distRoot = Split-Path -Parent $scriptRoot
    $certPath = Join-Path $distRoot "AI-Runs-Local-Dev.cer"
}

if (-not (Test-Path $certPath)) {
    throw "Signing certificate not found at $certPath. Run .\build-msix.ps1 first, then use the packaged installer."
}

if (-not $packageFolder) {
    throw "MSIX package folder not found under $distRoot. Run .\build-msix.ps1 first."
}

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).
    IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin -and -not $Elevated) {
    try {
        $arguments = @(
            "-ExecutionPolicy", "Bypass",
            "-File", "`"$PSCommandPath`"",
            "-Elevated"
        )
        if ($ForceReinstall) {
            $arguments += "-ForceReinstall"
        }

        Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $arguments
        Write-Host "Relaunching installer with administrator privileges for certificate trust..."
        exit 0
    } catch {
        Write-Warning "Could not elevate automatically. Installation may fail unless the signing certificate is already trusted."
    }
}

$appPackage = Get-ChildItem $packageFolder.FullName -Filter "ModelInventoryAgent.WinUI*.msix" | Where-Object { $_.DirectoryName -eq $packageFolder.FullName } | Select-Object -First 1
$dependencyRoot = Join-Path $packageFolder.FullName "Dependencies\x64"
$dependencyPackages = @()
if (Test-Path $dependencyRoot) {
    $dependencyPackages = @(Get-ChildItem $dependencyRoot -Filter "*.msix" | Select-Object -ExpandProperty FullName)
}

if (-not $appPackage) {
    throw "Application MSIX was not found in $($packageFolder.FullName)."
}

$stores = @(
    "Cert:\CurrentUser\TrustedPeople",
    "Cert:\CurrentUser\Root"
)

if ($isAdmin) {
    $stores += @(
        "Cert:\LocalMachine\TrustedPeople",
        "Cert:\LocalMachine\Root"
    )
}

foreach ($store in $stores) {
    try {
        Import-Certificate -FilePath $certPath -CertStoreLocation $store | Out-Null
        Write-Host "Trusted signing certificate in $store"
    } catch {
        Write-Warning ("Could not import certificate into {0}: {1}" -f $store, $_.Exception.Message)
    }
}

$developerMode = $false
try {
    $unlock = Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock" -ErrorAction Stop
    $developerMode = ($unlock.AllowDevelopmentWithoutDevLicense -eq 1)
} catch {
    $developerMode = $false
}

Write-Host "Developer Mode enabled: $developerMode"

$existingPackage = Get-AppxPackage | Where-Object { $_.Name -like "*ModelInventoryAgent*" -or $_.PackageFamilyName -like "*AIRunsLocal*" } | Select-Object -First 1
if ($existingPackage -and $ForceReinstall) {
    Remove-AppxPackage -Package $existingPackage.PackageFullName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}

if ($dependencyPackages.Count -gt 0) {
    Add-AppxPackage -Path $appPackage.FullName -DependencyPath $dependencyPackages -ForceApplicationShutdown
} else {
    Add-AppxPackage -Path $appPackage.FullName -ForceApplicationShutdown
}

$installedPackage = Get-AppxPackage | Where-Object { $_.Name -like "*ModelInventoryAgent*" -or $_.PackageFamilyName -like "*AIRunsLocal*" } | Select-Object -First 1
if (-not $installedPackage) {
    throw "MSIX installation did not register the app package."
}

Write-Host ""
Write-Host "Installed package:"
$installedPackage | Select-Object Name, PackageFamilyName, InstallLocation | Format-List

Write-Host ""
Write-Host "You can now launch Local Model Inventory Agent from the Start menu."
