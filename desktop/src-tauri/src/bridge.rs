//! The bridge: this computer, related to the person's Atlas server, so that Atlas can act here.
//!
//! Atlas's own loop runs on the server. This only dials out to the server's relay with upterm
//! (Apache-2.0, the program Atlas already uses for connected computers), lets in this computer's
//! Atlas key alone, and starts each command in the protection of this system (shell.rs).

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, Sender};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub const SESSION: &str = "atlas-desktop";

/// What the window shows of the bridge.
#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum State {
    Off,
    Working { what: String },
    Connected { folder: String },
    Failed { why: String },
}

/// What the window asks of the bridge.
pub enum Order {
    Connect { origin: String, token: String },
    Stop,
    Forget,
}

#[derive(Serialize, Deserialize, Clone)]
struct Machine {
    origin: String,
    machine: String,
    machine_id: String,
    relay_url: String,
    relay_known_host: String,
    guest_key: String,
    /// The server drives this computer through the application's own helper.
    #[serde(default)]
    native: bool,
}

#[derive(Debug)]
pub struct Problem(pub String);
impl<E: std::fmt::Display> From<E> for Problem {
    fn from(e: E) -> Self {
        Problem(e.to_string())
    }
}

pub struct Bridge {
    pub data: PathBuf,
    pub folder: PathBuf,
    pub upterm: PathBuf,
    report: Box<dyn Fn(State) + Send>,
    helpers: Vec<Child>,
    env: Vec<(String, String)>,
}

pub fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

fn post(url: &str, body: &Value) -> Result<(u16, Value), Problem> {
    let reply = ureq::post(url)
        .set("User-Agent", concat!("AtlasDesktop/", env!("CARGO_PKG_VERSION")))
        .timeout(Duration::from_secs(95))
        .send_json(body.clone());
    match reply {
        Ok(r) => Ok((r.status(), r.into_json().unwrap_or(Value::Null))),
        Err(ureq::Error::Status(code, r)) => Ok((code, r.into_json().unwrap_or(Value::Null))),
        Err(e) => Err(Problem(format!("network: {e}"))),
    }
}

impl Bridge {
    pub fn new(data: PathBuf, folder: PathBuf, upterm: PathBuf, report: impl Fn(State) + Send + 'static) -> Self {
        let _ = std::fs::create_dir_all(&data);
        Bridge { data, folder, upterm, report: Box::new(report), helpers: vec![], env: vec![] }
    }

    fn tell(&self, state: State) {
        (self.report)(state)
    }

    fn machine(&self) -> Option<Machine> {
        serde_json::from_slice(&std::fs::read(self.data.join("machine.json")).ok()?).ok()
    }

    /// This computer's own key: it signs each announce, so the relay knows it is this computer.
    fn key(&self) -> Result<ssh_key::PrivateKey, Problem> {
        let path = self.data.join("host_ed25519");
        if let Ok(text) = std::fs::read_to_string(&path) {
            return Ok(ssh_key::PrivateKey::from_openssh(text)?);
        }
        let key = ssh_key::PrivateKey::random(&mut ssh_key::rand_core::OsRng, ssh_key::Algorithm::Ed25519)?;
        key.write_openssh_file(&path, ssh_key::LineEnding::LF)?;
        std::fs::write(path.with_extension("pub"), key.public_key().to_openssh()? + "\n")?;
        Ok(key)
    }

