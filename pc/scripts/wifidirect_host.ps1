param(
    [string]$Ssid = "DIRECT-DA-DirectADB",
    [string]$Password = "DirectADB88",
    [switch]$TestOnly
)

$ErrorActionPreference = "Stop"

function Emit-Event([string]$Type, [hashtable]$Data = @{}) {
    $payload = @{ type = $Type }
    foreach ($k in $Data.Keys) {
        $payload[$k] = $Data[$k]
    }
    $json = $payload | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

$publisher = $null
try {
    $null = [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher, Windows.Devices.WiFiDirect, ContentType=WindowsRuntime]
    $null = [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementListenStateDiscoverability, Windows.Devices.WiFiDirect, ContentType=WindowsRuntime]
    $null = [Windows.Security.Credentials.PasswordCredential, Windows.Security.Credentials, ContentType=WindowsRuntime]

    if (-not $Ssid.StartsWith("DIRECT-")) {
        $Ssid = "DIRECT-DA-$Ssid"
    }
    if ($Password.Length -lt 8) {
        $Password = $Password.PadRight(8, '8')
    }

    $publisher = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
    $publisher.Advertisement.IsAutonomousGroupOwnerEnabled = $true
    $publisher.Advertisement.ListenStateDiscoverability = [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementListenStateDiscoverability]::Normal

    $legacy = $publisher.Advertisement.LegacySettings
    $legacy.IsEnabled = $true
    $legacy.Ssid = $Ssid
    $cred = New-Object Windows.Security.Credentials.PasswordCredential
    $cred.Password = $Password
    $legacy.Passphrase = $cred

    $publisher.Start()

    $deadline = (Get-Date).AddSeconds(8)
    while ($publisher.Status.ToString() -ne "Started" -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 150
    }

    $lastStatus = $publisher.Status.ToString()
    if ($lastStatus -eq "Started") {
        Emit-Event "READY" @{
            ssid = $legacy.Ssid
            password = $legacy.Passphrase.Password
            status = $lastStatus
        }
    } else {
        Emit-Event "ERROR" @{
            message = "Wi-Fi Direct failed to enter Started state, current status: $lastStatus"
        }
        exit 1
    }

    if ($TestOnly) {
        Start-Sleep -Seconds 1
        exit 0
    }

    while ($true) {
        Start-Sleep -Milliseconds 500
        $curStatus = $publisher.Status.ToString()
        if ($curStatus -ne $lastStatus) {
            $lastStatus = $curStatus
            Emit-Event "STATUS" @{ status = $curStatus }
            if ($curStatus -eq "Aborted" -or $curStatus -eq "Stopped") {
                break
            }
        }
    }
}
catch {
    Emit-Event "ERROR" @{ message = $_.Exception.Message }
    exit 1
}
finally {
    if ($publisher) {
        try { $publisher.Stop() } catch {}
    }
    Emit-Event "STOPPED" @{}
}
