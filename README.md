# AI Runs Local: Model Inventory Agent

This is a private, local-first dashboard for a Copilot+ PC. It inventories AI models discovered on the machine, aggregates snapshots from your other devices, and highlights acceleration support including NPU-capable ONNX Runtime providers when available.

## What it does

- Finds common local model installs and caches such as Ollama, LM Studio, Hugging Face, GGUF, ONNX files, and connected USB storage.
- Records useful metrics like storage footprint, first seen, last seen, runtime source, and repeated observations over time.
- Aggregates device snapshots from a shared folder or LAN POSTs so the system stays on your hardware.
- Prefers `QNNExecutionProvider` when available, then `DmlExecutionProvider`, then CPU for any future ONNX-based local inference extensions.

## Run it

```powershell
cd C:\Users\rohenr\source\model_inventory_agent
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000`.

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
