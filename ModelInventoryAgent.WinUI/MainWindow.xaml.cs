using Microsoft.UI.Xaml;
using Windows.System;

namespace ModelInventoryAgent.WinUI;

public sealed partial class MainWindow : Window
{
    private readonly BackendLauncher _backendLauncher = new();
    private readonly Uri _dashboardUri = new("http://127.0.0.1:8081/");

    public MainWindow()
    {
        InitializeComponent();
        Title = "Local Model Inventory Agent";
        Closed += MainWindow_Closed;
        _ = EnsureDashboardReadyAsync();
    }

    private async Task EnsureDashboardReadyAsync()
    {
        StatusText.Text = "Checking the local backend and model inventory service...";
        var result = await _backendLauncher.EnsureBackendRunningAsync();
        StatusText.Text = result.Message;
        DashboardUrlText.Text = _dashboardUri.ToString();

        if (!result.IsSuccess)
        {
            DashboardUrlText.Text = "Backend unavailable";
        }
    }

    private async void RefreshButton_Click(object sender, RoutedEventArgs e)
    {
        StatusText.Text = "Refreshing dashboard...";
        await EnsureDashboardReadyAsync();
    }

    private async void OpenInBrowserButton_Click(object sender, RoutedEventArgs e)
    {
        await Launcher.LaunchUriAsync(_dashboardUri);
    }

    private void MainWindow_Closed(object sender, WindowEventArgs args)
    {
        _backendLauncher.Dispose();
    }
}
