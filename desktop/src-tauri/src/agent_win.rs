//! Windows: the person's SSH keys lent to Atlas's commands, never readable by them.
//!
//! On macOS and Linux a private `ssh-agent` holds the keys. On Windows the commands run as the
//! dedicated account (runner_win.rs), which cannot reach the person's own agent. So the
//! application, running as the person, loads the unencrypted keys of `~/.ssh` into memory and
//! answers the SSH agent protocol on a named pipe that only the dedicated account (and the
//! person) may open. A command can ask for a signature; it never receives a key.

#![cfg(windows)]

use std::ffi::OsStr;
use std::fs::File;
use std::io::{Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::FromRawHandle;
use std::path::Path;
use std::sync::Arc;

use signature::Signer;
use ssh_key::PrivateKey;
use windows_sys::Win32::Foundation::{LocalFree, GetLastError, ERROR_PIPE_CONNECTED, INVALID_HANDLE_VALUE};
use windows_sys::Win32::Security::Authorization::{ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1};
use windows_sys::Win32::Security::{LookupAccountNameW, PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES, SID_NAME_USE};
use windows_sys::Win32::Storage::FileSystem::PIPE_ACCESS_DUPLEX;
use windows_sys::Win32::System::Pipes::{ConnectNamedPipe, CreateNamedPipeW, PIPE_READMODE_BYTE, PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT};

const FAILURE: u8 = 5;
const REQUEST_IDENTITIES: u8 = 11;
const IDENTITIES_ANSWER: u8 = 12;
const SIGN_REQUEST: u8 = 13;
const SIGN_RESPONSE: u8 = 14;

fn wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

/// The unencrypted keys of the person's `.ssh` folder. A key protected by a passphrase is left
/// out, as `ssh-add` does on macOS and Linux when it cannot ask.
fn keys(home: &Path) -> Vec<PrivateKey> {
    let mut out = Vec::new();
    for name in ["id_ed25519", "id_rsa", "id_ecdsa"] {
        let Ok(text) = std::fs::read_to_string(home.join(".ssh").join(name)) else { continue };
        if let Ok(key) = PrivateKey::from_openssh(text) {
            if !key.is_encrypted() {
                out.push(key);
            }
        }
    }
    out
}

/// The runner account's SID as text, for the pipe's access list.
fn runner_sid() -> Option<String> {
    unsafe {
        let name = wide(crate::runner_win::ACCOUNT);
        let (mut sid_len, mut dom_len, mut use_) = (0u32, 0u32, 0 as SID_NAME_USE);
        LookupAccountNameW(std::ptr::null(), name.as_ptr(), std::ptr::null_mut(), &mut sid_len, std::ptr::null_mut(), &mut dom_len, &mut use_);
        if sid_len == 0 {
            return None;
        }
        let mut sid = vec![0u8; sid_len as usize];
        let mut dom = vec![0u16; dom_len.max(1) as usize];
        if LookupAccountNameW(std::ptr::null(), name.as_ptr(), sid.as_mut_ptr() as _, &mut sid_len, dom.as_mut_ptr(), &mut dom_len, &mut use_) == 0 {
            return None;
        }
        let mut text: *mut u16 = std::ptr::null_mut();
        if ConvertSidToStringSidW(sid.as_mut_ptr() as _, &mut text) == 0 {
            return None;
        }
        let len = (0..).take_while(|&i| *text.add(i) != 0).count();
        let s = String::from_utf16_lossy(std::slice::from_raw_parts(text, len));
        LocalFree(text as _);
        Some(s)
    }
}

fn string(out: &mut Vec<u8>, data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(data);
}

fn take<'a>(buf: &mut &'a [u8]) -> Option<&'a [u8]> {
    if buf.len() < 4 {
        return None;
    }
    let n = u32::from_be_bytes(buf[..4].try_into().ok()?) as usize;
    if buf.len() < 4 + n {
        return None;
    }
    let (data, rest) = buf[4..].split_at(n);
    *buf = rest;
    Some(data)
}

/// One agent answer for one request.
fn answer(keys: &[PrivateKey], request: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    match request.first().copied() {
        Some(REQUEST_IDENTITIES) => {
            out.push(IDENTITIES_ANSWER);
            let listed: Vec<(Vec<u8>, String)> =
                keys.iter().filter_map(|k| Some((k.public_key().to_bytes().ok()?, k.comment().to_owned()))).collect();
            out.extend_from_slice(&(listed.len() as u32).to_be_bytes());
            for (blob, comment) in listed {
                string(&mut out, &blob);
                string(&mut out, comment.as_bytes());
            }
        }
        Some(SIGN_REQUEST) => {
            let mut rest = &request[1..];
            let signed = (|| {
                let blob = take(&mut rest)?;
                let data = take(&mut rest)?;
                let key = keys.iter().find(|k| k.public_key().to_bytes().ok().as_deref() == Some(blob))?;
                let sig: ssh_key::Signature = key.try_sign(data).ok()?;
                let mut inner = Vec::new();
                string(&mut inner, sig.algorithm().as_str().as_bytes());
                string(&mut inner, sig.as_bytes());
                Some(inner)
            })();
            match signed {
                Some(inner) => {
                    out.push(SIGN_RESPONSE);
                    string(&mut out, &inner);
                }
                None => out.push(FAILURE),
            }
        }
        _ => out.push(FAILURE),
    }
    let mut framed = (out.len() as u32).to_be_bytes().to_vec();
    framed.extend(out);
    framed
}

