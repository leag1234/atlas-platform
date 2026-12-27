#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
//! Atlas Desktop: the interface of an Atlas server in a window of its own, and (in bridge.rs)
//! a bridge from that server to this computer. No logic of Atlas lives here: the server keeps it.

#[cfg(unix)]
mod admin;
mod bridge;
#[cfg(windows)]
mod runner_win;
#[cfg(windows)]
mod agent_win;
#[cfg(target_os = "linux")]
mod confine;
mod helper;
mod link;
mod settings;
mod shell;
mod words;

use std::path::PathBuf;
use tauri::webview::{DownloadEvent, NewWindowResponse};
use tauri::{AppHandle, Manager, Url, WebviewUrl, WebviewWindowBuilder};

pub const MAIN: &str = "main";

/// The address of the server, once chosen; the setup page otherwise.
fn start_url(app: &AppHandle) -> WebviewUrl {
    match settings::load(app).server.and_then(|s| Url::parse(&s).ok()) {
        Some(server) => WebviewUrl::External(server),
        None => WebviewUrl::App("index.html".into()),
    }
}

/// Pages of the chosen server, and the application's own pages, stay in the window.
fn ours(app: &AppHandle, url: &Url) -> bool {
    if matches!(url.scheme(), "tauri" | "about" | "blob" | "data") || url.host_str() == Some("tauri.localhost") {
        return true;
    }
    let server = settings::load(app).server.and_then(|s| Url::parse(&s).ok());
    server.is_some_and(|s| s.origin() == url.origin())
}

/// Another site opens in the person's own browser, never inside Atlas.
fn elsewhere(url: &Url) {
    if matches!(url.scheme(), "http" | "https" | "mailto") {
        let _ = open::that_detached(url.as_str());
    }
}

/// A free name in the downloads folder: "report.pdf", then "report (2).pdf"...
fn destination(url: &Url, proposed: &PathBuf) -> PathBuf {
    let folder = dirs::download_dir().unwrap_or_else(std::env::temp_dir);
    let name = proposed
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .or_else(|| url.path_segments().and_then(|mut s| s.next_back().map(str::to_owned)))
        .filter(|n| !n.is_empty())
        .unwrap_or_else(|| "download".into());
    let path = std::path::Path::new(&name);
    let (stem, ext) = (
        path.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default(),
        path.extension().map(|e| format!(".{}", e.to_string_lossy())).unwrap_or_default(),
    );
    let mut candidate = folder.join(&name);
    let mut n = 2;
    while candidate.exists() {
        candidate = folder.join(format!("{stem} ({n}){ext}"));
        n += 1;
    }
    candidate
}

/// Where a download went, once it ended: in the log, and to the page as an `atlas-download`
/// event (`detail.url`, `detail.saved`, `detail.path`), so the interface can say so.
fn downloaded(app: &AppHandle, url: &Url, path: Option<&PathBuf>, success: bool) {
    let saved = success && path.is_some_and(|p| p.exists());
    let shown = path.map(|p| p.display().to_string()).unwrap_or_default();
    eprintln!("atlas-desktop download {} {} -> {}", if saved { "saved" } else { "failed" }, url.path(), shown);
    if let Some(window) = app.get_webview_window(MAIN) {
        let detail = serde_json::json!({ "url": url.as_str(), "saved": saved, "path": shown });
        let _ = window.eval(format!("window.dispatchEvent(new CustomEvent('atlas-download', {{ detail: {detail} }}));"));
    }
}

static WINDOWS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(1);

/// A page of the server asked for a new window (a link with `target="_blank"`, `window.open`).
/// WebKit's own window for it has no download handler: a file link opened a blank window and
/// saved nothing (Atlas Desktop, 2026-12-27). The window is an Atlas window instead, with the
/// same rules as the main one. It stays hidden until a page is shown in it, so a file only
/// lands in the downloads folder and the window closes once the download ended.
fn popup(app: &AppHandle, url: &Url, features: tauri::webview::NewWindowFeatures) -> NewWindowResponse<tauri::Wry> {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use tauri::webview::PageLoadEvent;
    let label = format!("page-{}", WINDOWS.fetch_add(1, Ordering::Relaxed));
    let shown = Arc::new(AtomicBool::new(false));
    let (nav, opener, saver) = (app.clone(), app.clone(), app.clone());
    let (loaded, ended) = (shown.clone(), shown.clone());
    let built = WebviewWindowBuilder::new(app, &label, WebviewUrl::External("about:blank".parse().expect("blank page")))
        .window_features(features)
        .title("Atlas")
        .visible(false)
        .on_navigation(move |url| {
            let stay = ours(&nav, url);
            if !stay {
                elsewhere(url);
            }
            stay
        })
        .on_new_window(move |url, features| {
            if ours(&opener, &url) {
                popup(&opener, &url, features)
            } else {
                elsewhere(&url);
                NewWindowResponse::Deny
            }
        })
        .on_page_load(move |window, payload| {
            if payload.event() == PageLoadEvent::Started && payload.url().scheme() != "about" && !loaded.swap(true, Ordering::Relaxed) {
                let _ = window.show();
                let _ = window.set_focus();
            }
        })
        .on_download(move |webview, event| {
            match event {
                DownloadEvent::Requested { url, destination: to } => *to = destination(&url, to),
                DownloadEvent::Finished { url, path, success } => {
                    downloaded(&saver, &url, path.as_ref(), success);
                    if !ended.load(Ordering::Relaxed) {
                        let _ = webview.window().close();
                    }
                }
                _ => {}
            }
            true
        })
        .build();
    match built {
        Ok(window) => NewWindowResponse::Create { window },
        Err(why) => {
            eprintln!("atlas-desktop window {} not opened: {why}", url.path());
            NewWindowResponse::Deny
        }
    }
}

