//! The native side of Atlas's remote helper: the same JSON protocol as
//! services/runner/remote_process.py, without Python on the computer.
//! The server runs `atlas-bridge probe` or `atlas-bridge helper` (request on stdin)
//! for a computer this application connected; nothing else is accepted.

use base64::{engine::general_purpose::STANDARD as B64, Engine};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MAX_LOG: u64 = 16 * 1024 * 1024;
const MAX_FETCH: u64 = 16 * 1024 * 1024;

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn fail(e: impl std::fmt::Display) -> String {
    e.to_string()
}

fn home() -> PathBuf {
    dirs::home_dir().unwrap_or_else(|| PathBuf::from("."))
}

/// `~/x` and `~` as the person's home; anything else as given.
fn expand(value: &str) -> PathBuf {
    if value == "~" {
        home()
    } else if let Some(rest) = value.strip_prefix("~/") {
        home().join(rest)
    } else {
        PathBuf::from(value)
    }
}

/// A path inside the project, never through a link or outside it.
fn inside(root: &Path, value: &str) -> Result<PathBuf, String> {
    let relative = Path::new(value);
    if relative.is_absolute() || relative.components().any(|c| !matches!(c, Component::Normal(_) | Component::CurDir)) {
        return Err("unsafe_remote_path".into());
    }
    let candidate = root.join(relative);
    let mut walk = candidate.clone();
    while walk != root {
        if walk.symlink_metadata().map(|m| m.file_type().is_symlink()).unwrap_or(false) {
            return Err("unsafe_remote_path".into());
        }
        if !walk.pop() {
            break;
        }
    }
    let real_root = root.canonicalize().map_err(fail)?;
    let mut existing = candidate.clone();
    while !existing.exists() {
        if !existing.pop() {
            break;
        }
    }
    if !existing.canonicalize().map_err(fail)?.starts_with(&real_root) {
        return Err("unsafe_remote_path".into());
    }
    Ok(candidate)
}

fn save(path: &Path, value: &Value) -> Result<(), String> {
    let temporary = path.with_extension("tmp");
    std::fs::write(&temporary, value.to_string()).map_err(fail)?;
    std::fs::rename(&temporary, path).map_err(fail)
}

/// When a process started, from the system: a reused process number never matches.
pub fn identity(pid: u32) -> Option<String> {
    #[cfg(target_os = "macos")]
    unsafe {
        let mut info: libc::proc_bsdinfo = std::mem::zeroed();
        let size = std::mem::size_of::<libc::proc_bsdinfo>() as i32;
        let got = libc::proc_pidinfo(pid as i32, libc::PROC_PIDTBSDINFO, 0, &mut info as *mut _ as *mut libc::c_void, size);
        if got != size {
            return None;
        }
        return Some(format!("{}.{:06}", info.pbi_start_tvsec, info.pbi_start_tvusec));
    }
    #[cfg(target_os = "linux")]
    {
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        return stat.rsplit_once(')')?.1.split_whitespace().nth(19).map(str::to_owned);
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::{CloseHandle, FILETIME};
        use windows_sys::Win32::System::Threading::{GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION};
        unsafe {
            let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
            if handle.is_null() {
                return None;
            }
            let zero = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
            let (mut created, mut exited, mut kernel, mut user) = (zero, zero, zero, zero);
            let ok = GetProcessTimes(handle, &mut created, &mut exited, &mut kernel, &mut user);
            CloseHandle(handle);
            if ok == 0 {
                return None;
            }
            return Some(format!("{}", ((created.dwHighDateTime as u64) << 32) | created.dwLowDateTime as u64));
        }
    }
    #[allow(unreachable_code)]
    None
}

/// Ends a command and every process it started.
fn kill_group(pid: u32) {
    #[cfg(unix)]
    unsafe {
        libc::killpg(pid as i32, libc::SIGKILL);
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill").args(["/T", "/F", "/PID", &pid.to_string()]).stdout(Stdio::null()).stderr(Stdio::null()).status();
    }
}

