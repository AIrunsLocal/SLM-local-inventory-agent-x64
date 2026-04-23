using System.Diagnostics;
using System.Net.Http;

namespace ModelInventoryAgent.WinUI;

internal sealed class BackendLauncher : IDisposable
{
    private const string DashboardUrl = "http://127.0.0.1:8081/";
    private const string SummaryUrl = "http://127.0.0.1:8081/api/summary";

    private readonly HttpClient _httpClient = new()
    {
        Timeout = TimeSpan.FromSeconds(2),
    };

    private Process? _backendProcess;

    public async Task<BackendLaunchResult> EnsureBackendRunningAsync(CancellationToken cancellationToken = default)
    {
        WriteLog("EnsureBackendRunningAsync invoked.");
        if (await IsBackendReachableAsync(cancellationToken))
        {
            WriteLog("Backend already reachable.");
            return new BackendLaunchResult(true, "Local dashboard is ready.");
        }

        var pythonPath = FindPythonExecutable();
        WriteLog($"Python path resolved to: {pythonPath ?? "<none>"}");
        if (string.IsNullOrWhiteSpace(pythonPath))
        {
            return new BackendLaunchResult(false, "Python 3 was not found on this PC.");
        }

        var backendRoot = ResolveBackendRoot();
        WriteLog($"Backend root resolved to: {backendRoot}");
        var dependencyResult = await EnsureDependenciesInstalledAsync(pythonPath, backendRoot, cancellationToken);
        if (!dependencyResult.IsSuccess)
        {
            WriteLog($"Dependency check failed: {dependencyResult.Message}");
            return dependencyResult;
        }

        if (_backendProcess is null || _backendProcess.HasExited)
        {
            _backendProcess = StartBackendProcess(pythonPath, backendRoot);
            WriteLog($"Started backend process with PID {_backendProcess.Id}.");
        }

        var deadline = DateTimeOffset.UtcNow.AddSeconds(30);
        while (DateTimeOffset.UtcNow < deadline)
        {
            cancellationToken.ThrowIfCancellationRequested();
            if (await IsBackendReachableAsync(cancellationToken))
            {
                WriteLog("Backend became reachable.");
                return new BackendLaunchResult(true, "Local dashboard is running inside the desktop app.");
            }

            await Task.Delay(1000, cancellationToken);
        }

        WriteLog("Backend did not become reachable before timeout.");
        return new BackendLaunchResult(false, "The local service did not start within 30 seconds.");
    }

    private async Task<bool> IsBackendReachableAsync(CancellationToken cancellationToken)
    {
        try
        {
            using var response = await _httpClient.GetAsync(SummaryUrl, cancellationToken);
            return response.IsSuccessStatusCode;
        }
        catch
        {
            return false;
        }
    }

    private static string? FindPythonExecutable()
    {
        // Use the raw environment variable to bypass MSIX folder virtualization
        // which redirects GetFolderPath(LocalApplicationData) to the package's
        // private directory where Python is not installed.
        var localAppData = Environment.GetEnvironmentVariable("LOCALAPPDATA")
            ?? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);

        var candidates = new[]
        {
            Path.Combine(localAppData, "Programs", "Python", "Python313", "python.exe"),
            Path.Combine(localAppData, "Programs", "Python", "Python312", "python.exe"),
            Path.Combine(localAppData, "Programs", "Python", "Python311", "python.exe"),
            @"C:\Python313\python.exe",
            @"C:\Python312\python.exe",
            @"C:\Python311\python.exe",
        };

        foreach (var candidate in candidates)
        {
            if (File.Exists(candidate))
            {
                return candidate;
            }
        }