fn open_main(app: &AppHandle) -> tauri::Result<()> {
    let nav = app.clone();
    let opener = app.clone();
    let saver = app.clone();
    WebviewWindowBuilder::new(app, MAIN, start_url(app))
        .title("Atlas")
        .inner_size(1200.0, 820.0)
        .min_inner_size(720.0, 520.0)
        .initialization_script(&format!(
            "window.atlasDesktop = Object.freeze({{ version: {:?}, platform: {:?} }});",
            env!("CARGO_PKG_VERSION"),
            std::env::consts::OS
        ))
        .on_navigation(move |url| {
            let stay = ours(&nav, url);
            if !stay {
                elsewhere(url);
            }
            stay
        })
        .on_new_window(move |url, features| {
            if ours(&opener, &url) {
                popup(&opener, &url, features)
            } else {
                elsewhere(&url);
                NewWindowResponse::Deny
            }
        })
        .on_download(move |_webview, event| {
            match event {
                DownloadEvent::Requested { url, destination: to } => *to = destination(&url, to),
                DownloadEvent::Finished { url, path, success } => downloaded(&saver, &url, path.as_ref(), success),
                _ => {}
            }
            true
        })
        .build()?;
    trial_session(app);
    Ok(())
}

/// A server restart (an update, a redeploy) must not leave the window on a loading screen:
/// the page loaded while the server was away never recovers by itself. The server is checked
/// with the window's own session every 10 s; when it comes back after an outage, the window
/// reloads once.
fn watch_server(app: AppHandle) {
    std::thread::spawn(move || {
        let mut was_down = false;
        loop {
            std::thread::sleep(std::time::Duration::from_secs(10));
            let (Some(server), Some(window)) = (
                settings::load(&app).server.and_then(|s| Url::parse(&s).ok()),
                app.get_webview_window(MAIN),
            ) else {
                continue;
            };
            let Ok(cookies) = window.cookies_for_url(server.clone()) else { continue };
            let cookie = cookies.iter().map(|c| format!("{}={}", c.name(), c.value())).collect::<Vec<_>>().join("; ");
            let Ok(health) = server.join("/health") else { continue };
            let mut request = ureq::get(health.as_str()).timeout(std::time::Duration::from_secs(8));
            if !cookie.is_empty() {
                request = request.set("Cookie", &cookie);
            }
            // Down: no answer, or the server behind the front door is not there (502, 503, 504).
            let down = match request.call() {
                Ok(_) => false,
                Err(ureq::Error::Status(code, _)) => matches!(code, 502 | 503 | 504),
                Err(_) => true,
            };
            if was_down && !down {
                let shown = window.clone();
                let _ = app.run_on_main_thread(move || {
                    let _ = shown.reload();
                });
            }
            was_down = down;
        }
    });
}

/// Development builds only: sign the window in with a trial account's session cookie
/// (`ATLAS_DESKTOP_TRIAL_COOKIE` names a file holding `name=value`), so the whole path can be
/// checked without typing a password. Release builds have no such door.
#[cfg(debug_assertions)]
fn trial_session(app: &AppHandle) {
    let (Ok(file), Some(server)) = (std::env::var("ATLAS_DESKTOP_TRIAL_COOKIE"), settings::load(app).server) else { return };
    let (Ok(text), Ok(url), Some(window)) = (std::fs::read_to_string(file), Url::parse(&server), app.get_webview_window(MAIN)) else { return };
    let Some((name, value)) = text.trim().split_once('=') else { return };
    let cookie = tauri::webview::cookie::Cookie::build((name.to_owned(), value.to_owned()))
        .domain(url.host_str().unwrap_or_default().to_owned())
        .path("/")
        .secure(true)
        .http_only(true)
        .build();
    if window.set_cookie(cookie).is_ok() {
        let _ = window.navigate(url);
    }
    // ATLAS_DESKTOP_TRIAL_LINK: relate the computer as if the person had agreed in the menu.
    if std::env::var("ATLAS_DESKTOP_TRIAL_LINK").is_ok() {
        let handle = app.clone();
        std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_secs(6));
            let shown = handle.clone();
            let _ = handle.run_on_main_thread(move || link::start(&shown));
        });
    }
}

