param(
    [string]$Configuration = "Release"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectPath = Join-Path $projectRoot "ModelInventoryAgent.WinUI\ModelInventoryAgent.WinUI.csproj"
$distDir = Join-Path $projectRoot "dist\msix"
$publisher = "CN=AI Runs Local Dev"
$trustScriptSource = Join-Path $projectRoot "trust-msix-cert.ps1"

function Test-CodeSigningCertificate {
    param(
        [Parameter(Mandatory = $true)]
        $Certificate
    )

    if (-not $Certificate) {
        return $false
    }

    $basicConstraintsFound = $false
    $codeSigningEkuFound = $false

    foreach ($extension in $Certificate.Extensions) {
        if ($extension.Oid.Value -eq "2.5.29.19") {
            $basicConstraintsFound = $true
        }

        if ($extension.Oid.Value -eq "2.5.29.37") {
            foreach ($eku in $extension.EnhancedKeyUsages) {
                if ($eku.Value -eq "1.3.6.1.5.5.7.3.3") {
                    $codeSigningEkuFound = $true
                }
            }
        }
    }

    return $basicConstraintsFound -and $codeSigningEkuFound -and ($Certificate.NotAfter -gt (Get-Date).AddDays(7))
}

function Import-DevCertificate {
    param(
        [Parameter(Mandatory = $true)]
        [string]$CertificatePath
    )

    $stores = @(
        "Cert:\CurrentUser\TrustedPeople",
        "Cert:\CurrentUser\Root"
    )

    $isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).
        IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

    if ($isAdmin) {
        $stores += @(
            "Cert:\LocalMachine\TrustedPeople",
            "Cert:\LocalMachine\Root"
        )
    }

    foreach ($store in $stores) {
        try {
            Import-Certificate -FilePath $CertificatePath -CertStoreLocation $store | Out-Null
            Write-Host "Trusted signing certificate in $store"
        } catch {
            Write-Warning ("Could not import certificate into {0}: {1}" -f $store, $_.Exception.Message)
        }
    }
}

if (-not (Test-Path $projectPath)) {
    throw "WinUI project was not found at $projectPath"
}

New-Item -ItemType Directory -Path $distDir -Force | Out-Null

$cert = Get-ChildItem Cert:\CurrentUser\My | Where-Object { $_.Subject -eq $publisher } | Sort-Object NotAfter -Descending | Select-Object -First 1
if (-not (Test-CodeSigningCertificate -Certificate $cert)) {
    $cert = New-SelfSignedCertificate `
        -Type Custom `
        -Subject $publisher `
        -KeyUsage DigitalSignature `
        -FriendlyName "AI Runs Local MSIX Dev Certificate" `
        -KeyExportPolicy Exportable `
        -CertStoreLocation "Cert:\CurrentUser\My" `
        -TextExtension @(
            "2.5.29.37={text}1.3.6.1.5.5.7.3.3",
            "2.5.29.19={critical}{text}"
        )
}

$cerPath = Join-Path $distDir "AI-Runs-Local-Dev.cer"
Export-Certificate -Cert $cert -FilePath $cerPath -Force | Out-Null
Import-DevCertificate -CertificatePath $cerPath

dotnet restore $projectPath
dotnet clean $projectPath -c $Configuration
dotnet publish $projectPath `
    -c $Configuration `
    -p:WindowsPackageType=MSIX `
    -p:GenerateAppxPackageOnBuild=true `
    -p:AppxBundle=Never `
    -p:UapAppxPackageBuildMode=SideloadOnly `
    -p:PackageCertificateThumbprint=$($cert.Thumbprint) `
    -p:AppxPackageDir="$distDir\"

$packageFolder = Get-ChildItem $distDir -Directory |
    Where-Object { $_.Name -like "ModelInventoryAgent.WinUI_*_x64_Test" } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1

if ($packageFolder) {
    $legacyFiles = @(
        (Join-Path $packageFolder.FullName "Install-AI-Runs-Local.ps1"),
        (Join-Path $packageFolder.FullName "Install-AI-Runs-Local.cmd"),
        (Join-Path $distDir "Install-AI-Runs-Local.ps1"),
        (Join-Path $distDir "Install-AI-Runs-Local.cmd")
    )
    foreach ($legacyFile in $legacyFiles) {
        if (Test-Path $legacyFile) {
            Remove-Item $legacyFile -Force
        }
    }
}

if ($packageFolder -and (Test-Path $trustScriptSource)) {
    $packagedTrustPs1 = Join-Path $packageFolder.FullName "Trust-AI-Runs-Local-Certificate.ps1"
    $packagedTrustCmd = Join-Path $packageFolder.FullName "Trust-AI-Runs-Local-Certificate.cmd"
    $distTrustPs1 = Join-Path $distDir "Trust-AI-Runs-Local-Certificate.ps1"
    $distTrustCmd = Join-Path $distDir "Trust-AI-Runs-Local-Certificate.cmd"

    Copy-Item $trustScriptSource $packagedTrustPs1 -Force
    Copy-Item $trustScriptSource $distTrustPs1 -Force

    $trustCmdContent = @"
@echo off
setlocal
powershell.exe -ExecutionPolicy Bypass -File "%~dp0Trust-AI-Runs-Local-Certificate.ps1" %*
if errorlevel 1 pause
"@
    Set-Content -Path $packagedTrustCmd -Value $trustCmdContent -Encoding ASCII
    Set-Content -Path $distTrustCmd -Value $trustCmdContent -Encoding ASCII
}

Write-Host ""
Write-Host "MSIX output folder: $distDir"
Get-ChildItem $distDir -Recurse | Select-Object FullName, Length
