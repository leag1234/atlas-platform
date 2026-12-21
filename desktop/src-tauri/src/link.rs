//! The window's side of the bridge: the menu, the person's consent, the token asked of the
//! server with the person's own session, and what the bridge says back.

use std::sync::mpsc::Sender;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

/// Set by the bridge itself (not through the window) once the link is fully down.
static DOWN: AtomicBool = AtomicBool::new(true);
use tauri::menu::{MenuItem, MenuItemKind};
use tauri::{AppHandle, Emitter, Manager, Url};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};

use crate::bridge::{self, Bridge, Order, State};
use crate::words::say;

#[derive(Default)]
pub struct Link {
    pub orders: Mutex<Option<Sender<Order>>>,
    pub state: Mutex<Option<State>>,
}

// The link program ships beside the application's executable (Tauri places sidecars there),
// checked against the fingerprint of the version Atlas pins.
// upterm 0.41.1, from its official release (checksums.txt of the release).
pub const UPTERM_SHA256: &[(&str, &str)] = &[
    ("macos-aarch64", "84082358045aef171d9c6888181e82b4b75717e4cceef35b28d7d81e7d188aea"),
    ("windows-x86_64", "8f80b9bfc7be084cb5ba5b8b4ae2b1f59ec490cfd99b93c2fed778a49aa01de8"),
    ("linux-x86_64", "f93d827402b50d7255f318e0bc236868ffb7bb7f5ba9cba28ebbbc7da7c23d33"),
];

pub fn upterm() -> Result<std::path::PathBuf, String> {
    let name = if cfg!(windows) { "upterm.exe" } else { "upterm" };
    let path = std::env::current_exe().map_err(|e| e.to_string())?.with_file_name(name);
    let key = format!("{}-{}", std::env::consts::OS, std::env::consts::ARCH);
    let expected = UPTERM_SHA256.iter().find(|(k, _)| *k == key).map(|(_, v)| *v).ok_or("link_program_missing")?;
    if !bridge::checked(&path, expected) {
        return Err("link_program_altered".into());
    }
    Ok(path)
}

fn server(app: &AppHandle) -> Option<Url> {
    crate::settings::load(app).server.and_then(|s| Url::parse(&s).ok())
}

pub fn show(app: &AppHandle, state: &State) {
    eprintln!("atlas-link {}", serde_json::to_string(state).unwrap_or_default());
    let label = match state {
        State::Off => say("off").to_owned(),
        State::Working { .. } => say("working").to_owned(),
        State::Connected { .. } => format!("✓ {}", say("connected")),
        State::Failed { why } => format!("{} ({why})", say("failed")),
    };
    if let Some(menu) = app.menu() {
        if let Some(MenuItemKind::MenuItem(item)) = menu.get("state") {
            let _ = item.set_text(label);
        }
        let on = !matches!(state, State::Off);
        for (id, enabled) in [("link", !on), ("cut", on), ("forget", true)] {
            if let Some(MenuItemKind::MenuItem(item)) = menu.get(id) {
                let _ = item.set_enabled(enabled);
            }
        }
    }
    let _ = app.emit("atlas-link", state);
    *app.state::<Link>().state.lock().unwrap() = Some(state.clone());
}

/// The one-time token, asked of the server with the session the window signed in with.
fn token(app: &AppHandle) -> Result<(String, String), String> {
    let server = server(app).ok_or("no_server")?;
    let window = app.get_webview_window(crate::MAIN).ok_or("no_window")?;
    let cookies = window.cookies_for_url(server.clone()).map_err(|e| e.to_string())?;
    let cookie = cookies.iter().map(|c| format!("{}={}", c.name(), c.value())).collect::<Vec<_>>().join("; ");
    ask_token(&server, &cookie)
}

