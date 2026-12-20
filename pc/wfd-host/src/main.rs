use std::collections::{HashMap, HashSet};
use std::env;
use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use windows::core::HSTRING;
use windows::Devices::Enumeration::{
    DeviceInformation, DeviceInformationCustomPairing, DevicePairingKinds,
    DevicePairingProtectionLevel, DevicePairingRequestedEventArgs, DevicePairingResultStatus,
};
use windows::Devices::WiFiDirect::{
    WiFiDirectAdvertisementListenStateDiscoverability,
    WiFiDirectAdvertisementPublisher,
    WiFiDirectAdvertisementPublisherStatus,
    WiFiDirectConfigurationMethod,
    WiFiDirectConnectionListener,
    WiFiDirectConnectionParameters,
    WiFiDirectConnectionRequest,
    WiFiDirectConnectionRequestedEventArgs,
    WiFiDirectConnectionStatus,
    WiFiDirectDevice,
};
use windows::Foundation::TypedEventHandler;
use windows::Networking::Connectivity::NetworkInformation;
use windows::Networking::NetworkOperators::{NetworkOperatorTetheringManager, TetheringOperationalState};
use windows::Security::Credentials::PasswordCredential;
use windows::Win32::System::Registry::{RegCloseKey, RegOpenKeyExW, HKEY, HKEY_LOCAL_MACHINE, KEY_READ};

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
            "--hotspot-state" => {
                query(hotspot_state());
                return;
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

/// 从设备编号里取出 MAC（形如 aa:bb:cc:dd:ee:ff）。
fn mac_of(id: &str) -> Option<String> {
    id.as_bytes()
        .windows(17)
        .rev()
        .find(|w| {
            w.iter().enumerate().all(|(i, c)| {
                if i % 3 == 2 { matches!(c, b':' | b'-') } else { c.is_ascii_hexdigit() }
            })
        })
        .map(|w| String::from_utf8_lossy(w).replace('-', ":").to_ascii_lowercase())
}

/// 一次性查询：结果打到 stdout 后退出，失败以退出码 1 表示。
fn query(result: windows::core::Result<()>) {
    if let Err(e) = result {
        emit("ERROR", &[("message", e.to_string())]);
        std::process::exit(1);
    }
}

/// Windows「移动热点」是否开启。注意：查询本身会唤起 icssvc 服务，调用方不要轮询。
fn hotspot_state() -> windows::core::Result<()> {
    let profile = NetworkInformation::GetInternetConnectionProfile()?;
    let mgr = NetworkOperatorTetheringManager::CreateFromConnectionProfile(&profile)?;
    let on = matches!(
        mgr.TetheringOperationalState()?,
        TetheringOperationalState::On | TetheringOperationalState::InTransition
    );
    let ssid = mgr
        .GetCurrentAccessPointConfiguration()
        .and_then(|c| c.Ssid())
        .map(|s| s.to_string())
        .unwrap_or_default();
    emit(
        "HOTSPOT",
        &[
            ("on", on.to_string()),
            ("clients", mgr.ClientCount().unwrap_or(0).to_string()),
            ("ssid", ssid),
        ],
    );
    Ok(())
}

/// 这台手机是否已在 Windows 登记过：登记过的直接接入，没登记过的需要先配对。
///
/// 必须准确：对已登记的手机再发起配对会卡 30 秒，失败后 Windows 还会删掉原有记录，手机从此一直被拒绝。
/// DeviceInformation 的 IsPaired 实测总是 false，FindAllAsync 枚举要 9 秒，所以直接看设备节点。
fn is_registered(mac: &str) -> bool {
    let path = HSTRING::from(format!(r"SYSTEM\CurrentControlSet\Enum\SWD\WIFIDIRECT\{mac}"));
    let mut key = HKEY::default();
    unsafe {
        let ok = RegOpenKeyExW(HKEY_LOCAL_MACHINE, &path, 0, KEY_READ, &mut key).is_ok();
        if ok {
            let _ = RegCloseKey(key);
        }
        ok
    }
}

/// 用按键方式（PBC，与手机端一致）配对，让 Windows 保存这台手机，之后它才能直接重连。
fn pair_device(info: &DeviceInformation) -> windows::core::Result<String> {
    let custom = info.Pairing()?.Custom()?;
    let handler = TypedEventHandler::<DeviceInformationCustomPairing, DevicePairingRequestedEventArgs>::new(
        |_sender, args| {
            if let Some(args) = args.as_ref() {
                args.Accept()?;
            }
            Ok(())
        },
    );
    let token = custom.PairingRequested(&handler)?;
    let result = (|| {
        let params = WiFiDirectConnectionParameters::new()?;
        params.SetGroupOwnerIntent(15)?;
        let methods = params.PreferenceOrderedConfigurationMethods()?;
        methods.Clear()?;
        methods.Append(WiFiDirectConfigurationMethod::PushButton)?;
        let status = custom
            .PairWithProtectionLevelAndSettingsAsync(
                DevicePairingKinds::ConfirmOnly,
                DevicePairingProtectionLevel::Default,
                &params,
            )?
            .get()?
            .Status()?;
        Ok(match status {
            DevicePairingResultStatus::Paired => "Paired".to_string(),
            DevicePairingResultStatus::AlreadyPaired => "AlreadyPaired".to_string(),
            other => format!("Failed({})", other.0),
        })
    })();
    let _ = custom.RemovePairingRequested(token);
    result
}

struct PeerState {
    devices: HashMap<String, WiFiDirectDevice>,
    in_flight: HashSet<String>,
}

impl PeerState {
    fn new() -> Self {
        Self {
            devices: HashMap::new(),
            in_flight: HashSet::new(),
        }
    }
}

fn handle_request(req: WiFiDirectConnectionRequest, state: Arc<Mutex<PeerState>>) {
    let fail = |step: &str, e: windows::core::Error| {
        emit("PEER_FAILED", &[("step", step.to_string()), ("message", e.to_string())]);
    };
    let info = match req.DeviceInformation() {
        Ok(v) => v,
        Err(e) => return fail("info", e),
    };
    let id = match info.Id() {
        Ok(v) => v,
        Err(e) => return fail("id", e),
    };
    let id_str = id.to_string();
    let peer_key = mac_of(&id_str).unwrap_or_else(|| id_str.clone());
    let name = info.Name().map(|s| s.to_string()).unwrap_or_default();

    // 同一台手机上一次请求还在处理时不并行处理第二次：防止 FromIdAsync 超时风暴把另一台已连手机踢断。
    // 必须写日志，否则手机一直重试而电脑端什么都看不到。失败后不再设冷却期，手机下一次重试立即受理。
    {
        if let Ok(mut st) = state.lock() {
            if !st.in_flight.insert(peer_key.clone()) {
                emit("PEER_BUSY", &[("name", name)]);
                drop(req);
                return;
            }
        }
    }

    let registered = is_registered(&peer_key);
    emit(
        "PEER_REQUEST",
        &[
            ("name", name.clone()),
            ("id", peer_key.clone()),
            ("registered", registered.to_string()),
        ],
    );

    if !registered {
        match pair_device(&info) {
            Ok(status) => emit("PEER_PAIRING", &[("name", name.clone()), ("status", status)]),
            Err(e) => fail("pair", e),
        }
        // 配对不成也继续：手机用主 Wi-Fi 连热点时本来就不需要配对
    }

    // 强制保持 PC 作为 Group Owner (intent=15)，避免多设备共存时触发 GO 重新协商踢断其他已连手机
    let conn_result = (|| -> windows::core::Result<WiFiDirectDevice> {
        let params = WiFiDirectConnectionParameters::new()?;
        params.SetGroupOwnerIntent(15)?;
        let methods = params.PreferenceOrderedConfigurationMethods()?;
        methods.Clear()?;
        methods.Append(WiFiDirectConfigurationMethod::PushButton)?;
        WiFiDirectDevice::FromIdAsync2(&id, &params)?.get()
    })();

    match conn_result {
        Ok(dev) => {
            emit("PEER_CONNECTED", &[("name", name), ("id", peer_key.clone())]);
            if let Ok(mut st) = state.lock() {
                st.in_flight.remove(&peer_key);
                // 清理已断开的旧句柄，避免重复句柄堆积
                st.devices.retain(|k, d| {
                    k != &peer_key
                        && d.ConnectionStatus()
                            .map(|s| s == WiFiDirectConnectionStatus::Connected)
                            .unwrap_or(false)
                });
                st.devices.insert(peer_key, dev);
            }
        }
        Err(e) => {
            fail("connect", e);
            if let Ok(mut st) = state.lock() {
                st.in_flight.remove(&peer_key);
            }
        }
    }
    drop(req); // 请求对象必须保留到这里，提前释放等于拒绝连接
}

fn run_host(ssid: &str, password: &str) -> Result<(), String> {
    let publisher = WiFiDirectAdvertisementPublisher::new().map_err(|e| e.to_string())?;
    let listener = WiFiDirectConnectionListener::new().map_err(|e| e.to_string())?;
    let peer_state: Arc<Mutex<PeerState>> = Arc::new(Mutex::new(PeerState::new()));
    let peer_state_cb = Arc::clone(&peer_state);
    let ready = Arc::new(AtomicBool::new(false));
    let ready_cb = Arc::clone(&ready);

    let handler = TypedEventHandler::<WiFiDirectConnectionListener, WiFiDirectConnectionRequestedEventArgs>::new(
        move |_sender, args| {
            if let Some(args) = args.as_ref() {
                match args.GetConnectionRequest() {
                    Ok(req) => {
                        // 组还没建好时不能接受：Windows 会为这台手机另建一个组占住网卡，我们的组就会 Aborted。
                        // 直接拒绝，手机会自动重试。
                        if !ready_cb.load(Ordering::SeqCst) {
                            emit("PEER_EARLY", &[]);
                            drop(req);
                            return Ok(());
                        }
                        // 配对可能要几秒，放到独立线程，避免挡住其他手机的请求
                        let st = Arc::clone(&peer_state_cb);
                        thread::spawn(move || handle_request(req, st));
                    }
                    Err(e) => emit("PEER_FAILED", &[("step", "request".into()), ("message", e.to_string())]),
                }
            }
            Ok(())
        },
    );
    let token = listener.ConnectionRequested(&handler).map_err(|e| e.to_string())?;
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

    ready.store(true, Ordering::SeqCst);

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

    let _ = listener.RemoveConnectionRequested(token);
    if let Ok(mut st) = peer_state.lock() {
        for (_, dev) in st.devices.drain() {
            let _ = dev.Close();
        }
    }
    drop(listener);
    let _ = publisher.Stop();
    let stop_deadline = Instant::now() + Duration::from_millis(1800);
    while Instant::now() < stop_deadline {
        if let Ok(st) = publisher.Status() {
            if st == WiFiDirectAdvertisementPublisherStatus::Stopped
                || st == WiFiDirectAdvertisementPublisherStatus::Aborted
            {
                break;
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
    thread::sleep(Duration::from_millis(150));
    emit("STOPPED", &[]);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::mac_of;

    #[test]
    fn mac_from_both_id_formats() {
        let want = Some("02:aa:bb:cc:dd:ee".to_string());
        assert_eq!(mac_of("WiFiDirect#02:AA:BB:CC:DD:EE"), want);
        assert_eq!(
            mac_of(r"\\?\SWD#WiFiDirect#02:AA:BB:CC:DD:EE#{439b20af-8955-405b-99f0-a62af0c68d43}"),
            want
        );
        assert_eq!(mac_of("WiFiDirect#none"), None);
    }
}
