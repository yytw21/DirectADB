use std::env;
use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use windows::core::HSTRING;
use windows::Devices::WiFiDirect::{
    WiFiDirectAdvertisementListenStateDiscoverability,
    WiFiDirectAdvertisementPublisher,
    WiFiDirectAdvertisementPublisherStatus,
    WiFiDirectConnectionListener,
    WiFiDirectConnectionRequestedEventArgs,
    WiFiDirectDevice,
};
use windows::Foundation::TypedEventHandler;
use windows::Security::Credentials::PasswordCredential;

fn emit(event_type: &str, fields: &[(&str, String)]) {
    let mut parts = vec![format!(r#""type":"{}""#, escape_json(event_type))];
    for (k, v) in fields {
        parts.push(format!(r#""{}":"{}""#, escape_json(k), escape_json(v)));
    }
    let line = format!("{{{}}}", parts.join(","));
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

fn escape_json(s: &str) -> String {
    s.replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
        .replace('\r', "\\r")
}

fn status_name(st: WiFiDirectAdvertisementPublisherStatus) -> &'static str {
    match st {
        WiFiDirectAdvertisementPublisherStatus::Created => "Created",
        WiFiDirectAdvertisementPublisherStatus::Started => "Started",
        WiFiDirectAdvertisementPublisherStatus::Stopped => "Stopped",
        WiFiDirectAdvertisementPublisherStatus::Aborted => "Aborted",
        _ => "Unknown",
    }
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let mut ssid = String::from("DIRECT-DA-DirectADB");
    let mut password = String::from("DirectADB88");
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--ssid" if i + 1 < args.len() => {
                ssid = args[i + 1].clone();
                i += 2;
            }
            "--password" if i + 1 < args.len() => {
                password = args[i + 1].clone();
                i += 2;
            }
            _ => i += 1,
        }
    }

    if !ssid.starts_with("DIRECT-") {
        ssid = format!("DIRECT-DA-{ssid}");
    }
    while password.len() < 8 {
        password.push('8');
    }

    if let Err(err) = run_host(&ssid, &password) {
        emit("ERROR", &[("message", err)]);
        std::process::exit(1);
    }
}

fn run_host(ssid: &str, password: &str) -> Result<(), String> {
    let publisher = WiFiDirectAdvertisementPublisher::new().map_err(|e| e.to_string())?;
    let listener = WiFiDirectConnectionListener::new().map_err(|e| e.to_string())?;
    let connected_devices: Arc<Mutex<Vec<WiFiDirectDevice>>> = Arc::new(Mutex::new(Vec::new()));
    let connected_devices_cb = Arc::clone(&connected_devices);

    let handler = TypedEventHandler::<WiFiDirectConnectionListener, WiFiDirectConnectionRequestedEventArgs>::new(
        move |_sender, args| {
            if let Some(args) = args.as_ref() {
                if let Ok(req) = args.GetConnectionRequest() {
                    if let Ok(info) = req.DeviceInformation() {
                        let name = info.Name().map(|s| s.to_string()).unwrap_or_default();
                        let id = info.Id().ok();
                        emit("PEER_REQUEST", &[("name", name)]);
                        if let Some(id) = id {
                            if let Ok(op) = WiFiDirectDevice::FromIdAsync(&id) {
                                if let Ok(dev) = op.get() {
                                    emit("PEER_CONNECTED", &[]);
                                    if let Ok(mut list) = connected_devices_cb.lock() {
                                        list.push(dev);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Ok(())
        },
    );
    let _token = listener.ConnectionRequested(&handler).map_err(|e| e.to_string())?;
    let adv = publisher.Advertisement().map_err(|e| e.to_string())?;
    adv.SetIsAutonomousGroupOwnerEnabled(true)
        .map_err(|e| e.to_string())?;
    adv.SetListenStateDiscoverability(WiFiDirectAdvertisementListenStateDiscoverability::Normal)
        .map_err(|e| e.to_string())?;

    let legacy = adv.LegacySettings().map_err(|e| e.to_string())?;
    legacy.SetIsEnabled(true).map_err(|e| e.to_string())?;
    legacy
        .SetSsid(&HSTRING::from(ssid))
        .map_err(|e| e.to_string())?;

    let cred = PasswordCredential::new().map_err(|e| e.to_string())?;
    cred.SetPassword(&HSTRING::from(password))
        .map_err(|e| e.to_string())?;
    legacy.SetPassphrase(&cred).map_err(|e| e.to_string())?;

    publisher.Start().map_err(|e| e.to_string())?;

    let deadline = Instant::now() + Duration::from_secs(8);
    let mut last_status = publisher.Status().map_err(|e| e.to_string())?;
    while last_status != WiFiDirectAdvertisementPublisherStatus::Started
        && Instant::now() < deadline
    {
        thread::sleep(Duration::from_millis(120));
        last_status = publisher.Status().map_err(|e| e.to_string())?;
    }

    if last_status != WiFiDirectAdvertisementPublisherStatus::Started {
        let _ = publisher.Stop();
        return Err(format!(
            "Wi-Fi Direct 未能进入 Started 状态，当前状态: {}",
            status_name(last_status)
        ));
    }

    let actual_ssid = legacy
        .Ssid()
        .map(|s| s.to_string())
        .unwrap_or_else(|_| ssid.to_string());
    let actual_pass = legacy
        .Passphrase()
        .and_then(|c| c.Password())
        .map(|s| s.to_string())
        .unwrap_or_else(|_| password.to_string());

    emit(
        "READY",
        &[
            ("ssid", actual_ssid),
            ("password", actual_pass),
            ("status", status_name(last_status).to_string()),
        ],
    );

    // 监听 stdin EOF（父进程退出时自动关闭）
    let running = Arc::new(AtomicBool::new(true));
    let running_stdin = Arc::clone(&running);
    thread::spawn(move || {
        let mut buf = String::new();
        let stdin = io::stdin();
        loop {
            buf.clear();
            match stdin.read_line(&mut buf) {
                Ok(0) => {
                    running_stdin.store(false, Ordering::SeqCst);
                    break;
                }
                Ok(_) => {
                    if buf.trim().eq_ignore_ascii_case("stop") {
                        running_stdin.store(false, Ordering::SeqCst);
                        break;
                    }
                }
                Err(_) => {
                    running_stdin.store(false, Ordering::SeqCst);
                    break;
                }
            }
        }
    });

    while running.load(Ordering::SeqCst) {
        thread::sleep(Duration::from_millis(400));
        if let Ok(cur) = publisher.Status() {
            if cur != last_status {
                last_status = cur;
                emit("STATUS", &[("status", status_name(cur).to_string())]);
                if cur == WiFiDirectAdvertisementPublisherStatus::Aborted
                    || cur == WiFiDirectAdvertisementPublisherStatus::Stopped
                {
                    break;
                }
            }
        }
    }

    let _ = publisher.Stop();
    emit("STOPPED", &[]);
    Ok(())
}
