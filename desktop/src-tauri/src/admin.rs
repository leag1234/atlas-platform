//! The administrator rights of this computer. `sudo`, as Atlas's commands find it, asks this part
//! of the application, which runs outside the protection those commands live in.
//!
//! Every command is shown whole to the person, in a window of the system, and runs only if they
//! allow it there. macOS: their password goes from that window to `sudo` and is kept five minutes
//! in this process, as `sudo` does in a terminal; it never reaches Atlas. Linux: the system's own
//! authorization window (polkit, through pkexec) asks for it; this process never sees it.

use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
#[cfg(target_os = "macos")]
use std::time::{Duration, Instant};

const REFUSED: &str = "The person did not allow this command with administrator rights. Do not ask again for the same one: continue without it, and say what is missing.";
const UNREADABLE: &str = "This command is too long, or has characters that cannot be shown, for the person to read it whole in the window. Write the content to a file first, or split the command.";

fn french() -> bool {
    crate::words::lang() == "fr"
}

fn quote(arg: &str) -> String {
    if !arg.is_empty() && arg.chars().all(|c| c.is_ascii_alphanumeric() || "-_./=:,@%+".contains(c)) {
        arg.to_owned()
    } else {
        format!("'{}'", arg.replace('\'', "'\\''"))
    }
}

/// What the person reads in the window: the whole command and the text given to it, or nothing.
fn shown(args: &[String], cwd: &str, given: &str) -> Option<String> {
    let command = std::iter::once("sudo".to_owned()).chain(args.iter().map(|a| quote(a))).collect::<Vec<_>>().join(" ");
    let mut text = command;
    if !given.is_empty() {
        text += if french() { "\n\nTexte transmis à la commande :\n" } else { "\n\nText given to the command:\n" };
        text += given;
    }
    if text.chars().count() > 1500 || text.matches('\n').count() > 25 || !text.chars().all(|c| !c.is_control() || c == '\n' || c == '\t') {
        return None;
    }
    Some(if french() {
        format!("Atlas veut lancer cette commande avec les droits d'administrateur, dans {cwd} :\n\n{text}")
    } else {
        format!("Atlas wants to run this command with administrator rights, in {cwd}:\n\n{text}")
    })
}

#[cfg(target_os = "macos")]
struct Rights {
    password: String,
    until: Instant,
}

#[cfg(target_os = "macos")]
static KEPT: Mutex<Option<Rights>> = Mutex::new(None);
static ONE_AT_A_TIME: Mutex<()> = Mutex::new(());

#[cfg(target_os = "macos")]
mod system {
    use super::*;

    /// The system's own window: what the person typed, "" for a plain yes, None for no.
    fn window(text: &str, ask: bool) -> Option<String> {
        let (no, yes) = if french() { ("Refuser", "Autoriser") } else { ("Refuse", "Allow") };
        let hidden = if ask { "default answer \"\" with hidden answer" } else { "" };
        let default = if ask { yes } else { no };
        let out = Command::new("/usr/bin/osascript")
            .args([
                "-e",
                "on run a",
                "-e",
                "tell me to activate",
                "-e",
                &format!("set r to display dialog (item 1 of a) with title \"Atlas\" {hidden} buttons {{\"{no}\", \"{yes}\"}} default button \"{default}\" cancel button \"{no}\" with icon caution giving up after 180"),
                "-e",
                "if gave up of r then error \"no answer\"",
                "-e",
                if ask { "return text returned of r" } else { "return \"\"" },
                "-e",
                "end run",
                text,
            ])
            .output()
            .ok()?;
        out.status.success().then(|| String::from_utf8_lossy(&out.stdout).trim_end_matches('\n').to_owned())
    }

    /// Forget any earlier right first, so the password is really checked.
    fn accepted(password: &str) -> bool {
        let _ = Command::new("sudo").arg("-K").output();
        let Ok(mut child) = Command::new("sudo").args(["-S", "-p", "", "-v"]).stdin(Stdio::piped()).stdout(Stdio::null()).stderr(Stdio::null()).spawn() else { return false };
        if let Some(mut input) = child.stdin.take() {
            let _ = writeln!(input, "{password}");
        }
        child.wait().is_ok_and(|s| s.success())
    }

