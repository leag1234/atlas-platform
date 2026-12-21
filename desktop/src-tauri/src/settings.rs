//! What Atlas Desktop keeps between launches: the address of the Atlas server.

use serde::{Deserialize, Serialize};
use std::net::IpAddr;
use tauri::{AppHandle, Manager, Url};

#[derive(Default, Serialize, Deserialize, Clone)]
pub struct Settings {
    pub server: Option<String>,
    /// The person agreed to relate this computer: it is related again at each launch.
    #[serde(default)]
    pub linked: bool,
}

fn file(app: &AppHandle) -> Option<std::path::PathBuf> {
    app.path().app_config_dir().ok().map(|d| d.join("settings.json"))
}

pub fn load(app: &AppHandle) -> Settings {
    file(app)
        .and_then(|f| std::fs::read(f).ok())
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or_default()
}

pub fn save(app: &AppHandle, settings: &Settings) -> std::io::Result<()> {
    let path = file(app).ok_or_else(|| std::io::Error::other("no settings folder"))?;
    std::fs::create_dir_all(path.parent().expect("settings folder"))?;
    let temporary = path.with_extension("json.new");
    std::fs::write(&temporary, serde_json::to_vec_pretty(settings)?)?;
    std::fs::rename(temporary, path)
}

/// An address as a person types it ("atlas.example.org", "https://atlas.example.org/") made
/// into the server's origin. Plain http only on a local network, where certificates are rare.
pub fn normalise(address: &str) -> Result<Url, String> {
    let text = address.trim();
    let text = if text.contains("://") { text.to_owned() } else { format!("https://{text}") };
    let url = Url::parse(&text).map_err(|_| "address".to_owned())?;
    let host = url.host_str().ok_or("address")?.to_owned();
    let local = host == "localhost"
        || host.ends_with(".local")
        || host.ends_with(".lan")
        || host.ends_with(".internal")
        || host.parse::<IpAddr>().is_ok_and(|ip| match ip {
            IpAddr::V4(v4) => v4.is_private() || v4.is_loopback() || v4.is_link_local(),
            IpAddr::V6(v6) => v6.is_loopback() || (v6.segments()[0] & 0xfe00) == 0xfc00,
        });
    match url.scheme() {
        "https" => {}
        "http" if local => {}
        "http" => return Err("insecure".into()),
        _ => return Err("address".into()),
    }
    Url::parse(&url.origin().ascii_serialization()).map_err(|_| "address".into())
}

/// The server answers, and is an Atlas: its health route says so.
pub async fn check(server: &Url) -> Result<(), String> {
    let health = server.join("/health").map_err(|_| "address")?;
    let reply = tauri::async_runtime::spawn_blocking(move || {
        ureq::get(health.as_str()).timeout(std::time::Duration::from_secs(10)).call()
    })
    .await
    .map_err(|_| "unreachable".to_owned())?;
    match reply {
        Ok(_) => Ok(()),
        // An Atlas front door that asks to sign in names itself in its challenge.
        Err(ureq::Error::Status(401, reply))
            if reply.header("www-authenticate").is_some_and(|h| h.contains("Atlas")) => Ok(()),
        Err(ureq::Error::Status(..)) => Err("not_atlas".into()),
        Err(_) => Err("unreachable".into()),
    }
}
