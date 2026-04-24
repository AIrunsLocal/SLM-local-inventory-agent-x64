using System.Diagnostics;
using System.Net.Http;

namespace ModelInventoryAgent.WinUI;

internal sealed class BackendLauncher : IDisposable
{
    private const string SummaryUrl = "http://127.0.0.1:8081/api/summary";

    private readonly HttpClient _httpClient = new()
    {
        Timeout = TimeSpan.FromSeconds(2),
    };

    private readonly SemaphoreSlim _launchGuard = new(1, 1);
    private Process? _backendProcess;

    public async Task<BackendLaunchResult> EnsureBackendRunningAsync(
        IProgress<string>? progress = null,
        CancellationToken cancellationToken = default)
    {
        if (!_launchGuard.Wait(0))
        {
            return new BackendLaunchResult(false, "A launch check is already in progress.");
        }

        try
        {
            return await EnsureBackendRunningCoreAsync(progress, cancellationToken);
        }
        finally
        {
            _launchGuard.Release();
        }
    }

    private async Task<BackendLaunchResult> EnsureBackendRunningCoreAsync(
        IProgress<string>? progress,
        CancellationToken cancellationToken)
    {
        WriteLog("EnsureBackendRunningAsync invoked.");
        progress?.Report("Checking if the backend is already running…");

        if (await IsBackendReachableAsync(cancellationToken))
        {
            WriteLog("Backend already reachable.");
            return new BackendLaunchResult(true, "Local dashboard is ready.");
        }

        progress?.Report("Locating Python…");
        var pythonPath = await FindBestPythonAsync(cancellationToken);
        WriteLog($"Python path resolved to: {pythonPath ?? "<none>"}");
        if (string.IsNullOrWhiteSpace(pythonPath))
        {
            return new BackendLaunchResult(false, "Python 3 was not found on this PC.");
        }

        var backendRoot = ResolveBackendRoot();
        WriteLog($"Backend root resolved to: {backendRoot}");

        progress?.Report("Checking Python dependencies…");
        var dependencyResult = await EnsureDependenciesInstalledAsync(pythonPath, backendRoot, progress, cancellationToken);
        if (!dependencyResult.IsSuccess)
        {
            WriteLog($"Dependency check failed: {dependencyResult.Message}");
            return dependencyResult;
        }

        progress?.Report("Starting the backend service…");
        if (_backendProcess is null || _backendProcess.HasExited)
        {
            _backendProcess = StartBackendProcess(pythonPath, backendRoot);
            WriteLog($"Started backend process with PID {_backendProcess.Id}.");
        }

        progress?.Report("Waiting for the backend to become reachable…");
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

    public async Task<bool> IsBackendReachableAsync(CancellationToken cancellationToken = default)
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

    private async Task<string?> FindBestPythonAsync(CancellationToken cancellationToken)
    {
        var candidates = FindAllPythonCandidates();
        WriteLog($"Python candidates found: {candidates.Count}");
        foreach (var c in candidates)
        {
            WriteLog($"  candidate: {c}");
        }

        // Prefer the first candidate that already has the required packages.
        foreach (var candidate in candidates)
        {
            var exitCode = await RunProcessAsync(
                candidate,
                "-c \"import fastapi, uvicorn, jinja2, psutil\"",
                Environment.CurrentDirectory,
                cancellationToken);

            if (exitCode == 0)
            {
                WriteLog($"Candidate with deps ready: {candidate}");
                return candidate;
            }
        }

        // No candidate has deps; return the first available Python and let
        // EnsureDependenciesInstalledAsync handle pip install.
        return candidates.Count > 0 ? candidates[0] : null;
    }

    private static List<string> FindAllPythonCandidates()
    {
        // Use the raw environment variable to bypass MSIX folder virtualization
        // which redirects GetFolderPath(LocalApplicationData) to the package's
        // private directory where Python is not installed.
        var localAppData = Environment.GetEnvironmentVariable("LOCALAPPDATA")
            ?? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);

        var wellKnownPaths = new[]
        {
            Path.Combine(localAppData, "Programs", "Python", "Python312", "python.exe"),
            Path.Combine(localAppData, "Programs", "Python", "Python313", "python.exe"),
            Path.Combine(localAppData, "Programs", "Python", "Python311", "python.exe"),
            @"C:\Python312\python.exe",
            @"C:\Python313\python.exe",
            @"C:\Python311\python.exe",
        };

        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var results = new List<string>();

        foreach (var candidate in wellKnownPaths)
        {
            if (File.Exists(candidate) && seen.Add(Path.GetFullPath(candidate)))
            {
                results.Add(candidate);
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
                    if (File.Exists(fullPath) && seen.Add(Path.GetFullPath(fullPath)))
                    {
                        results.Add(fullPath);
                    }
                }
                catch
                {
                    // Skip invalid PATH entries.
                }
            }
        }

        return results;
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
        IProgress<string>? progress,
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
        WriteLog($"Looking for requirements at: {requirementsPath} (exists: {File.Exists(requirementsPath)})");
        if (!File.Exists(requirementsPath))
        {
            return new BackendLaunchResult(false, "requirements.txt was not found next to the packaged backend.");
        }

        progress?.Report("Installing Python packages (this may take a minute on first launch)…");
        WriteLog("Starting pip install…");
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
        // When the package directory is read-only (e.g. inside Program Files\WindowsApps),
        // redirect the Python data directory to a writable location.
        var dataDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "ModelInventoryAgent", "data");
        Directory.CreateDirectory(dataDir);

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
        startInfo.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
        startInfo.Environment["MODEL_INVENTORY_DATA_DIR"] = dataDir;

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
        // Drain stdout/stderr to prevent deadlocks when the output buffer fills.
        var stdoutTask = process.StandardOutput.ReadToEndAsync(cancellationToken);
        var stderrTask = process.StandardError.ReadToEndAsync(cancellationToken);
        await process.WaitForExitAsync(cancellationToken);
        await Task.WhenAll(stdoutTask, stderrTask);
        return process.ExitCode;
    }

    public void Dispose()
    {
        _httpClient.Dispose();
        _launchGuard.Dispose();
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