    fn enrol(&self, origin: &str, token: &str) -> Result<(), Problem> {
        let key = self.key()?;
        let mut body = json!({
            "token": token,
            "host_key": key.public_key().to_openssh()?,
            "user": whoami(),
            "os": os_name(),
            "arch": std::env::consts::ARCH,
            // Forward slashes on Windows (C:/Users/ada/orbit), as the shell Atlas uses there reads it.
            "work_root": self.folder.to_string_lossy().replace('\\', "/"),
            // The server drives this computer through the application's own commands, without Python.
            "agent": "atlas-desktop",
        });
        let url = format!("{origin}/api/atlas/connect/enrol");
        let (mut code, mut m) = post(&url, &body)?;
        // A server that predates the field refuses it before using the token: Mac and Linux
        // computers then work with the server's script helper (it needs Python 3).
        if code == 422 || m["error"] == "invalid_request" {
            if os_name() == "windows" {
                return Err(Problem("server_too_old".into()));
            }
            eprintln!("atlas-link enrol: the server refused the native helper ({code} {}), script helper used", m["error"]);
            body.as_object_mut().map(|o| o.remove("agent"));
            (code, m) = post(&url, &body)?;
        }
        if code != 200 {
            return Err(Problem(m["error"].as_str().unwrap_or("enrol refused").to_owned()));
        }
        let field = |k: &str| m[k].as_str().map(str::to_owned).ok_or_else(|| Problem(format!("enrol: no {k}")));
        let machine = Machine {
            origin: origin.to_owned(),
            machine: field("machine")?,
            machine_id: field("machine_id")?,
            relay_url: field("relay_url")?,
            relay_known_host: field("relay_known_host")?,
            guest_key: field("guest_key")?,
            native: body.get("agent").is_some(),
        };
        std::fs::write(self.data.join("guest.pub"), format!("{}\n", machine.guest_key))?;
        std::fs::write(self.data.join("known_hosts"), format!("{}\n", machine.relay_known_host))?;
        std::fs::write(self.data.join("machine.json"), serde_json::to_vec(&machine)?)?;
        Ok(())
    }

    /// Tells the server which relay session is this computer's ("-" when it ends), signed.
    fn announce(&self, user: &str) -> Result<(u16, Value), Problem> {
        let m = self.machine().ok_or_else(|| Problem("not enrolled".into()))?;
        let message = format!("atlas-connect-v1\n{}\n{}\n{}\n", m.machine_id, user, now());
        let signature = self.key()?.sign("atlas-connect", ssh_key::HashAlg::Sha512, message.as_bytes())?;
        post(
            &format!("{}/api/atlas/connect/announce", m.origin),
            &json!({"machine": m.machine, "message": message, "signature": signature.to_pem(ssh_key::LineEnding::LF)?}),
        )
    }