/// The person's own environment, as a terminal on the computer has it.
fn login_environment() -> Vec<(String, String)> {
    let mut env: Vec<(String, String)> = std::env::vars().collect();
    #[cfg(unix)]
    {
        let shell = std::env::var("SHELL").ok().filter(|s| s.starts_with('/') && !s.contains("Application Support")).unwrap_or_else(|| "/bin/zsh".into());
        let shell = std::env::var("ATLAS_REAL_SHELL").unwrap_or(shell);
        if let Ok(reply) = Command::new(&shell).args(["-lc", "env -0"]).current_dir(home()).stdin(Stdio::null()).stderr(Stdio::null()).output() {
            if reply.status.success() {
                let found: Vec<(String, String)> = reply
                    .stdout
                    .split(|b| *b == 0)
                    .filter_map(|item| {
                        let text = String::from_utf8_lossy(item);
                        let (k, v) = text.split_once('=')?;
                        (!k.is_empty() && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')).then(|| (k.to_owned(), v.to_owned()))
                    })
                    .collect();
                if found.iter().any(|(k, _)| k == "PATH") {
                    env = found;
                }
            }
        }
    }
    env.retain(|(k, _)| !matches!(k.as_str(), "SHLVL" | "ATLAS_SANDBOX"));
    // The application's own commands (its `sudo`) come before the person's.
    if let Ok(first) = std::env::var("ATLAS_PATH_FIRST") {
        let separator = if cfg!(windows) { ";" } else { ":" };
        let path = env.iter().find(|(k, _)| k == "PATH").map(|(_, v)| v.clone()).unwrap_or_default();
        env.retain(|(k, _)| k != "PATH");
        env.push(("PATH".into(), if path.is_empty() { first } else { format!("{first}{separator}{path}") }));
    }
    if !env.iter().any(|(k, _)| k == "LANG") {
        env.push(("LANG".into(), "C.UTF-8".into()));
    }
    for (k, v) in [("GIT_TERMINAL_PROMPT", "0"), ("GIT_EDITOR", "true"), ("GIT_PAGER", "cat"), ("PAGER", "cat")] {
        env.retain(|(key, _)| key != k);
        env.push((k.into(), v.into()));
    }
    env
}

fn write_file(root: &Path, data: &Value) -> Result<Value, String> {
    let path = data["path"].as_str().ok_or("unsafe_remote_path")?;
    let target = inside(root, path)?;
    let relative = target.strip_prefix(root).map_err(fail)?.to_path_buf();
    if relative.as_os_str().is_empty() || relative.components().any(|c| c.as_os_str() == ".git") {
        return Err("unsafe_remote_path".into());
    }
    let content = B64.decode(data["content"].as_str().unwrap_or_default()).map_err(fail)?;
    if content.len() as u64 > MAX_FETCH {
        return Err("remote_write_limit".into());
    }
    let created = !target.exists();
    if target.symlink_metadata().map(|m| m.file_type().is_symlink()).unwrap_or(false) || (target.exists() && !target.is_file()) {
        return Err("unsafe_remote_path".into());
    }
    std::fs::create_dir_all(target.parent().ok_or("unsafe_remote_path")?).map_err(fail)?;
    inside(root, path)?;
    let temporary = target.with_file_name(format!(".{}.atlas-tmp", target.file_name().unwrap_or_default().to_string_lossy()));
    std::fs::write(&temporary, &content).map_err(fail)?;
    if !created {
        if let Ok(meta) = std::fs::metadata(&target) {
            let _ = std::fs::set_permissions(&temporary, meta.permissions());
        }
    }
    std::fs::rename(&temporary, &target).map_err(fail)?;
    Ok(json!({"path": relative.to_string_lossy().replace('\\', "/"), "size_bytes": content.len(), "sha256": hex::encode(Sha256::digest(&content)), "created": created}))
}

fn shell_command(command: &str) -> Command {
    #[cfg(windows)]
    {
        // The POSIX shell shipped with the application (busybox-w32): the same commands and the
        // same command rules as on macOS and Linux.
        let mut c = Command::new(crate::shell::busybox());
        c.args(["sh", "-c", command]);
        c
    }
    #[cfg(unix)]
    {
        let mut c = Command::new("/bin/sh");
        c.args(["-c", command]);
        c
    }
}

/// Runs one command to its end, recording its state; it outlives the connection.
pub fn supervise(request: &str) -> Result<(), String> {
    let data: Value = serde_json::from_str(request).map_err(fail)?;
    let root = expand(data["root"].as_str().unwrap_or_default());
    let state_dir = PathBuf::from(data["state_dir"].as_str().unwrap_or_default());
    let record = state_dir.join("state.json");
    if let Some(write) = data.get("write").filter(|w| w.is_object()) {
        let started = now();
        match write_file(&root, write) {
            Ok(done) => {
                std::fs::write(state_dir.join("output.log"), format!("wrote {} ({} bytes, sha256 {})\n", done["path"].as_str().unwrap_or(""), done["size_bytes"], done["sha256"].as_str().unwrap_or(""))).map_err(fail)?;
                save(&record, &json!({"state": "succeeded", "exit_code": 0, "started_at": started, "ended_at": now()}))?;
            }
            Err(why) => {
                std::fs::write(state_dir.join("output.log"), format!("write refused: {why}\n")).map_err(fail)?;
                save(&record, &json!({"state": "failed", "exit_code": 1, "error": "remote_write_failed", "started_at": started, "ended_at": now()}))?;
            }
        }
        return Ok(());
    }
    let mut env = login_environment();
    if let Ok(dot) = inside(&root, ".atlas/remote.env") {
        if dot.is_file() {
            if std::fs::metadata(&dot).map_err(fail)?.len() > 65536 {
                return Err("remote_env_limit".into());
            }
            for line in std::fs::read_to_string(&dot).map_err(fail)?.lines() {
                if line.trim().is_empty() || line.starts_with('#') {
                    continue;
                }
                let (k, v) = line.split_once('=').ok_or("invalid_remote_env")?;
                if k.is_empty() || !k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') || matches!(k, "LD_PRELOAD" | "LD_LIBRARY_PATH" | "DYLD_INSERT_LIBRARIES") {
                    return Err("invalid_remote_env".into());
                }
                env.retain(|(key, _)| key != k);
                env.push((k.into(), v.into()));
            }
        }
    }
    let cwd = inside(&root, data["cwd"].as_str().unwrap_or("."))?;
    if !cwd.is_dir() {
        return save(&record, &json!({"state": "failed", "exit_code": null, "error": "remote_cwd_unavailable"}));
    }
    let log = std::fs::File::create(state_dir.join("output.log")).map_err(fail)?;
    let mut command = shell_command(data["command"].as_str().unwrap_or_default());
    command.current_dir(&cwd).env_clear().envs(env).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(unix)]
    unsafe {
        use std::os::unix::process::CommandExt;
        command.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0000_0200 | 0x0800_0000); // new process group, no window
    }
    let started = now();
    let mut child = command.spawn().map_err(fail)?;
    let pid = child.id();
    let timeout = data["timeout_s"].as_f64().unwrap_or(1800.0);
    let mut state = json!({"state": "running", "pid": pid, "started_at": started, "exit_code": null, "timeout_s": timeout, "process_start": identity(pid)});
    save(&record, &state)?;
    // Output and errors share one log, in the order they come.
    let shared = std::sync::Arc::new(std::sync::Mutex::new((log, 0u64)));
    let mut readers = Vec::new();
    for stream in [child.stdout.take().map(|s| Box::new(s) as Box<dyn Read + Send>), child.stderr.take().map(|s| Box::new(s) as Box<dyn Read + Send>)].into_iter().flatten() {
        let shared = shared.clone();
        readers.push(std::thread::spawn(move || {
            let mut stream = stream;
            let mut buffer = [0u8; 65536];
            while let Ok(n) = stream.read(&mut buffer) {
                if n == 0 {
                    break;
                }
                let mut guard = shared.lock().unwrap();
                let room = MAX_LOG.saturating_sub(guard.1) as usize;
                let _ = guard.0.write_all(&buffer[..n.min(room)]);
                guard.1 += n as u64;
            }
        }));
    }
    let mut reason = "";
    let code = loop {
        if let Some(status) = child.try_wait().map_err(fail)? {
            break status.code();
        }
        if state_dir.join("cancel").exists() {
            reason = "cancelled";
        } else if now() - started >= timeout {
            reason = "timed_out";
        } else if shared.lock().unwrap().1 > MAX_LOG {
            reason = "output_limit";
        }
        if !reason.is_empty() {
            kill_group(pid);
            let status = child.wait().map_err(fail)?;
            break status.code();
        }
        std::thread::sleep(Duration::from_millis(50));
    };
    // Whatever the command left running in its group ends with it.
    kill_group(pid);
    for reader in readers {
        let _ = reader.join();
    }
    let ended = match reason {
        "cancelled" | "timed_out" => reason,
        _ if !reason.is_empty() || code != Some(0) => "failed",
        _ => "succeeded",
    };
    state["state"] = json!(ended);
    state["exit_code"] = json!(code.unwrap_or(-9));
    state["ended_at"] = json!(now());
    if reason == "output_limit" {
        state["error"] = json!("runner_output_limit");
    }
    save(&record, &state)
}

