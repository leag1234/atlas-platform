//! Linux: the same limits as the macOS profile, with Landlock (kernel 5.13+). The person's
//! folders are open; the hidden files of the home folder (keys, browser profiles, other
//! applications' data) are closed, except the tool folders a developer's commands need.
//! Landlock only grants: what is not listed stays closed. Without Landlock, nothing runs.

use landlock::{Access, AccessFs, BitFlags, PathBeneath, PathFd, Ruleset, RulesetAttr, RulesetCreatedAttr, RulesetStatus, ABI};
use std::path::{Path, PathBuf};

/// Hidden entries of the home folder that commands may use (same list as on macOS).
pub const OPEN: &[&str] = &[
    ".atlas/runs", ".gitconfig", ".gitignore", ".gitignore_global", ".config/git", ".profile", ".bashrc", ".bash_profile", ".zshrc", ".zprofile",
    ".zshenv", ".zlogin", ".inputrc", ".vimrc", ".editorconfig", ".cache", ".local/bin", ".local/lib", ".local/share/pnpm", ".npm", ".nvm",
    ".volta", ".bun", ".deno", ".yarn", ".pyenv", ".rbenv", ".rustup", ".cargo/bin", ".cargo/registry", ".cargo/git", ".cargo/env",
    ".cargo/config.toml", ".sdkman", ".gradle", ".m2/repository", ".gem", ".bundle/cache", ".hex", ".mix", ".asdf",
];

fn rule(path: &Path, access: BitFlags<AccessFs>) -> Option<PathBeneath<PathFd>> {
    PathFd::new(path).ok().map(|fd| PathBeneath::new(fd, access))
}

/// Confines this process and everything it starts. Err when the system cannot enforce it.
pub fn confine(home: &Path) -> Result<(), String> {
    let abi = ABI::V3;
    let all = AccessFs::from_all(abi);
    let read = AccessFs::from_read(abi);
    let home = home.canonicalize().map_err(|e| e.to_string())?;
    let mut rules: Vec<PathBeneath<PathFd>> = Vec::new();
    // The system: readable and runnable, except the branch that holds the home folders.
    let holder = home.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from("/home"));
    for entry in std::fs::read_dir("/").map_err(|e| e.to_string())?.flatten() {
        let path = entry.path();
        if path == holder || home.starts_with(&path) {
            continue;
        }
        rules.extend(rule(&path, read));
    }
    // Scratch places and devices every program expects to write.
    for place in ["/tmp", "/var/tmp", "/dev", "/run/user"] {
        rules.extend(rule(Path::new(place), all));
    }
    // The home folder itself: names can be listed, nothing in it is read through this rule.
    rules.extend(rule(&home, AccessFs::ReadDir.into()));
    for entry in std::fs::read_dir(&home).map_err(|e| e.to_string())?.flatten() {
        if !entry.file_name().to_string_lossy().starts_with('.') {
            rules.extend(rule(&entry.path(), all));
        }
    }
    for name in OPEN {
        rules.extend(rule(&home.join(name), all));
    }
    // The application's own commands (its `sudo`): readable and runnable, never writable.
    if let Ok(first) = std::env::var("ATLAS_PATH_FIRST") {
        rules.extend(rule(Path::new(&first), read));
    }
    // SSH: the configuration and public keys are readable; private keys stay behind the agent.
    let ssh = home.join(".ssh");
    rules.extend(rule(&ssh.join("config"), read));
    rules.extend(rule(&ssh.join("known_hosts"), all));
    if let Ok(entries) = std::fs::read_dir(&ssh) {
        for entry in entries.flatten() {
            if entry.file_name().to_string_lossy().ends_with(".pub") {
                rules.extend(rule(&entry.path(), read));
            }
        }
    }
    let mut ruleset = Ruleset::default().handle_access(all).map_err(|e| e.to_string())?.create().map_err(|e| e.to_string())?;
    for one in rules {
        ruleset = ruleset.add_rule(one).map_err(|e| e.to_string())?;
    }
    let status = ruleset.restrict_self().map_err(|e| e.to_string())?;
    if status.ruleset == RulesetStatus::NotEnforced {
        return Err("protection_not_available".into());
    }
    Ok(())
}
