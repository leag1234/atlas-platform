//! Windows: Atlas's commands run under a dedicated local account, `AtlasRunner`, created once
//! with the person's administrator approval. The account is given access folder by folder,
//! with the same rules as macOS and Linux: the person's folders are open; the hidden folders
//! of the home folder (`.ssh`), `AppData` (browsers, other applications, credential stores)
//! and the rest of the profile stay closed, because Windows grants nothing that is not listed.
//!
//! Its password is random, kept only DPAPI-protected for the person's own Windows account in
//! the application's data folder, which the runner account cannot read. Windows itself checks
//! every file access: nothing here depends on the command's good behaviour.

#![cfg(windows)]

use std::ffi::OsStr;
use std::io::{Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::FromRawHandle;
use std::path::{Path, PathBuf};
use std::process::Command;

use windows_sys::Win32::Foundation::{CloseHandle, LocalFree, SetHandleInformation, HANDLE, HANDLE_FLAG_INHERIT, WAIT_OBJECT_0};
use windows_sys::Win32::Security::Cryptography::{CryptProtectData, CryptUnprotectData, CRYPT_INTEGER_BLOB};
use windows_sys::Win32::Security::SECURITY_ATTRIBUTES;
use windows_sys::Win32::System::Pipes::CreatePipe;
use windows_sys::Win32::System::Threading::{
    CreateProcessWithLogonW, GetExitCodeProcess, WaitForSingleObject, CREATE_NO_WINDOW, INFINITE, LOGON_WITH_PROFILE, PROCESS_INFORMATION,
    STARTF_USESTDHANDLES, STARTUPINFOW,
};

pub const ACCOUNT: &str = "AtlasRunner";

fn wide(s: &OsStr) -> Vec<u16> {
    s.encode_wide().chain(std::iter::once(0)).collect()
}

/// Where the protected password is kept: the application's data folder (in AppData, closed to the runner).
pub fn secret_file() -> PathBuf {
    let base = std::env::var_os("APPDATA").map(PathBuf::from).unwrap_or_default();
    base.join("eu.atlas.desktop").join("runner.bin")
}

pub fn ready() -> bool {
    secret_file().is_file()
}

fn dpapi(data: &[u8], protect: bool) -> Result<Vec<u8>, String> {
    unsafe {
        let input = CRYPT_INTEGER_BLOB { cbData: data.len() as u32, pbData: data.as_ptr() as *mut u8 };
        let mut output = CRYPT_INTEGER_BLOB { cbData: 0, pbData: std::ptr::null_mut() };
        let ok = if protect {
            CryptProtectData(&input, std::ptr::null(), std::ptr::null(), std::ptr::null(), std::ptr::null(), 0, &mut output)
        } else {
            CryptUnprotectData(&input, std::ptr::null_mut(), std::ptr::null(), std::ptr::null(), std::ptr::null(), 0, &mut output)
        };
        if ok == 0 {
            return Err("dpapi_failed".into());
        }
        let bytes = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(output.pbData as _);
        Ok(bytes)
    }
}

fn password() -> Result<String, String> {
    let sealed = std::fs::read(secret_file()).map_err(|_| "protection_setup_needed".to_owned())?;
    String::from_utf8(dpapi(&sealed, false)?).map_err(|_| "dpapi_failed".into())
}

/// The folders the runner may use, with their rights: the home folder itself (list only), every
/// visible folder of it (read and write), and the application's own folder (read and run).
fn grants(home: &Path, app: &Path) -> Vec<(PathBuf, &'static str)> {
    let mut out = vec![(home.to_path_buf(), "(RX)")];
    if let Ok(entries) = std::fs::read_dir(home) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            let Ok(meta) = entry.metadata() else { continue };
            // Hidden, system and reparse entries (the profile's old junctions) stay closed.
            let attributes = std::os::windows::fs::MetadataExt::file_attributes(&meta);
            let closed = name.starts_with('.') || name.eq_ignore_ascii_case("AppData") || attributes & (0x2 | 0x4 | 0x400) != 0;
            if meta.is_dir() && !closed {
                out.push((entry.path(), "(OI)(CI)M"));
            }
        }
    }
    out.push((app.to_path_buf(), "(OI)(CI)RX"));
    // Only the SSH settings a command needs to reach the person's machines; the keys stay closed
    // (they are lent through agent_win.rs). Windows lets an account open a file it has rights on
    // without rights on the folders above it.
    for name in ["config", "known_hosts"] {
        let file = home.join(".ssh").join(name);
        if file.is_file() {
            out.push((file, "(R)"));
        }
    }
    out
}