fn fetch(root: &Path, pattern: &str) -> Result<Value, String> {
    inside(root, pattern)?;
    let mut files = Vec::new();
    let mut size = 0u64;
    let full = root.join(pattern);
    for entry in glob::glob(&full.to_string_lossy()).map_err(fail)?.flatten() {
        let relative = entry.strip_prefix(root).map_err(fail)?.to_string_lossy().replace('\\', "/");
        let path = inside(root, &relative)?;
        if !path.is_file() || relative.split('/').any(|p| p == ".git") {
            continue;
        }
        size += std::fs::metadata(&path).map_err(fail)?.len();
        if size > MAX_FETCH || files.len() >= 20 {
            return Err("remote_fetch_limit".into());
        }
        let content = std::fs::read(&path).map_err(fail)?;
        files.push(json!({"path": relative, "content": B64.encode(&content), "size_bytes": content.len(), "sha256": hex::encode(Sha256::digest(&content))}));
    }
    Ok(json!({"files": files}))
}

fn reports(root: &Path) -> Result<Value, String> {
    let mut found = Vec::new();
    let mut size = 0u64;
    let mut seen = 0usize;
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(entries) = std::fs::read_dir(&dir) else { continue };
        for entry in entries.flatten() {
            seen += 1;
            if seen >= 20000 || found.len() >= 3 {
                return Ok(json!({"reports": found, "bytes_received": size}));
            }
            let path = entry.path();
            let Ok(kind) = entry.file_type() else { continue };
            if kind.is_symlink() {
                continue;
            }
            if kind.is_dir() {
                stack.push(path);
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            if !(name.ends_with(".tap") || (name.ends_with(".xml") && (name.contains("junit") || name.contains("test")))) {
                continue;
            }
            let length = entry.metadata().map(|m| m.len()).unwrap_or(u64::MAX);
            if length + size > 1_048_576 {
                continue;
            }
            let content = std::fs::read(&path).map_err(fail)?;
            size += content.len() as u64;
            found.push(json!({"name": name, "content": B64.encode(&content)}));
        }
    }
    Ok(json!({"reports": found, "bytes_received": size}))
}

