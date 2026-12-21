//! Where Atlas's commands run on this computer: the person's own shell, inside the protection
//! this system offers. The person's SSH keys are lent through an agent, never readable.
//!
//! macOS: the system sandbox (sandbox-exec) closes hidden files, ~/Library, the keychain and
//! system folders. Linux: Landlock (see confine.rs), the same limits. Windows: to be written;
//! until then this module refuses to relate the computer rather than run commands unprotected.

use std::path::{Path, PathBuf};
use std::process::Child;

use crate::bridge::Problem;

/// The command the relay session keeps open while it waits for Atlas.
pub fn keepalive() -> Vec<String> {
    if cfg!(windows) {
        vec!["powershell".into(), "-NoProfile".into(), "-Command".into(), "while ($true) { Start-Sleep 3600 }".into()]
    } else {
        vec!["/bin/sh".into(), "-c".into(), "exec tail -f /dev/null".into()]
    }
}

#[cfg(target_os = "macos")]
pub fn prepare(data: &Path, folder: &Path, helpers: &mut Vec<Child>) -> Result<Vec<(String, String)>, Problem> {
    mac::prepare(data, folder, helpers)
}

#[cfg(target_os = "linux")]
pub fn prepare(data: &Path, folder: &Path, helpers: &mut Vec<Child>) -> Result<Vec<(String, String)>, Problem> {
    linux::prepare(data, folder, helpers)
}

/// The folder whose `.ssh` holds the person's keys and settings: their profile. Development
/// builds only may point it at a test folder, so a trial never touches a real person's keys.
#[cfg(windows)]
pub fn ssh_home() -> String {
    #[cfg(debug_assertions)]
    if let Ok(h) = std::env::var("ATLAS_DESKTOP_TRIAL_SSH_HOME") {
        return h;
    }
    std::env::var("USERPROFILE").unwrap_or_default()
}

/// Windows: the person's SSH keys behind the application's own agent (agent_win.rs).
#[cfg(windows)]
fn with_agent(mut env: Vec<(String, String)>) -> Vec<(String, String)> {
    let home = std::path::PathBuf::from(ssh_home());
    if let Some(pipe) = crate::agent_win::start(&home) {
        env.push(("SSH_AUTH_SOCK".into(), pipe));
    }
    env
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
pub fn prepare(_data: &Path, folder: &Path, _helpers: &mut Vec<Child>) -> Result<Vec<(String, String)>, Problem> {
    let root = vec![("ATLAS_WORK_ROOT".into(), folder.to_string_lossy().replace('\\', "/"))];
    // Commands run as the dedicated account (runner_win.rs), set up once with the person's approval.
    #[cfg(windows)]
    if crate::runner_win::ready() {
        return Ok(with_agent(root));
    }
    // Development builds only may relate a test machine without protection.
    #[cfg(debug_assertions)]
    if std::env::var("ATLAS_DESKTOP_TRIAL_UNPROTECTED").is_ok() {
        return Ok(root);
    }
    // First connection: the account is created once, behind Windows's own approval window (UAC),
    // which the person answers after agreeing to connect.
    #[cfg(windows)]
    {
        let app = std::env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf)).unwrap_or_default();
        crate::runner_win::setup(folder, &app, false).map_err(Problem)?;
        return Ok(with_agent(root));
    }
    #[allow(unreachable_code)]
    {
        let _ = root;
        Err(Problem("protection_setup_needed".into()))
    }
}

