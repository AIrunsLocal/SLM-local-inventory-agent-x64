# Local Model Inventory Agent — Getting Started

A lightweight Windows dashboard that discovers every AI model on your PC,
tracks NPU activity, and scans local MCP server configs for security risks.

---

## What's in the box

| File / Folder | Purpose |
|---|---|
| `ModelInventoryAgent.WinUI_1.0.0.0_x64.msix` | The installable app package |
| `ModelInventoryAgent.WinUI_1.0.0.0_x64.cer` | Signing certificate (must be trusted first) |
| `Install.ps1` | One-click install script (handles cert + package) |

---

## Prerequisites

| Requirement | Details |
|---|---|
| **Windows 10 (1904x) or later** | Windows 11 recommended |
| **Python 3.10+** | Must be on the system PATH (`python --version` to check) |
| **Developer Mode or Sideloading enabled** | Settings → Privacy & Security → For developers |

> **Tip:** The app bundles the Python backend files inside the package. You only
> need Python itself installed — all pip dependencies are installed automatically
> on first launch.

---

## Quick Install (recommended)

1. **Unzip** the distribution archive.

2. **Open PowerShell** in the unzipped folder.

3. **Run the install script:**

   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   .\Install.ps1
   ```

   This will:
   - Trust the signing certificate (you'll see a UAC prompt — click **Yes**)
   - Install the MSIX package
   - Register the app in your Start menu

4. **Launch** — search for **Local Model Inventory Agent** in the Start menu.

---

## Manual Install (step by step)

### Step 1 — Trust the certificate

The app is signed with a developer certificate. Windows requires you to trust
it before installing.

**Option A — Double-click:**

1. Double-click `ModelInventoryAgent.WinUI_1.0.0.0_x64.cer`
2. Click **Install Certificate…**
3. Choose **Local Machine** → **Next**
4. Select **Place all certificates in the following store**
5. Browse → pick **Trusted Root Certification Authorities** → OK → Next → Finish

**Option B — PowerShell (Admin):**

```powershell
Import-Certificate -FilePath ".\ModelInventoryAgent.WinUI_1.0.0.0_x64.cer" `
    -CertStoreLocation "Cert:\LocalMachine\Root"
Import-Certificate -FilePath ".\ModelInventoryAgent.WinUI_1.0.0.0_x64.cer" `
    -CertStoreLocation "Cert:\LocalMachine\TrustedPeople"
```

### Step 2 — Install the package

Double-click the `.msix` file, or run:

```powershell
Add-AppxPackage -Path ".\ModelInventoryAgent.WinUI_1.0.0.0_x64.msix"
```

### Step 3 — Launch

Find **Local Model Inventory Agent** in the Start menu and click to open.

---

## First launch — what happens

1. The WinUI launcher window appears and shows **"Checking the local backend…"**
2. It locates Python, installs any missing pip packages (`fastapi`, `uvicorn`,
   `psutil`, `httpx`, etc.), then starts the FastAPI server on
   `http://127.0.0.1:8081`
3. Click **Open dashboard** to view the inventory in your browser.

> First launch may take 30–60 seconds while pip installs dependencies.
> Subsequent launches are near-instant.

---

## What the dashboard shows

| Card | Description |
|---|---|
| **Model Inventory** | Every ONNX, OpenVINO, GGUF, and SafeTensors model found on C: drive |
| **Device Info** | CPU, GPU, NPU availability, RAM, Windows AI runtime status |
| **NPU Activity** | Real-time processes using the Neural Processing Unit |
| **Local MCP Servers** | Security scan of MCP config files (Claude, VS Code, etc.) |
| **Chat** | Ask questions about your inventory using a local NPU-powered model (requires Foundry Local) |

---

## Uninstall

```powershell
Get-AppxPackage -Name "*AIRunsLocal*" | Remove-AppxPackage
```

Or right-click the app in the Start menu → **Uninstall**.

---

## Troubleshooting

| Problem | Solution |
|---|---|
| **"Certificate not trusted"** error | Re-run Step 1 (certificate trust). Make sure you pick **Local Machine**, not Current User. |
| **Backend won't start** | Verify Python is on PATH: `python --version`. The app looks in standard locations (`C:\Python3*`, `%LOCALAPPDATA%\Programs\Python`, Microsoft Store Python). |
| **Dashboard is blank** | Open `http://127.0.0.1:8081` manually in your browser. If it doesn't load, check Windows Firewall isn't blocking localhost. |
| **Chat says "unavailable"** | Chat requires Foundry Local running with an NPU model. Without it, all other features still work. |
| **Sideloading disabled** | Go to Settings → Privacy & Security → For developers → enable Developer Mode. |

---

## Building from source

```powershell
# Clone the repo
git clone <repo-url>
cd model_inventory_agent

# Build the MSIX
cd ModelInventoryAgent.WinUI
dotnet publish -c Release -r win-x64 --self-contained

# Output appears in dist\msix\
```

---

*Built for Copilot+ PCs — runs entirely on-device, no cloud required.*
