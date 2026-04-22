param(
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

if (-not (Test-Path $certPath)) {
    throw "Signing certificate not found at $certPath. Run .\build-msix.ps1 first."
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
        Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList $arguments
        Write-Host "Relaunching certificate installer with administrator privileges..."
        exit 0
    } catch {
        Write-Warning "Could not elevate automatically. Certificate trust may be limited to the current user."
    }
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

Write-Host ""
Write-Host "Certificate trust step is complete."
Write-Host "Next: open the MSIX in $distRoot to install AI Runs Local."