/// Creates (or renews) the account and its grants. Needs administrator rights: the application
/// asks Windows for them with the system's own approval window; `elevated` says they are held.
pub fn setup(home: &Path, app: &Path, elevated: bool) -> Result<(), String> {
    let mut random = [0u8; 24];
    getrandom::getrandom(&mut random).map_err(|e| e.to_string())?;
    let secret: String = random.iter().map(|b| format!("{b:02x}")).collect::<String>() + "Aa1!";
    let folder = secret_file().parent().map(Path::to_path_buf).ok_or("no_data_folder")?;
    std::fs::create_dir_all(&folder).map_err(|e| e.to_string())?;
    // The password reaches the setup script through a file only this person (and administrators) can read.
    let handoff = folder.join("runner-setup.txt");
    std::fs::write(&handoff, &secret).map_err(|e| e.to_string())?;
    let script = folder.join("runner-setup.ps1");
    let mut body = format!(
        "$ErrorActionPreference = 'Stop'\r\n$p = ConvertTo-SecureString (Get-Content -Raw '{h}').Trim() -AsPlainText -Force\r\nRemove-Item '{h}'\r\nif (Get-LocalUser -Name '{a}' -ErrorAction SilentlyContinue) {{ Set-LocalUser -Name '{a}' -Password $p -PasswordNeverExpires $true }} else {{ New-LocalUser -Name '{a}' -Password $p -PasswordNeverExpires -UserMayNotChangePassword -Description 'Atlas Desktop: runs Atlas commands' | Out-Null }}\r\n$k = 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon\\SpecialAccounts\\UserList'\r\nNew-Item -Path $k -Force | Out-Null\r\nNew-ItemProperty -Path $k -Name '{a}' -Value 0 -PropertyType DWord -Force | Out-Null\r\n",
        h = handoff.display(),
        a = ACCOUNT
    );
    for (path, rights) in grants(home, app) {
        body += &format!("icacls \"{}\" /grant \"{ACCOUNT}:{rights}\" /Q | Out-Null\r\n", path.display());
    }
    body += "'done'\r\n";
    std::fs::write(&script, body).map_err(|e| e.to_string())?;
    let ok = if elevated {
        Command::new("powershell.exe").args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]).arg(&script).status().map(|s| s.success()).unwrap_or(false)
    } else {
        run_elevated(&script)
    };
    let _ = std::fs::remove_file(&script);
    let _ = std::fs::remove_file(&handoff);
    if !ok {
        return Err("protection_setup_refused".into());
    }
    std::fs::write(secret_file(), dpapi(secret.as_bytes(), true)?).map_err(|e| e.to_string())?;
    Ok(())
}

/// Windows's own approval window (UAC) for the setup script; the person answers it.
fn run_elevated(script: &Path) -> bool {
    use windows_sys::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
    let verb = wide(OsStr::new("runas"));
    let file = wide(OsStr::new("powershell.exe"));
    let params = wide(OsStr::new(&format!("-NoProfile -ExecutionPolicy Bypass -File \"{}\"", script.display())));
    unsafe {
        let mut info: SHELLEXECUTEINFOW = std::mem::zeroed();
        info.cbSize = std::mem::size_of::<SHELLEXECUTEINFOW>() as u32;
        info.fMask = SEE_MASK_NOCLOSEPROCESS;
        info.lpVerb = verb.as_ptr();
        info.lpFile = file.as_ptr();
        info.lpParameters = params.as_ptr();
        info.nShow = 0;
        if ShellExecuteExW(&mut info) == 0 || info.hProcess.is_null() {
            return false;
        }
        WaitForSingleObject(info.hProcess, INFINITE);
        let mut code = 1u32;
        GetExitCodeProcess(info.hProcess, &mut code);
        CloseHandle(info.hProcess);
        code == 0
    }
}

/// The PowerShell lines that remove the account and every grant it was given (the person's files
/// are untouched); run with administrator rights.
pub fn removal(home: &Path, app: &Path) -> String {
    let mut body = String::new();
    for (path, _) in grants(home, app) {
        body += &format!("icacls \"{}\" /remove:g {ACCOUNT} /Q | Out-Null\r\n", path.display());
    }
    body += &format!("Remove-LocalUser -Name '{ACCOUNT}' -ErrorAction SilentlyContinue\r\n");
    body += &format!("Remove-ItemProperty -Path 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon\\SpecialAccounts\\UserList' -Name '{ACCOUNT}' -ErrorAction SilentlyContinue\r\n");
    let _ = std::fs::remove_file(secret_file());
    body
}

