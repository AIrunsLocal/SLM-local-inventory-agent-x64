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
        StatusIndicator.Text = "⏳  Checking backend…";
        RefreshButton.IsEnabled = false;
        OpenDashboardButton.IsEnabled = false;

        var progress = new Progress<string>(step =>
        {
            StatusText.Text = step;
        });

        var result = await _backendLauncher.EnsureBackendRunningAsync(progress);

        RefreshButton.IsEnabled = true;

        if (result.IsSuccess)
        {
            StatusIndicator.Text = "✅  Backend ready";
            StatusText.Text = result.Message;
            DashboardUrlText.Text = _dashboardUri.ToString();
            OpenDashboardButton.IsEnabled = true;
        }
        else
        {
            StatusIndicator.Text = "❌  Backend unavailable";
            StatusText.Text = result.Message;
            DashboardUrlText.Text = "";
            OpenDashboardButton.IsEnabled = false;
        }
    }

    private async void RefreshButton_Click(object sender, RoutedEventArgs e)
    {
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