    pub fn run(args: &[String], cwd: &str, given: &str, text: &str) -> (i32, String, &'static str) {
        let mut again = String::new();
        for _ in 0..3 {
            let mut kept = KEPT.lock().unwrap();
            let fresh = kept.as_ref().is_some_and(|r| r.until > Instant::now());
            let ask = !fresh;
            let question = if ask {
                format!("{again}{text}\n\n{}", if french() { "Ton mot de passe de session (Atlas ne le voit pas) :" } else { "Your login password (Atlas does not see it):" })
            } else {
                format!("{again}{text}")
            };
            drop(kept);
            let Some(typed) = window(&question, ask) else { return (126, REFUSED.into(), "refused") };
            kept = KEPT.lock().unwrap();
            let password = if ask { typed } else { kept.as_ref().map(|r| r.password.clone()).unwrap_or_default() };
            if accepted(&password) {
                *kept = Some(Rights { password, until: Instant::now() + Duration::from_secs(300) });
                drop(kept);
                // The rights were just given to this process; -n: the password is never in the command's input.
                let result = Command::new("sudo").arg("-n").args(args).current_dir(cwd).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn();
                let answer = match result {
                    Ok(mut child) => {
                        if let Some(mut input) = child.stdin.take() {
                            let _ = input.write_all(given.as_bytes());
                        }
                        match child.wait_with_output() {
                            Ok(out) => (out.status.code().unwrap_or(1), format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr))),
                            Err(e) => (126, e.to_string()),
                        }
                    }
                    Err(e) => (126, e.to_string()),
                };
                let _ = Command::new("sudo").arg("-K").output();
                return (answer.0, answer.1, "yes");
            }
            *kept = None;
            again = if french() { "Ce mot de passe n'est pas accepté.\n\n".into() } else { "This password is not accepted.\n\n".into() };
        }
        (126, REFUSED.into(), "refused")
    }
}

#[cfg(target_os = "linux")]
mod system {
    use super::*;

    /// polkit asks for the password in its own window; pkexec runs the command from the same folder.
    pub fn run(args: &[String], cwd: &str, given: &str, text: &str) -> (i32, String, &'static str) {
        let asked = ["zenity", "kdialog"].iter().find_map(|tool| {
            let mut c = Command::new(tool);
            if *tool == "zenity" {
                c.args(["--question", "--title=Atlas", "--width=520", "--text", text]);
            } else {
                c.args(["--title", "Atlas", "--warningyesno", text]);
            }
            c.status().ok()
        });
        match asked {
            Some(s) if s.success() => {}
            Some(_) => return (126, REFUSED.into(), "refused"),
            None => return (126, "No window can be shown on this computer to ask for administrator rights.".into(), "no_window"),
        }
        let result = Command::new("pkexec")
            .args(["/bin/sh", "-c", "cd \"$1\" && shift && exec \"$@\"", "sh", cwd])
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        match result {
            Ok(mut child) => {
                if let Some(mut input) = child.stdin.take() {
                    let _ = input.write_all(given.as_bytes());
                }
                match child.wait_with_output() {
                    // 126/127: the authorization window was dismissed or refused.
                    Ok(out) if matches!(out.status.code(), Some(126) | Some(127)) && out.stdout.is_empty() => (126, REFUSED.into(), "refused"),
                    Ok(out) => (out.status.code().unwrap_or(1), format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr)), "yes"),
                    Err(e) => (126, e.to_string(), "failed"),
                }
            }
            Err(e) => (126, e.to_string(), "failed"),
        }
    }
}