        // Search PATH directly — more reliable than where.exe inside an MSIX container.
        var pathDirs = Environment.GetEnvironmentVariable("PATH")?.Split(Path.PathSeparator) ?? [];
        foreach (var exe in new[] { "python.exe", "py.exe" })
        {
            foreach (var dir in pathDirs)
            {
                try
                {
                    var fullPath = Path.Combine(dir, exe);
                    if (File.Exists(fullPath))
                    {
                        return fullPath;
                    }
                }
                catch
                {
                    // Skip invalid PATH entries.
                }
            }
        }

        return null;
    }

    private static string ResolveBackendRoot()
    {
        var baseDirectory = AppContext.BaseDirectory;
        var directAppDirectory = Path.Combine(baseDirectory, "app");
        if (Directory.Exists(directAppDirectory))
        {
            return baseDirectory;
        }

        var parent = Directory.GetParent(baseDirectory);
        while (parent is not null)
        {
            if (Directory.Exists(Path.Combine(parent.FullName, "app")))
            {
                return parent.FullName;
            }

            parent = parent.Parent;
        }

        return baseDirectory;
    }

    private async Task<BackendLaunchResult> EnsureDependenciesInstalledAsync(
        string pythonPath,
        string backendRoot,
        CancellationToken cancellationToken)
    {
        var importCheck = await RunProcessAsync(
            pythonPath,
            "-c \"import fastapi, uvicorn, jinja2, psutil\"",
            backendRoot,
            cancellationToken);
        WriteLog($"Dependency import check exit code: {importCheck}");

        if (importCheck == 0)
        {
            return new BackendLaunchResult(true, "Local Python dependencies are ready.");
        }

        var requirementsPath = Path.Combine(backendRoot, "requirements.txt");
        if (!File.Exists(requirementsPath))
        {
            return new BackendLaunchResult(false, "requirements.txt was not found next to the packaged backend.");
        }

        var installExitCode = await RunProcessAsync(
            pythonPath,
            $"-m pip install -r \"{requirementsPath}\"",
            backendRoot,
            cancellationToken);
        WriteLog($"Dependency install exit code: {installExitCode}");

        return installExitCode == 0
            ? new BackendLaunchResult(true, "Installed Python dependencies for the local dashboard.")
            : new BackendLaunchResult(false, "Failed to install the local Python dependencies needed by the dashboard.");
    }

    private Process StartBackendProcess(string pythonPath, string backendRoot)
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = pythonPath,
            Arguments = "-m uvicorn app.main:app --host 127.0.0.1 --port 8081",
            WorkingDirectory = backendRoot,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };

        return Process.Start(startInfo)
            ?? throw new InvalidOperationException("Could not start the local backend process.");
    }

    private static async Task<int> RunProcessAsync(
        string fileName,
        string arguments,
        string workingDirectory,
        CancellationToken cancellationToken)
    {
        using var process = new Process
        {
            StartInfo = new ProcessStartInfo
            {
                FileName = fileName,
                Arguments = arguments,
                WorkingDirectory = workingDirectory,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
            },
        };

        process.Start();
        await process.WaitForExitAsync(cancellationToken);
        return process.ExitCode;
    }

    public void Dispose()
    {
        _httpClient.Dispose();
        if (_backendProcess is { HasExited: false })
        {
            try
            {
                _backendProcess.Kill(entireProcessTree: true);
            }
            catch
            {
                // Ignore shutdown failures on app close.
            }
        }
        _backendProcess?.Dispose();
    }

    private static void WriteLog(string message)
    {
        try
        {
            // Write to LocalApplicationData (writable even in MSIX context)
            // instead of AppContext.BaseDirectory which is read-only under
            // Program Files\WindowsApps.
            var logDir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "ModelInventoryAgent");
            Directory.CreateDirectory(logDir);
            var path = Path.Combine(logDir, "backend-launcher.log");
            File.AppendAllText(path, $"[{DateTime.Now:O}] {message}{Environment.NewLine}");
        }
        catch
        {
            // Ignore logging failures.
        }
    }
}

internal sealed record BackendLaunchResult(bool IsSuccess, string Message);