    fn upterm_cmd(&self) -> Command {
        let mut c = Command::new(&self.upterm);
        c.envs(self.env.iter().cloned());
        // upterm keeps its session socket in XDG_RUNTIME_DIR. A session started through su or
        // runuser keeps another user's folder there, which upterm cannot write: use our own.
        #[cfg(target_os = "linux")]
        {
            let usable = std::env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from).is_some_and(|d| {
                let probe = d.join(format!(".atlas-{}", std::process::id()));
                let ok = std::fs::write(&probe, b"").is_ok();
                let _ = std::fs::remove_file(&probe);
                ok
            });
            if !usable {
                // A socket path is limited to about 100 bytes, and the data folder can be deep:
                // use a short private folder under /tmp, owned by this user and closed to others.
                use std::os::unix::fs::{MetadataExt, PermissionsExt};
                let uid = std::fs::metadata(&self.data).map(|m| m.uid()).unwrap_or(0);
                let own = std::env::temp_dir().join(format!("atlas-run-{uid}"));
                let _ = std::fs::create_dir(&own);
                let ours = std::fs::symlink_metadata(&own).is_ok_and(|m| m.is_dir() && m.uid() == uid);
                if ours {
                    let _ = std::fs::set_permissions(&own, PermissionsExt::from_mode(0o700));
                    c.env("XDG_RUNTIME_DIR", own);
                }
            }
        }
        c.stdin(Stdio::null());
        c
    }

    fn start(&mut self) -> Result<(), Problem> {
        let m = self.machine().ok_or_else(|| Problem("not enrolled".into()))?;
        self.tell(State::Working { what: "connect".into() });
        if self.helpers.is_empty() {
            self.env = crate::shell::prepare(&self.data, &self.folder, &mut self.helpers)?;
        }
        let _ = self.upterm_cmd().args(["session", "stop", SESSION]).output();
        let key = self.data.join("host_ed25519");
        let mut answer = None;
        for _ in 0..10 {
            // Right after a first connection, the relay reloads its list of computers.
            let out = self
                .upterm_cmd()
                .args(["host", "--server", &m.relay_url, "--private-key"])
                .arg(&key)
                .arg("--known-hosts")
                .arg(self.data.join("known_hosts"))
                .arg("--authorized-keys")
                .arg(self.data.join("guest.pub"))
                .args(["--allow-exec", "--allow-sftp", "--no-forwarding", "--accept", "--detach", "-o", "json", "--name", SESSION])
                .args(crate::shell::forced())
                .arg("--")
                .args(crate::shell::keepalive())
                .output()?;
            if out.status.success() {
                answer = Some(out.stdout);
                break;
            }
            answer = None;
            std::thread::sleep(Duration::from_secs(3));
        }
        let answer = answer.ok_or_else(|| Problem("relay refused the connection".into()))?;
        let info: Value = serde_json::from_slice(&answer)?;
        let user = info["sshConfig"]
            .as_str()
            .and_then(|c| c.lines().find_map(|l| l.trim().strip_prefix("User ").map(str::trim)))
            .ok_or_else(|| Problem("relay: no session user".into()))?
            .to_owned();
        let (code, reply) = self.announce(&user)?;
        eprintln!("atlas-link announce {code} {}", reply);
        if matches!(code, 400 | 404 | 410) {
            let _ = std::fs::remove_file(self.data.join("machine.json"));
            return Err(Problem("forgotten".into()));
        }
        if code != 200 {
            return Err(Problem(reply["error"].as_str().unwrap_or("announce refused").to_owned()));
        }
        self.tell(State::Connected { folder: self.folder.to_string_lossy().into_owned() });
        Ok(())
    }

    fn alive(&self) -> bool {
        self.upterm_cmd().args(["session", "info", SESSION]).output().is_ok_and(|o| o.status.success())
    }

    fn stop(&mut self, forget: bool) {
        let _ = self.upterm_cmd().args(["session", "stop", SESSION]).output();
        if self.machine().is_some() {
            let _ = self.announce("-");
        }
        for mut child in self.helpers.drain(..) {
            let _ = child.kill();
        }
        crate::shell::clean(&self.data);
        if forget {
            for name in ["machine.json", "guest.pub", "known_hosts", "host_ed25519", "host_ed25519.pub"] {
                let _ = std::fs::remove_file(self.data.join(name));
            }
        }
        self.tell(State::Off);
    }

    /// The bridge's life: relates, then keeps the relation until told to stop.
    pub fn run(mut self, orders: Receiver<Order>, needs_token: impl Fn() + Send + 'static) {
        let mut wait = 5u64;
        loop {
            // Not enrolled yet, or enrolled with a server that did not know the native helper:
            // enrol (again) with a fresh token, so an updated server drives it natively.
            if !self.machine().is_some_and(|m| m.native) {
                self.tell(State::Working { what: "token".into() });
                needs_token();
                match orders.recv() {
                    Ok(Order::Connect { origin, token }) => {
                        self.tell(State::Working { what: "enrol".into() });
                        if let Err(Problem(why)) = self.enrol(&origin, &token) {
                            self.tell(State::Failed { why });
                            return;
                        }
                    }
                    Ok(Order::Stop) | Err(_) => return self.stop(false),
                    Ok(Order::Forget) => return self.stop(true),
                }
            }
            match self.start() {
                Ok(()) => {
                    wait = 5;
                    loop {
                        match orders.recv_timeout(Duration::from_secs(10)) {
                            Ok(Order::Stop) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return self.stop(false),
                            Ok(Order::Forget) => return self.stop(true),
                            Ok(Order::Connect { .. }) => {}
                            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                                if !self.alive() {
                                    break;
                                }
                            }
                        }
                    }
                    self.tell(State::Working { what: "again".into() });
                }
                Err(Problem(why)) => {
                    self.tell(State::Failed { why });
                    match orders.recv_timeout(Duration::from_secs(wait)) {
                        Ok(Order::Stop) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return self.stop(false),
                        Ok(Order::Forget) => return self.stop(true),
                        _ => {}
                    }
                    wait = (wait * 2).min(120);
                }
            }
        }
    }
}

pub fn spawn(bridge: Bridge, needs_token: impl Fn() + Send + 'static) -> Sender<Order> {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || bridge.run(rx, needs_token));
    tx
}

pub fn os_name() -> &'static str {
    match std::env::consts::OS {
        "macos" => "macos",
        "windows" => "windows",
        _ => "linux",
    }
}

fn whoami() -> String {
    std::env::var("USER").or_else(|_| std::env::var("USERNAME")).unwrap_or_else(|_| "person".into())
}

/// The link program shipped with the application, checked against the fingerprint Atlas pins.
pub fn checked(path: &Path, expected: &str) -> bool {
    std::fs::read(path).is_ok_and(|bytes| hex::encode(Sha256::digest(bytes)) == expected)
}