#[cfg(not(debug_assertions))]
fn trial_session(_app: &AppHandle) {}

/// From the setup page: the server the person chose. Checked, kept, then opened.
#[tauri::command]
async fn choose_server(app: AppHandle, address: String) -> Result<String, String> {
    let server = settings::normalise(&address)?;
    settings::check(&server).await?;
    let mut kept = settings::load(&app);
    kept.server = Some(server.to_string());
    settings::save(&app, &kept).map_err(|e| e.to_string())?;
    if let Some(window) = app.get_webview_window(MAIN) {
        window.navigate(server.clone()).map_err(|e| e.to_string())?;
    }
    Ok(server.to_string())
}

#[tauri::command]
fn current_server(app: AppHandle) -> Option<String> {
    settings::load(&app).server
}

fn menus(app: &AppHandle) -> tauri::Result<()> {
    use tauri::menu::{Menu, PredefinedMenuItem, Submenu};
    use words::say;
    let state = link::item(app, "state", say("off"), false)?;
    let computer = Submenu::with_items(
        app,
        say("computer"),
        true,
        &[
            &state,
            &PredefinedMenuItem::separator(app)?,
            &link::item(app, "link", say("link"), true)?,
            &link::item(app, "cut", say("cut"), false)?,
            &link::item(app, "forget", say("forget"), true)?,
        ],
    )?;
    let atlas = Submenu::with_items(
        app,
        "Atlas",
        true,
        &[
            &PredefinedMenuItem::about(app, None, None)?,
            &PredefinedMenuItem::separator(app)?,
            &link::item(app, "server", say("server"), true)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::hide(app, None)?,
            &PredefinedMenuItem::quit(app, None)?,
        ],
    )?;
    let edit = Submenu::with_items(
        app,
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(app, None)?,
            &PredefinedMenuItem::redo(app, None)?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, None)?,
            &PredefinedMenuItem::copy(app, None)?,
            &PredefinedMenuItem::paste(app, None)?,
            &PredefinedMenuItem::select_all(app, None)?,
        ],
    )?;
    let view = Submenu::with_items(
        app,
        "View",
        true,
        &[&tauri::menu::MenuItem::with_id(app, "reload", say("reload"), true, Some("CmdOrCtrl+R"))?, &PredefinedMenuItem::fullscreen(app, None)?],
    )?;
    app.set_menu(Menu::with_items(app, &[&atlas, &edit, &view, &computer])?)?;
    app.on_menu_event(|app, event| match event.id().as_ref() {
        "link" => link::consent_then_start(app),
        "cut" => {
            let mut kept = settings::load(app);
            kept.linked = false;
            let _ = settings::save(app, &kept);
            link::stop(app, false);
        }
        "forget" => {
            let mut kept = settings::load(app);
            kept.linked = false;
            let _ = settings::save(app, &kept);
            link::stop(app, true);
        }
        "server" => {
            link::stop(app, false);
            if let Some(window) = app.get_webview_window(MAIN) {
                let _ = window.navigate("tauri://localhost/index.html".parse().expect("app page"));
            }
        }
        "reload" => {
            if let Some(window) = app.get_webview_window(MAIN) {
                let _ = window.reload();
            }
        }
        _ => {}
    });
    Ok(())
}

/// Development builds only: relate this computer with a trial account's session, without a
/// window, and print what the bridge says. `atlas-desktop --bridge-trial ORIGIN COOKIE_FILE FOLDER DATA`
#[cfg(debug_assertions)]
fn bridge_trial(args: &[String]) {
    let (origin, cookie, folder, data) = (&args[2], &args[3], &args[4], &args[5]);
    let server = Url::parse(origin).expect("origin");
    let cookie = std::fs::read_to_string(cookie).expect("cookie file").trim().to_owned();
    let program = link::upterm().expect("link program");
    let bridge = bridge::Bridge::new(data.into(), folder.into(), program, |state| println!("{}", serde_json::to_string(&state).unwrap_or_default()));
    let (tx, rx) = std::sync::mpsc::channel();
    let asked = tx.clone();
    let token_server = server.clone();
    std::thread::spawn(move || {
        std::thread::sleep(std::time::Duration::from_millis(200));
        let _ = asked;
        let _ = token_server;
    });
    let given = link::ask_token(&server, &cookie).expect("token");
    tx.send(bridge::Order::Connect { origin: given.0, token: given.1 }).expect("send");
    let stopper = tx.clone();
    std::thread::spawn(move || {
        let mut line = String::new();
        let _ = std::io::stdin().read_line(&mut line);
        let _ = stopper.send(if line.trim() == "forget" { bridge::Order::Forget } else { bridge::Order::Stop });
    });
    bridge.run(rx, || {});
}