fn serve_client(mut pipe: File, keys: Arc<Vec<PrivateKey>>) {
    loop {
        let mut len = [0u8; 4];
        if pipe.read_exact(&mut len).is_err() {
            return;
        }
        let n = u32::from_be_bytes(len) as usize;
        if n == 0 || n > 256 * 1024 {
            return;
        }
        let mut request = vec![0u8; n];
        if pipe.read_exact(&mut request).is_err() {
            return;
        }
        if pipe.write_all(&answer(&keys, &request)).is_err() {
            return;
        }
    }
}

/// Starts the agent for this session; returns the pipe path for `SSH_AUTH_SOCK`, or None when
/// the person has no usable key (commands then simply have none, as on the other systems).
pub fn start(home: &Path) -> Option<String> {
    let keys = Arc::new(keys(home));
    if keys.is_empty() {
        return None;
    }
    let sid = runner_sid()?;
    let mut random = [0u8; 12];
    getrandom::getrandom(&mut random).ok()?;
    let name = format!(r"\\.\pipe\atlas-agent-{}", random.iter().map(|b| format!("{b:02x}")).collect::<String>());
    // System, the person (owner) and the runner account only; nobody else may open it.
    let sddl = wide(&format!("D:P(A;;GA;;;SY)(A;;GA;;;OW)(A;;GRGW;;;{sid})"));
    let mut sd: PSECURITY_DESCRIPTOR = std::ptr::null_mut();
    if unsafe { ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl.as_ptr(), SDDL_REVISION_1, &mut sd, std::ptr::null_mut()) } == 0 {
        return None;
    }
    let sd_addr = sd as usize;
    let path = name.clone();
    std::thread::spawn(move || {
        let wname = wide(&path);
        loop {
            let sa = SECURITY_ATTRIBUTES { nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32, lpSecurityDescriptor: sd_addr as _, bInheritHandle: 0 };
            let handle = unsafe {
                CreateNamedPipeW(wname.as_ptr(), PIPE_ACCESS_DUPLEX, PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT, PIPE_UNLIMITED_INSTANCES, 65536, 65536, 0, &sa)
            };
            if handle == INVALID_HANDLE_VALUE {
                return;
            }
            let connected = unsafe { ConnectNamedPipe(handle, std::ptr::null_mut()) } != 0 || unsafe { GetLastError() } == ERROR_PIPE_CONNECTED;
            let pipe = unsafe { File::from_raw_handle(handle as _) };
            if connected {
                let keys = keys.clone();
                std::thread::spawn(move || serve_client(pipe, keys));
            }
        }
    });
    Some(name)
}

/// The shell prefix that makes `ssh`, `scp` and Git use the person's SSH settings: their
/// `config` and `known_hosts` (readable by the runner, nothing else in `.ssh` is), with the
/// runner's own `known_hosts` first so a newly accepted host does not touch the person's file.
pub fn ssh_settings(home: &Path) -> String {
    let fwd = |p: &Path| p.to_string_lossy().replace('\\', "/");
    // Options as words for the shell functions, and once more inside GIT_SSH_COMMAND (which Git
    // hands to a shell), with double quotes so a value keeps its spaces.
    let mut opts: Vec<String> = Vec::new();
    let config = home.join(".ssh").join("config");
    if config.is_file() {
        opts.push("-F".into());
        opts.push(fwd(&config));
    }
    let own = std::env::var("USERPROFILE").map(|h| format!("{}/.ssh/known_hosts", h.replace('\\', "/"))).unwrap_or_default();
    opts.push("-o".into());
    opts.push(format!("UserKnownHostsFile=\"{own}\" \"{}\"", fwd(&home.join(".ssh").join("known_hosts"))));
    let words: String = opts.iter().map(|o| format!(" '{}'", o.replace('\'', ""))).collect();
    let git: String = opts.iter().map(|o| format!(" \"{}\"", o.replace('"', "\\\""))).collect();
    format!("ssh() {{ command ssh{words} \"$@\"; }}; scp() {{ command scp{words} \"$@\"; }}; export GIT_SSH_COMMAND='ssh{git}'; ")
}