fn quote(arg: &str) -> String {
    if !arg.is_empty() && !arg.contains([' ', '\t', '"']) {
        return arg.to_owned();
    }
    let mut out = String::from("\"");
    let mut slashes = 0;
    for c in arg.chars() {
        match c {
            '\\' => slashes += 1,
            '"' => {
                out.push_str(&"\\".repeat(slashes * 2 + 1));
                out.push('"');
                slashes = 0;
            }
            _ => {
                out.push_str(&"\\".repeat(slashes));
                out.push(c);
                slashes = 0;
            }
        }
    }
    out.push_str(&"\\".repeat(slashes * 2));
    out.push('"');
    out
}

fn pipe() -> Result<(HANDLE, HANDLE), String> {
    unsafe {
        let attributes = SECURITY_ATTRIBUTES { nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32, lpSecurityDescriptor: std::ptr::null_mut(), bInheritHandle: 1 };
        let (mut read, mut write): (HANDLE, HANDLE) = (std::ptr::null_mut(), std::ptr::null_mut());
        if CreatePipe(&mut read, &mut write, &attributes, 0) == 0 {
            return Err("pipe_failed".into());
        }
        Ok((read, write))
    }
}

/// Runs this application with `args` as the runner account: our stdin goes to it, its output
/// comes back on ours, and its exit code is returned.
pub fn run(args: &[&str]) -> i32 {
    let secret = match password() {
        Ok(p) => p,
        Err(why) => {
            println!("{}", serde_json::json!({"error": why, "state": "unknown"}));
            return 1;
        }
    };
    let exe = std::env::current_exe().unwrap_or_default();
    let line = std::iter::once(quote(&exe.to_string_lossy())).chain(args.iter().map(|a| quote(a))).collect::<Vec<_>>().join(" ");
    let mut command_line = wide(OsStr::new(&line));
    let user = wide(OsStr::new(ACCOUNT));
    let domain = wide(OsStr::new("."));
    let secret_w = wide(OsStr::new(&secret));
    let dir = wide(exe.parent().unwrap_or(Path::new("C:\\")).as_os_str());
    let (Ok((in_read, in_write)), Ok((out_read, out_write))) = (pipe(), pipe()) else { return 1 };
    unsafe {
        // Our ends are not given to the child.
        SetHandleInformation(in_write, HANDLE_FLAG_INHERIT, 0);
        SetHandleInformation(out_read, HANDLE_FLAG_INHERIT, 0);
        let mut startup: STARTUPINFOW = std::mem::zeroed();
        startup.cb = std::mem::size_of::<STARTUPINFOW>() as u32;
        startup.dwFlags = STARTF_USESTDHANDLES;
        startup.hStdInput = in_read;
        startup.hStdOutput = out_write;
        startup.hStdError = out_write;
        let mut process: PROCESS_INFORMATION = std::mem::zeroed();
        let ok = CreateProcessWithLogonW(
            user.as_ptr(),
            domain.as_ptr(),
            secret_w.as_ptr(),
            LOGON_WITH_PROFILE,
            std::ptr::null(),
            command_line.as_mut_ptr(),
            CREATE_NO_WINDOW,
            std::ptr::null(),
            dir.as_ptr(),
            &startup,
            &mut process,
        );
        CloseHandle(in_read);
        CloseHandle(out_write);
        if ok == 0 {
            CloseHandle(in_write);
            CloseHandle(out_read);
            println!("{}", serde_json::json!({"error": "protection_start_failed", "state": "unknown"}));
            return 1;
        }
        let mut child_in = std::fs::File::from_raw_handle(in_write as _);
        let mut child_out = std::fs::File::from_raw_handle(out_read as _);
        let feeder = std::thread::spawn(move || {
            let mut input = Vec::new();
            let _ = std::io::stdin().read_to_end(&mut input);
            let _ = child_in.write_all(&input);
        });
        let mut output = Vec::new();
        let _ = child_out.read_to_end(&mut output);
        let _ = std::io::stdout().write_all(&output);
        let _ = std::io::stdout().flush();
        if WaitForSingleObject(process.hProcess, INFINITE) != WAIT_OBJECT_0 {
            return 1;
        }
        let mut code = 1u32;
        GetExitCodeProcess(process.hProcess, &mut code);
        CloseHandle(process.hProcess);
        CloseHandle(process.hThread);
        drop(feeder);
        code as i32
    }
}
