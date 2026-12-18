$ErrorActionPreference = 'Stop'
$data = [Console]::In.ReadToEnd() | ConvertFrom-Json
$appId = 'CyberSecretary.Inbox'

# Register only this app's display name for the current user. Respect Windows settings.
$key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Software\Classes\AppUserModelId\$appId")
try {
    if ($key.GetValue('DisplayName') -ne $data.name) {
        $key.SetValue('DisplayName', [string]$data.name)
    }
} finally {
    $key.Close()
}

$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
# Windows may not know the setting for a new app ID until its first toast.
$setting = $notifier.Setting
if ($null -ne $setting -and $setting.ToString() -ne 'Enabled') { exit 2 }

$xml = [Windows.Data.Xml.Dom.XmlDocument]::new()
$xml.LoadXml('<toast activationType="protocol"><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
$xml.DocumentElement.SetAttribute('launch', [string]$data.url)
$lines = $xml.GetElementsByTagName('text')
$lines.Item(0).InnerText = [string]$data.heading
$lines.Item(1).InnerText = [string]$data.hint
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Group = 'inbox'
$toast.Tag = [string]$data.tag
$notifier.Show($toast)