fn answer(request: &Value, log: &Path) -> Value {
    let args: Vec<String> = request["args"].as_array().map(|a| a.iter().map(|v| v.as_str().unwrap_or_default().to_owned()).collect()).unwrap_or_default();
    let cwd = request["cwd"].as_str().unwrap_or("/").to_owned();
    let given = request["input"].as_str().unwrap_or_default().to_owned();
    let _turn = ONE_AT_A_TIME.lock().unwrap();
    let (code, output, said) = match shown(&args, &cwd, &given) {
        None => (126, UNREADABLE.to_owned(), "unreadable"),
        Some(text) => system::run(&args, &cwd, &given, &text),
    };
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(log) {
        let _ = writeln!(file, "{}", json!({"at": crate::bridge::now(), "sudo": args, "answer": said, "exit": code}));
    }
    let tail: String = output.chars().rev().take(200_000).collect::<Vec<_>>().into_iter().rev().collect();
    json!({"exit": code, "output": tail})
}

/// Listens for `sudo` requests on a socket only this person can open. Runs for the link's life.
pub fn serve(socket: PathBuf, log: PathBuf) -> std::io::Result<()> {
    use std::os::unix::net::UnixListener;
    let _ = std::fs::remove_file(&socket);
    let listener = UnixListener::bind(&socket)?;
    std::fs::set_permissions(&socket, std::os::unix::fs::PermissionsExt::from_mode(0o600))?;
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let log = log.clone();
            std::thread::spawn(move || {
                let mut line = String::new();
                let mut reader = BufReader::new(&stream);
                if reader.read_line(&mut line).is_err() {
                    return;
                }
                let reply = serde_json::from_str::<Value>(&line).map(|r| answer(&r, &log)).unwrap_or_else(|_| json!({"exit": 2, "output": "invalid request"}));
                let mut stream = stream;
                let _ = stream.write_all(reply.to_string().as_bytes());
            });
        }
    });
    Ok(())
}

/// `atlas-desktop --sudo ARGS`: the `sudo` Atlas's commands run. Asks the application, prints its answer.
pub fn client(args: &[String]) -> i32 {
    use std::os::unix::net::UnixStream;
    let Ok(path) = std::env::var("ATLAS_ADMIN_SOCK") else {
        eprintln!("sudo: Atlas cannot ask for administrator rights here.");
        return 1;
    };
    let mut given = String::new();
    // Text piped into sudo goes to the command; a terminal (none here) is never read.
    if !std::io::IsTerminal::is_terminal(&std::io::stdin()) {
        let _ = std::io::stdin().read_to_string(&mut given);
    }
    let cwd = std::env::current_dir().map(|p| p.to_string_lossy().into_owned()).unwrap_or_else(|_| "/".into());
    let Ok(mut stream) = UnixStream::connect(&path) else {
        eprintln!("sudo: the Atlas application is not answering.");
        return 1;
    };
    let _ = stream.write_all(format!("{}\n", json!({"args": args, "cwd": cwd, "input": given})).as_bytes());
    let _ = stream.shutdown(std::net::Shutdown::Write);
    let mut reply = String::new();
    let _ = stream.read_to_string(&mut reply);
    let value: Value = serde_json::from_str(&reply).unwrap_or_else(|_| json!({"exit": 1, "output": "sudo: no answer from the Atlas application.\n"}));
    print!("{}", value["output"].as_str().unwrap_or_default());
    value["exit"].as_i64().unwrap_or(1) as i32
}

/// The `sudo` that comes first for Atlas's commands, in a folder they can read but not change.
pub fn tools(data: &Path) -> std::io::Result<PathBuf> {
    let bin = data.join("bin");
    std::fs::create_dir_all(&bin)?;
    let exe = std::env::current_exe()?;
    let shim = bin.join("sudo");
    std::fs::write(&shim, format!("#!/bin/sh\nexec '{}' --sudo \"$@\"\n", exe.to_string_lossy().replace('\'', "'\\''")))?;
    std::fs::set_permissions(&shim, std::os::unix::fs::PermissionsExt::from_mode(0o755))?;
    Ok(bin)
}