fn operation(data: &Value) -> Result<Value, String> {
    let root = expand(data["root"].as_str().ok_or("remote_operation_failed")?);
    let op = data["operation"].as_str().unwrap_or_default();
    let control = data["control"].as_str().map(expand).unwrap_or_else(|| root.parent().unwrap_or(&root).join("control"));
    match op {
        "reports" => return reports(&root),
        "fetch" => return fetch(&root, data["path_or_glob"].as_str().unwrap_or_default()),
        "forget" => {
            // Only Atlas's own records of a session: the project is the person's.
            if control.starts_with(home().join(".atlas").join("runs")) {
                let _ = std::fs::remove_dir_all(&control);
            }
            return Ok(json!({"state": "closed"}));
        }
        _ => {}
    }
    let id = data["command_id"].as_str().unwrap_or_default();
    if id.is_empty() || !id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') {
        return Err("remote_operation_failed".into());
    }
    let state_dir = control.join(id);
    if op == "launch" {
        if data["in_place"] != json!(true) {
            return Err("unsupported_target".into());
        }
        std::fs::create_dir_all(&control).map_err(fail)?;
        // Creating the folder is the single point of launch: a repeated request never starts it twice.
        if std::fs::create_dir(&state_dir).is_err() {
            return Ok(json!({"state": "unknown"}));
        }
        save(&state_dir.join("state.json"), &json!({"state": "unknown", "exit_code": null}))?;
        let mut request = data.clone();
        request["state_dir"] = json!(state_dir.to_string_lossy());
        let mut keeper = Command::new(std::env::current_exe().map_err(fail)?);
        keeper.args(["--bridge-op", "supervise"]).stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null());
        #[cfg(unix)]
        unsafe {
            use std::os::unix::process::CommandExt;
            keeper.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            keeper.creation_flags(0x0000_0008 | 0x0000_0200 | 0x0800_0000); // detached, own group, no window
        }
        let mut child = keeper.spawn().map_err(fail)?;
        child.stdin.take().ok_or("remote_operation_failed")?.write_all(request.to_string().as_bytes()).map_err(fail)?;
        return Ok(json!({"state": "running"}));
    }
    if op == "cancel" {
        std::fs::write(state_dir.join("cancel"), b"").map_err(fail)?;
    }
    let mut state: Value = serde_json::from_str(&std::fs::read_to_string(state_dir.join("state.json")).map_err(fail)?).map_err(fail)?;
    if state["state"] == "running" {
        let pid = state["pid"].as_u64().unwrap_or(0) as u32;
        let matches = pid > 0 && identity(pid).is_some_and(|i| Some(i.as_str()) == state["process_start"].as_str());
        let expired = now() - state["started_at"].as_f64().unwrap_or(0.0) >= state["timeout_s"].as_f64().unwrap_or(1800.0);
        if matches && (op == "cancel" || expired) {
            kill_group(pid);
            state["state"] = json!(if op == "cancel" { "cancelled" } else { "timed_out" });
            state["ended_at"] = json!(now());
            state["exit_code"] = json!(-9);
            save(&state_dir.join("state.json"), &state)?;
        }
        if !matches {
            state["state"] = json!("unknown");
        }
    }
    let log = state_dir.join("output.log");
    if let Ok(meta) = std::fs::metadata(&log) {
        let mut file = std::fs::File::open(&log).map_err(fail)?;
        if op == "log" {
            let mut content = Vec::new();
            Read::by_ref(&mut file).take(MAX_LOG + 65536).read_to_end(&mut content).map_err(fail)?;
            state["content"] = json!(B64.encode(&content));
        } else {
            use std::io::Seek;
            file.seek(std::io::SeekFrom::Start(meta.len().saturating_sub(4096))).map_err(fail)?;
            let mut tail = Vec::new();
            file.read_to_end(&mut tail).map_err(fail)?;
            state["output"] = json!(String::from_utf8_lossy(&tail));
        }
        state["bytes_received"] = json!(meta.len());
    }
    if let Some(map) = state.as_object_mut() {
        map.remove("process_start");
        map.remove("pid");
    }
    Ok(state)
}