/// `atlas-desktop --confined ...`: the protection first, then the person's shell or Atlas's helper.
#[cfg(target_os = "linux")]
pub fn confined(args: &[String]) -> i32 {
    use std::os::unix::process::CommandExt;
    let home = dirs::home_dir().unwrap_or_default();
    if let Err(why) = crate::confine::confine(&home) {
        eprintln!("Atlas: {why}");
        return 126;
    }
    match args.first().map(String::as_str) {
        Some("--bridge-op") => {
            let root = std::env::var("ATLAS_WORK_ROOT").unwrap_or_else(|_| "~".into());
            crate::helper::main(args.get(1).map(String::as_str).unwrap_or(""), &root)
        }
        Some(program) => {
            let error = std::process::Command::new(program).args(&args[1..]).exec();
            eprintln!("Atlas: {error}");
            127
        }
        None => 2,
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use std::process::{Command, Stdio};

    pub fn prepare(data: &Path, folder: &Path, helpers: &mut Vec<Child>) -> Result<Vec<(String, String)>, Problem> {
        let home = dirs::home_dir().ok_or_else(|| Problem("no home folder".into()))?;
        std::fs::create_dir_all(home.join(".atlas/runs"))?;
        let real = std::env::var("SHELL").ok().filter(|s| s.starts_with('/')).unwrap_or_else(|| "/bin/sh".into());
        let exe = std::env::current_exe()?;
        let quote = |p: &Path| format!("'{}'", p.to_string_lossy().replace('\'', "'\\''"));
        let wrapper = data.join("shell");
        std::fs::write(
            &wrapper,
            format!(
                "#!/bin/sh\nif [ -n \"$ATLAS_SANDBOX\" ]; then exec {real} \"$@\"; fi\nexport ATLAS_SANDBOX=1 SHELL={real} ATLAS_REAL_SHELL={real} ATLAS_WORK_ROOT={folder}\nif [ \"$1\" = -c ]; then case \"$2\" in 'atlas-bridge probe'|'atlas-bridge helper') exec {exe} --confined --bridge-op \"${{2#atlas-bridge }}\";; esac; fi\nexec {exe} --confined {real} \"$@\"\n",
                folder = quote(folder),
                exe = quote(&exe),
            ),
        )?;
        std::fs::set_permissions(&wrapper, std::os::unix::fs::PermissionsExt::from_mode(0o700))?;
        // The person's SSH keys behind an agent: usable by a command, never readable by it.
        let box_ = data.join("agent");
        let _ = std::fs::remove_dir_all(&box_);
        std::fs::create_dir_all(&box_)?;
        let socket: PathBuf = box_.join("k");
        helpers.push(Command::new("ssh-agent").args(["-D", "-a"]).arg(&socket).stdout(Stdio::null()).stderr(Stdio::null()).spawn()?);
        for _ in 0..60 {
            if socket.exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        let _ = Command::new("ssh-add").arg("-q").env("SSH_AUTH_SOCK", &socket).env("SSH_ASKPASS_REQUIRE", "never").stdin(Stdio::null()).output();
        let mut env = vec![
            ("SHELL".into(), wrapper.to_string_lossy().into_owned()),
            ("SSH_AUTH_SOCK".into(), socket.to_string_lossy().into_owned()),
        ];
        env.extend(super::administrator(data)?);
        Ok(env)
    }
}

/// Windows: upterm hands every guest command to PowerShell unless the host imposes a command.
/// The application imposes itself (`--guest`); it reads the command from SSH_ORIGINAL_COMMAND.
pub fn forced() -> Vec<String> {
    if cfg!(windows) {
        let exe = std::env::current_exe().map(|p| p.to_string_lossy().replace('\\', "/")).unwrap_or_default();
        vec!["--force-command".into(), format!("'{exe}' --guest")]
    } else {
        Vec::new()
    }
}

/// The POSIX shell shipped beside the application on Windows.
#[cfg(windows)]
pub fn busybox() -> PathBuf {
    std::env::current_exe().map(|p| p.with_file_name("busybox.exe")).unwrap_or_else(|_| PathBuf::from("busybox.exe"))
}

/// `atlas-desktop --guest`: one command from Atlas, as upterm hands it over on Windows.
#[cfg(windows)]
pub fn guest() -> i32 {
    let raw = std::env::var("SSH_ORIGINAL_COMMAND").unwrap_or_default();
    let root = std::env::var("ATLAS_WORK_ROOT").unwrap_or_else(|_| "~".into());
    // Under the dedicated account when it exists: Windows then checks every file the command opens.
    if crate::runner_win::ready() {
        return match raw.as_str() {
            "atlas-bridge probe" => crate::runner_win::run(&["--bridge-op", "probe", &root]),
            "atlas-bridge helper" => crate::runner_win::run(&["--bridge-op", "helper", &root]),
            "" => loop {
                std::thread::sleep(std::time::Duration::from_secs(3600));
            },
            command => {
                let sock = std::env::var("SSH_AUTH_SOCK").unwrap_or_default();
                let home = ssh_home();
                crate::runner_win::run(&["--runner-sh", command, &sock, &home])
            }
        };
    }
    match raw.as_str() {
        "atlas-bridge probe" => crate::helper::main("probe", &root),
        "atlas-bridge helper" => crate::helper::main("helper", &root),
        "" => {
            // The session's own keep-alive (no command): wait until upterm ends it.
            loop {
                std::thread::sleep(std::time::Duration::from_secs(3600));
            }
        }
        command => std::process::Command::new(busybox()).args(["sh", "-c", command]).status().ok().and_then(|s| s.code()).unwrap_or(127),
    }
}

/// `sudo` for Atlas's commands: the application's own, which asks the person (admin.rs).
#[cfg(unix)]
fn administrator(data: &Path) -> Result<Vec<(String, String)>, Problem> {
    static SOCKET: std::sync::OnceLock<PathBuf> = std::sync::OnceLock::new();
    let bin = crate::admin::tools(data)?;
    // A short path in the person's own temporary folder: socket paths are limited to about 100 bytes.
    let socket = SOCKET.get_or_init(|| {
        let base = std::env::var_os("XDG_RUNTIME_DIR").map(PathBuf::from).unwrap_or_else(std::env::temp_dir);
        let path = base.join(format!("atlas-admin-{}.sock", std::process::id()));
        let _ = crate::admin::serve(path.clone(), data.join("admin.log"));
        path
    });
    Ok(vec![
        ("ATLAS_ADMIN_SOCK".into(), socket.to_string_lossy().into_owned()),
        ("ATLAS_PATH_FIRST".into(), bin.to_string_lossy().into_owned()),
    ])
}

pub fn clean(data: &Path) {
    let _ = std::fs::remove_dir_all(data.join("agent"));
}

#[cfg(target_os = "macos")]
mod mac {
    use super::*;
    use std::process::{Command, Stdio};

    // Hidden files and ~/Library are closed, but for what development tools need: a list of
    // secrets would always miss one.
    const OPEN: &[&str] = &[".atlas/runs", ".gitconfig", ".gitignore", ".gitignore_global", ".config/git", ".profile", ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".zshenv", ".zlogin", ".inputrc", ".vimrc", ".editorconfig", ".cache", ".local/bin", ".local/lib", ".local/share/pnpm", ".npm", ".nvm", ".volta", ".bun", ".deno", ".yarn", ".pyenv", ".rbenv", ".rustup", ".cargo/bin", ".cargo/registry", ".cargo/git", ".cargo/env", ".cargo/config.toml", ".sdkman", ".gradle", ".m2/repository", ".gem", ".bundle/cache", ".hex", ".mix", ".asdf", ".DS_Store", "Library/Caches", "Library/Developer", "Library/Python", "Library/pnpm"];

    fn q(p: &Path) -> String {
        serde_json::to_string(&p.to_string_lossy()).unwrap_or_default()
    }

    pub fn prepare(data: &Path, folder: &Path, helpers: &mut Vec<Child>) -> Result<Vec<(String, String)>, Problem> {
        let home = dirs::home_dir().ok_or_else(|| Problem("no home folder".into()))?;
        std::fs::create_dir_all(home.join(".atlas/runs"))?;
        let h = home.to_string_lossy().replace('\\', "\\\\").replace('.', "\\.");
        let open = OPEN.iter().map(|x| format!("(subpath {})", q(&home.join(x)))).collect::<Vec<_>>().join(" ");
        let profile = format!(
            r#"(version 1)
(allow default)
(deny file-read* file-write* (regex #"^{h}/\.") (subpath {lib}))
(allow file-read* file-write* {open})
(allow file-read-metadata (literal {ssh}) (literal {config}) (literal {local}) (literal {cargo}) (literal {atlas}) (literal {lib}))
(allow file-read* (literal {sshconfig}) (regex #"^{h}/\.ssh/[^/]+\.pub$"))
(allow file-read* file-write* (literal {known}))
(deny file-write* (subpath "/Applications") (subpath "/Library") (subpath "/usr/local/bin") (subpath {data}))
(allow file-read* (subpath {tools}))
(deny job-creation) (deny appleevent-send) (deny lsopen)
(deny network-outbound (remote unix-socket (subpath {ssh})))
"#,
            lib = q(&home.join("Library")),
            ssh = q(&home.join(".ssh")),
            config = q(&home.join(".config")),
            local = q(&home.join(".local")),
            cargo = q(&home.join(".cargo")),
            atlas = q(&home.join(".atlas")),
            sshconfig = q(&home.join(".ssh/config")),
            known = q(&home.join(".ssh/known_hosts")),
            data = q(data),
            tools = q(&data.join("bin")),
        );
        std::fs::write(data.join("sandbox.sb"), profile)?;
        let real = std::env::var("SHELL").ok().filter(|s| s.starts_with('/')).unwrap_or_else(|| "/bin/zsh".into());
        let wrapper = data.join("shell");
        let exe = std::env::current_exe()?;
        let quote = |p: &Path| format!("'{}'", p.to_string_lossy().replace('\'', "'\\''"));
        // Atlas's own requests (`atlas-bridge probe|helper`) run this application's helper, inside
        // the same protection as every other command; anything else runs in the person's shell.
        std::fs::write(
            &wrapper,
            format!(
                "#!/bin/sh\nif [ -n \"$ATLAS_SANDBOX\" ]; then exec {real} \"$@\"; fi\nexport ATLAS_SANDBOX=1 SHELL={real} ATLAS_REAL_SHELL={real} ATLAS_WORK_ROOT={folder}\nif [ \"$1\" = -c ]; then case \"$2\" in 'atlas-bridge probe'|'atlas-bridge helper') exec /usr/bin/sandbox-exec -f {sb} {exe} --bridge-op \"${{2#atlas-bridge }}\";; esac; fi\nexec /usr/bin/sandbox-exec -f {sb} {real} \"$@\"\n",
                folder = quote(folder),
                sb = quote(&data.join("sandbox.sb")),
                exe = quote(&exe),
            ),
        )?;
        std::os::unix::fs::PermissionsExt::set_mode(&mut std::fs::metadata(&wrapper)?.permissions(), 0o700);
        std::fs::set_permissions(&wrapper, std::os::unix::fs::PermissionsExt::from_mode(0o700))?;
        // The person's SSH keys behind an agent: usable by a command, never readable by it.
        let box_ = data.join("agent");
        let _ = std::fs::remove_dir_all(&box_);
        std::fs::create_dir_all(&box_)?;
        let socket: PathBuf = box_.join("k");
        helpers.push(Command::new("/usr/bin/ssh-agent").args(["-D", "-a"]).arg(&socket).stdout(Stdio::null()).stderr(Stdio::null()).spawn()?);
        for _ in 0..60 {
            if socket.exists() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        let _ = Command::new("/usr/bin/ssh-add").arg("-q").env("SSH_AUTH_SOCK", &socket).env("SSH_ASKPASS_REQUIRE", "never").stdin(Stdio::null()).output();
        let mut env = vec![
            ("SHELL".into(), wrapper.to_string_lossy().into_owned()),
            ("SSH_AUTH_SOCK".into(), socket.to_string_lossy().into_owned()),
        ];
        env.extend(super::administrator(data)?);
        Ok(env)
    }
}