/// The token, asked with a session cookie (the window's, or a trial's).
pub fn ask_token(server: &Url, cookie: &str) -> Result<(String, String), String> {
    if cookie.is_empty() {
        return Err("signed_out".into());
    }
    let origin = server.origin().ascii_serialization();
    let name = hostname::get().map(|h| h.to_string_lossy().split('.').next().unwrap_or("computer").to_owned()).unwrap_or_else(|_| "computer".into());
    let reply = ureq::post(server.join("/api/atlas/this-computer").map_err(|e| e.to_string())?.as_str())
        .set("Cookie", &cookie)
        .set("Origin", &origin)
        .set("Sec-Fetch-Site", "same-origin")
        .timeout(std::time::Duration::from_secs(30))
        .send_json(serde_json::json!({ "name": name }));
    let body: serde_json::Value = match reply {
        Ok(r) => r.into_json().map_err(|e| e.to_string())?,
        Err(ureq::Error::Status(401 | 403, _)) => return Err("signed_out".into()),
        Err(ureq::Error::Status(code, r)) => {
            let v: serde_json::Value = r.into_json().unwrap_or_default();
            return Err(v["error"].as_str().map(str::to_owned).unwrap_or_else(|| format!("status {code}")));
        }
        Err(e) => return Err(e.to_string()),
    };
    let given = body["origin"].as_str().ok_or("no_origin")?;
    // The token is only ever sent back to the server that gave it.
    if Url::parse(given).map(|u| u.origin()) != Ok(server.origin()) {
        return Err("origin_mismatch".into());
    }
    Ok((given.to_owned(), body["token"].as_str().ok_or("no_token")?.to_owned()))
}

pub fn start(app: &AppHandle) {
    let link = app.state::<Link>();
    if link.orders.lock().unwrap().is_some() {
        return;
    }
    let Some(server) = server(app) else { return };
    let program = match upterm() {
        Ok(p) => p,
        Err(why) => return show(app, &State::Failed { why }),
    };
    let data = app.path().app_data_dir().map(|d| d.join("link").join(server.host_str().unwrap_or("server"))).unwrap_or_default();
    let folder = dirs::home_dir().unwrap_or_default();
    let reporter = app.clone();
    DOWN.store(false, Ordering::SeqCst);
    let bridge = Bridge::new(data, folder, program, move |state| {
        if matches!(state, State::Off) {
            DOWN.store(true, Ordering::SeqCst);
        }
        let app = reporter.clone();
        let _ = reporter.run_on_main_thread(move || show(&app, &state));
    });
    let asker = app.clone();
    let orders = bridge::spawn(bridge, move || {
        let app = asker.clone();
        std::thread::spawn(move || match token(&app) {
            Ok((origin, token)) => {
                if let Some(tx) = app.state::<Link>().orders.lock().unwrap().as_ref() {
                    let _ = tx.send(Order::Connect { origin, token });
                }
            }
            Err(why) => {
                if why == "signed_out" {
                    app.dialog().message(say("sign_in_first")).kind(MessageDialogKind::Info).show(|_| {});
                }
                stop(&app, false);
                let shown = app.clone();
                let _ = app.run_on_main_thread(move || show(&shown, &State::Failed { why }));
            }
        });
    });
    *link.orders.lock().unwrap() = Some(orders);
}

/// On quit: the link ends before the application does (at most a few seconds).
pub fn stop_and_wait(app: &AppHandle) {
    stop(app, false);
    for _ in 0..80 {
        if DOWN.load(Ordering::SeqCst) {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
}

pub fn stop(app: &AppHandle, forget: bool) {
    if let Some(tx) = app.state::<Link>().orders.lock().unwrap().take() {
        let _ = tx.send(if forget { Order::Forget } else { Order::Stop });
    }
}

/// Asked once: the person agrees, in a window of this system, to relate this computer.
pub fn consent_then_start(app: &AppHandle) {
    let handle = app.clone();
    app.dialog()
        .message(say("consent"))
        .title(say("consent_title"))
        .kind(MessageDialogKind::Info)
        .buttons(MessageDialogButtons::OkCancelCustom(say("yes").into(), say("no").into()))
        .show(move |yes| {
            if yes {
                let mut kept = crate::settings::load(&handle);
                kept.linked = true;
                let _ = crate::settings::save(&handle, &kept);
                start(&handle);
            }
        });
}

pub fn item(app: &AppHandle, id: &str, text: &str, enabled: bool) -> tauri::Result<MenuItem<tauri::Wry>> {
    MenuItem::with_id(app, id, text, enabled, None::<&str>)
}