fn free_bytes(path: &Path) -> u64 {
    fs2::available_space(path).unwrap_or(0) as u64
}

/// What the server checks before it uses this computer.
fn probe(root: &str) -> Value {
    let git = Command::new("git").arg("--version").output().ok().filter(|o| o.status.success()).map(|o| String::from_utf8_lossy(&o.stdout).trim().to_owned());
    json!({"os": crate::bridge::os_name(), "arch": std::env::consts::ARCH, "free_bytes": free_bytes(&expand(root)), "git": git.unwrap_or_default(), "agent": "atlas-desktop", "version": env!("CARGO_PKG_VERSION")})
}

/// Entry point of `atlas-bridge <op>`: one request in, one JSON answer out.
pub fn main(op: &str, work_root: &str) -> i32 {
    let mut input = String::new();
    let answer = match op {
        "probe" => Ok(probe(work_root)),
        "helper" => std::io::stdin().read_to_string(&mut input).map_err(fail).and_then(|_| serde_json::from_str::<Value>(&input).map_err(fail)).and_then(|data| operation(&data)),
        "supervise" => {
            let _ = std::io::stdin().read_to_string(&mut input);
            return match supervise(&input) {
                Ok(()) => 0,
                Err(_) => {
                    if let Ok(data) = serde_json::from_str::<Value>(&input) {
                        let dir = PathBuf::from(data["state_dir"].as_str().unwrap_or_default());
                        let _ = save(&dir.join("state.json"), &json!({"state": "failed", "exit_code": null, "error": "remote_supervisor_failed"}));
                    }
                    1
                }
            };
        }
        _ => Err("unknown_operation".into()),
    };
    match answer {
        Ok(value) => {
            println!("{value}");
            0
        }
        Err(_) => {
            println!("{}", json!({"error": "remote_operation_failed", "state": "unknown"}));
            1
        }
    }
}