fn main() {
    // `atlas-bridge <op>`: the server's request on a computer this application connected.
    {
        let args: Vec<String> = std::env::args().collect();
        #[cfg(unix)]
        if args.get(1).map(String::as_str) == Some("--sudo") {
            std::process::exit(admin::client(&args[2..]));
        }
        #[cfg(windows)]
        if args.get(1).map(String::as_str) == Some("--guest") {
            std::process::exit(shell::guest());
        }
        #[cfg(target_os = "linux")]
        if args.get(1).map(String::as_str) == Some("--confined") {
            std::process::exit(shell::confined(&args[2..]));
        }
        // Development builds only: serve the SSH agent alone, for a trial (`--agent-serve HOME PIPEFILE`).
        #[cfg(all(windows, debug_assertions))]
        if args.get(1).map(String::as_str) == Some("--agent-serve") {
            let pipe = agent_win::start(std::path::Path::new(args.get(2).map(String::as_str).unwrap_or(""))).unwrap_or_default();
            let _ = std::fs::write(args.get(3).map(String::as_str).unwrap_or("agent-pipe.txt"), &pipe);
            loop {
                std::thread::sleep(std::time::Duration::from_secs(3600));
            }
        }
        #[cfg(windows)]
        if args.get(1).map(String::as_str) == Some("--runner-sh") {
            // Under the dedicated account: the agent pipe and the person's home come as arguments.
            let sock = args.get(3).cloned().unwrap_or_default();
            let home = std::path::PathBuf::from(args.get(4).cloned().unwrap_or_default());
            let prefix = if home.as_os_str().is_empty() { String::new() } else { agent_win::ssh_settings(&home) };
            let mut sh = std::process::Command::new(shell::busybox());
            sh.args(["sh", "-c", &(prefix + args.get(2).map(String::as_str).unwrap_or(""))]);
            if !sock.is_empty() {
                sh.env("SSH_AUTH_SOCK", sock);
            }
            let code = sh.status().ok().and_then(|s| s.code()).unwrap_or(127);
            std::process::exit(code);
        }
        // `--runner-setup HOME [elevated]` / `--runner-removal HOME`: the dedicated account (runner_win.rs).
        #[cfg(windows)]
        if args.get(1).map(String::as_str) == Some("--runner-setup") {
            let home = std::path::PathBuf::from(args.get(2).cloned().unwrap_or_default());
            let app = std::env::current_exe().ok().and_then(|p| p.parent().map(std::path::Path::to_path_buf)).unwrap_or_default();
            match runner_win::setup(&home, &app, args.get(3).map(String::as_str) == Some("elevated")) {
                Ok(()) => { println!("runner ready"); std::process::exit(0) }
                Err(why) => { println!("runner setup failed: {why}"); std::process::exit(1) }
            }
        }
        #[cfg(windows)]
        if args.get(1).map(String::as_str) == Some("--runner-removal") {
            let home = std::path::PathBuf::from(args.get(2).cloned().unwrap_or_default());
            let app = std::env::current_exe().ok().and_then(|p| p.parent().map(std::path::Path::to_path_buf)).unwrap_or_default();
            print!("{}", runner_win::removal(&home, &app));
            std::process::exit(0);
        }
        if args.get(1).map(String::as_str) == Some("--bridge-op") {
            // The work folder comes as the third argument when run under the dedicated account.
            let root = args.get(3).cloned().or_else(|| std::env::var("ATLAS_WORK_ROOT").ok()).unwrap_or_else(|| "~".into());
            std::process::exit(helper::main(args.get(2).map(String::as_str).unwrap_or(""), &root));
        }
    }
    #[cfg(debug_assertions)]
    {
        let args: Vec<String> = std::env::args().collect();
        if args.get(1).map(String::as_str) == Some("--bridge-trial") {
            return bridge_trial(&args);
        }
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(link::Link::default())
        .invoke_handler(tauri::generate_handler![choose_server, current_server])
        .setup(|app| {
            menus(app.handle())?;
            open_main(app.handle())?;
            watch_server(app.handle().clone());
            if settings::load(app.handle()).linked {
                link::start(app.handle());
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Atlas Desktop could not start")
        .run(|app, event| {
            // Quitting ends every access Atlas had to this computer.
            match event {
                tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit => link::stop_and_wait(app),
                _ => {}
            }
        });
}
