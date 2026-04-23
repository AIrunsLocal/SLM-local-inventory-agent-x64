# AI Runs Local: Local Model Inventory Agent

This is a local-first dashboard for a Copilot+ PC. It inventories AI models discovered on the machine, aggregates snapshots from your other devices, highlights acceleration support including NPU-capable ONNX Runtime providers when available, and surfaces MCP security scan results.

## Prerequisites

### Required

- **Windows 11** desktop environment
- **Python 3.12+** available as `python` or `py`
- **pip** so the Python dependencies can be installed

### Required for the WinUI 3 desktop build

- **.NET 8 SDK** or newer
- Windows App SDK dependencies restored through `dotnet restore`

### Optional but recommended

- **Foundry Local** if you want richer local model discovery and NPU-assisted MCP review
- **Administrative rights** if you want to install the MSIX signed with the included local development certificate

## Quick start

If you just want to run the app locally as fast as possible:

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000`.

## What it does

- Finds common local model installs and caches such as Ollama, LM Studio, Hugging Face, GGUF, ONNX files, and connected USB storage.
- Records useful metrics like storage footprint, first seen, last seen, runtime source, and repeated observations over time.
- Benchmarks runnable local models on the C drive to compare prompt latency and approximate throughput on your hardware; USB-connected drive models are excluded from the benchmark pass.
- Aggregates device snapshots from a shared folder or LAN POSTs so the system stays on your hardware.
- Prefers `QNNExecutionProvider` when available, then `DmlExecutionProvider`, then CPU for any future ONNX-based local inference extensions.
- Runs a local MCP Shield analyzer inspired by the HACKATHON25 implementation and uses your local Foundry/NPU path for assisted policy review when available.

## Run it in the browser

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000`.

> **Note:** the first scan can take a little while because the app is discovering local models and collecting device inventory data.

## Run it as a WinUI 3 desktop app

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent
dotnet build .\ModelInventoryAgent.WinUI\ModelInventoryAgent.WinUI.csproj -c Release
.\ModelInventoryAgent.WinUI\bin\Release\net8.0-windows10.0.19041.0\win-x64\ModelInventoryAgent.WinUI.exe
```

The desktop app starts the local Python backend for you and provides a native Windows launcher for the dashboard.

### What to expect on first desktop launch

1. The WinUI window opens immediately.
2. The backend starts in the background.
3. The first inventory scan may take around a minute before the dashboard is fully ready, depending on how many model locations are being scanned.
4. Once ready, open the dashboard at `http://127.0.0.1:8000`.

## Build an MSIX for distribution

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent
.\build-msix.ps1
```

That produces a signed sideload package under `dist\msix\`. The folder includes:

- the `.msix` installer
- the `.cer` signing certificate for local trust
- a certificate trust helper for the first-time install
- the generated install scripts and dependency packages

### Install the MSIX locally

Because the package is currently signed with a local development certificate, use this **two-step flow**:

1. **Trust the certificate once**

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent\dist\msix
.\Trust-AI-Runs-Local-Certificate.cmd
```

2. **Install the app**

```powershell
.\ModelInventoryAgent.WinUI_1.0.0.0_x64_Test\ModelInventoryAgent.WinUI_1.0.0.0_x64.msix
```

You can also just **double-click the `.msix` file** in File Explorer after the certificate trust step completes.

If you prefer a PowerShell path from the repo root, you can also run:

```powershell
cd C:\Users\rohenr\DEV\model_inventory_agent
.\trust-msix-cert.ps1
```

### Does Windows Developer Mode need to be enabled?

- **For a properly trusted or enterprise-signed MSIX:** **No**, Developer Mode is not strictly required.
- **For this local development certificate flow:** **Developer Mode is recommended** and may already be enabled on the target machine, but **certificate trust is still the key requirement**.
- If the certificate is not trusted at the machine level, Windows will block the install even if Developer Mode is on.

For broader distribution without local trust prompts, replace the development certificate with your organization's trusted code-signing certificate.

## Verified behavior

The current project has been validated to:

- build the **WinUI 3 desktop launcher**
- build the **MSIX package output**
- start the launcher and bring up the local backend successfully
- serve the dashboard API locally on `http://127.0.0.1:8000`

The only environment-specific caveat is MSIX installation trust: the included package uses a local development certificate, so Windows must trust that certificate before the package can be registered.

## Share snapshots from other devices

Run the same project on another device and export a snapshot:

```powershell
cd C:\path\to\model_inventory_agent
python -m app.collector
```

Copy the generated JSON from `data\devices\` into the Copilot+ PC's `data\devices\` folder, or POST it to:

```text
http://<your-copilot-pc>:8000/api/device-snapshot
```

## Optional NPU acceleration

If you want ONNX-based tasks in this agent to use local acceleration where supported:

- install `onnxruntime-qnn` for Qualcomm NPU-capable setups when supported
- or install `onnxruntime-directml` for GPU acceleration

The dashboard will automatically detect available providers if one of those packages is present.
