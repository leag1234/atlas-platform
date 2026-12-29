//! Local speech engine of Atlas dictation: tinyasr behind a Unix socket.
//!
//! The recogniser is third-party native code, so it runs here, in a process of its own that has
//! no network, no secret and no writable path (see atlas-dictation-engine@.service), and never
//! inside an Atlas process. The language policy is not here: Atlas decides which language to open
//! (services/stt/dictation_language.py); this program only listens, identifies and recognises.
//!
//! One connection is one conversation of requests, each answered by exactly one JSON reply.
//! Request: kind (1 byte), payload length (u32, little endian), payload.
//!   'I'                       the languages the installed models cover, and the version
//!   'V' PCM                   speech probabilities, one per 512 samples (state kept)
//!   'L' PCM                   the likeliest languages of that audio, best first, and its speech
//!   'O' language              open a recognition in that language (replaces the open one)
//!   'A' PCM                   more audio for the open recognition
//!   'F'                       end of audio: the last words
//! Reply: length (u32, little endian), JSON. {"error": code} for a refusal. PCM is mono 16 kHz
//! signed 16-bit little endian. Nothing is written to disk; nothing heard or recognised is logged.

use std::cell::Cell;
use std::collections::HashMap;
use std::io::{Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tinyasr::{Event, Models, Options, Session, Vad, VadState, Word};

const CHUNK: usize = 512; // samples per speech probability
const MAX_PAYLOAD: usize = 2 * 16_000 * 32; // 32 s of audio
const IDLE: Duration = Duration::from_secs(120); // a silent client is gone
const RANKED: usize = 12;

struct Settings {
    socket: PathBuf,
    models: PathBuf,
    sessions: usize,
    cache: usize,
    preload: Vec<String>,
    prefer: HashMap<String, String>,
}

/// A recogniser file: its name ("fr-de") lists the languages it covers.
struct Recogniser {
    name: String,
    path: PathBuf,
}

struct Engine {
    settings: Settings,
    recognisers: Vec<Recogniser>,
    language: HashMap<String, usize>,
    loaded: Mutex<Vec<(usize, Arc<Models>)>>, // most recently used last
    lid: tinyasr::lid::Model,
    vad: Vad,
    open: AtomicUsize,
}

impl Engine {
    fn new(settings: Settings) -> Result<Engine, String> {
        let mut recognisers = Vec::new();
        for entry in std::fs::read_dir(&settings.models).map_err(|e| format!("models: {e}"))? {
            let path = entry.map_err(|e| e.to_string())?.path();
            if path.extension().is_some_and(|e| e == "tzf") {
                let name = path.file_stem().unwrap_or_default().to_string_lossy().into_owned();
                recognisers.push(Recogniser { name, path });
            }
        }
        // The most specialised recogniser of a language wins, unless --prefer names one.
        recognisers.sort_by_key(|r| (r.name.split('-').count(), r.name.clone()));
        let mut language = HashMap::new();
        for (index, recogniser) in recognisers.iter().enumerate() {
            for code in recogniser.name.split('-') {
                let preferred = settings.prefer.get(code) == Some(&recogniser.name);
                if preferred || !language.contains_key(code) {
                    language.insert(code.to_string(), index);
                }
            }
        }
        if language.is_empty() {
            return Err("models: no recogniser found".into());
        }
        let vad_file = std::fs::read(settings.models.join("silero_vad.onnx")).map_err(|e| format!("vad: {e}"))?;
        let mut lid = tinyasr::lid::Model::from_file(settings.models.join("tinylid.bin"))?;
        lid.set_vad(&vad_file)?;
        let engine = Engine {
            vad: Vad::from_onnx(&vad_file)?,
            lid,
            recognisers,
            language,
            loaded: Mutex::new(Vec::new()),
            open: AtomicUsize::new(0),
            settings,
        };
        for code in engine.settings.preload.clone() {
            engine.models(&code)?;
        }
        Ok(engine)
    }

    /// The recogniser of a language, loaded on demand; the least recently used one leaves the
    /// cache first (a session still using it keeps it alive until it ends).
    fn models(&self, code: &str) -> Result<Arc<Models>, String> {
        // "ku-Sorani" is a variant of "ku": the same recogniser, which is given the full code.
        let base = code.split('-').next().unwrap_or(code);
        let index = *self.language.get(base).ok_or("language")?;
        let mut loaded = self.loaded.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(at) = loaded.iter().position(|(i, _)| *i == index) {
            let entry = loaded.remove(at);
            loaded.push(entry);
        } else {
            let models = Models::load_file(&self.recognisers[index].path, self.settings.models.join("silero_vad.onnx"))
                .map_err(|_| "model")?;
            while loaded.len() >= self.settings.cache.max(1) {
                loaded.remove(0);
            }
            loaded.push((index, Arc::new(models)));
        }
        Ok(loaded.last().expect("just pushed").1.clone())
    }

    fn info(&self) -> String {
        let mut codes: Vec<String> = self.language.keys().map(|c| quoted(c)).collect();
        codes.sort();
        format!("{{\"version\":{},\"languages\":[{}],\"sessions\":{},\"open\":{}}}", tinyasr::version(), codes.join(","), self.settings.sessions, self.open.load(Ordering::Relaxed))
    }

    fn identify(&self, audio: &[f32]) -> String {
        let speech = self.lid.speech(audio).unwrap_or_default();
        let seconds = speech.len() as f64 / 16_000.0;
        let mut ranked = Vec::new();
        if !speech.is_empty() {
            let probabilities = self.lid.predict(&speech, tinyasr::lid::Mode::Fast);
            for (code, p) in self.lid.top(&probabilities, RANKED) {
                ranked.push(format!("[{},{p:.4}]", quoted(code)));
            }
        }
        format!("{{\"speech_s\":{seconds:.2},\"languages\":[{}]}}", ranked.join(","))
    }
}

/// Processor time of the calling thread (s).
fn worked() -> f64 {
    #[repr(C)]
    struct Timespec {
        seconds: i64,
        nanoseconds: i64,
    }
    unsafe extern "C" {
        fn clock_gettime(clock: i32, time: *mut Timespec) -> i32;
    }
    const CLOCK_THREAD_CPUTIME_ID: i32 = 3; // Linux
    let mut time = Timespec { seconds: 0, nanoseconds: 0 };
    // SAFETY: `time` is a valid, exclusively borrowed timespec (64-bit Linux layout).
    unsafe { clock_gettime(CLOCK_THREAD_CPUTIME_ID, &mut time) };
    time.seconds as f64 + time.nanoseconds as f64 / 1e9
}

/// The clock the library times its steps with. It spaces its re-decodes by how long they take,
/// which keeps a session live on a busy host, but it also drops its streaming pass for the rest
/// of the session once a step looks very slow: a step counts for its elapsed time, up to three
/// times its processor time, so that waiting for a processor once does not degrade a dictation.
fn step_clock() -> Box<dyn Fn() -> f64> {
    let last = Cell::new((Instant::now(), worked(), 0.0f64));
    Box::new(move || {
        let (then, before, total) = last.get();
        let (now, after) = (Instant::now(), worked());
        let total = total + (now - then).as_secs_f64().min(3.0 * (after - before));
        last.set((now, after, total));
        total
    })
}

/// One open recognition counted against the limit; the count falls whatever ends it.
struct Slot<'a>(&'a AtomicUsize);

impl<'a> Slot<'a> {
    fn take(count: &'a AtomicUsize, limit: usize) -> Option<Slot<'a>> {
        count.try_update(Ordering::SeqCst, Ordering::SeqCst, |n| (n < limit).then_some(n + 1)).ok()?;
        Some(Slot(count))
    }
}

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

fn quoted(text: &str) -> String {
    let mut out = String::from("\"");
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn words(list: &[Word]) -> String {
    let items: Vec<String> = list.iter().map(|w| format!("[{},{:.2},{:.2},{}]", quoted(&w.text), w.start, w.end, w.join)).collect();
    format!("[{}]", items.join(","))
}

/// The words made final, commit by commit, and the open words if they changed.
fn changes(events: Vec<Event>) -> String {
    let (mut finals, mut open) = (Vec::new(), None);
    for event in events {
        match event {
            Event::Commit(list) if !list.is_empty() => finals.push(words(&list)),
            Event::Partial { open: mut list, tail } => {
                list.extend(tail);
                open = Some(words(&list));
            }
            _ => {}
        }
    }
    format!("{{\"final\":[{}],\"open\":{}}}", finals.join(","), open.unwrap_or_else(|| "null".into()))
}

fn samples(pcm: &[u8]) -> Vec<f32> {
    pcm.chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0).collect()
}

struct Client {
    stream: UnixStream,
}

impl Client {
    fn receive(&mut self) -> Option<(u8, Vec<u8>)> {
        let mut head = [0u8; 5];
        self.stream.read_exact(&mut head).ok()?;
        let length = u32::from_le_bytes([head[1], head[2], head[3], head[4]]) as usize;
        if length > MAX_PAYLOAD {
            return None;
        }
        let mut payload = vec![0u8; length];
        self.stream.read_exact(&mut payload).ok()?;
        Some((head[0], payload))
    }

    fn reply(&mut self, json: &str) -> Option<()> {
        let mut out = (json.len() as u32).to_le_bytes().to_vec();
        out.extend_from_slice(json.as_bytes());
        self.stream.write_all(&out).ok()
    }

    fn refuse(&mut self, code: &str) -> Option<()> {
        self.reply(&format!("{{\"error\":{}}}", quoted(code)))
    }
}

/// The requests that need no open recognition.
fn listen(engine: &Engine, client: &mut Client, state: &mut VadState, rest: &mut Vec<f32>, kind: u8, payload: &[u8]) -> Option<()> {
    match kind {
        b'I' => client.reply(&engine.info()),
        b'V' => {
            rest.extend(samples(payload));
            let mut out = Vec::new();
            let whole = rest.len() / CHUNK * CHUNK;
            for chunk in rest[..whole].chunks_exact(CHUNK) {
                out.push(format!("{:.3}", engine.vad.chunk(state, chunk)));
            }
            rest.drain(..whole);
            client.reply(&format!("{{\"speech\":[{}]}}", out.join(",")))
        }
        b'L' => client.reply(&engine.identify(&samples(payload))),
        _ => client.refuse("request"),
    }
}

/// What a connection does next: wait for a language to open, or open this one.
enum Next {
    Idle,
    Open(String),
}

/// One recognition, from its opening to its end; None when the client left.
fn recognise(engine: &Engine, client: &mut Client, state: &mut VadState, rest: &mut Vec<f32>, code: &str) -> Option<Next> {
    let Some(_slot) = Slot::take(&engine.open, engine.settings.sessions) else {
        client.refuse("busy")?;
        return Some(Next::Idle);
    };
    let models = match engine.models(code) {
        Ok(models) => models,
        Err(error) => {
            client.refuse(&error)?;
            return Some(Next::Idle);
        }
    };
    let options = Options { clock: Some(step_clock()), ..Options::default() };
    let Ok(mut session) = Session::new(&models, code, options) else {
        client.refuse("language")?;
        return Some(Next::Idle);
    };
    client.reply(&format!("{{\"language\":{}}}", quoted(session.lang())))?;
    loop {
        let (kind, payload) = client.receive()?;
        match kind {
            b'A' => client.reply(&changes(session.push(&samples(&payload))))?,
            b'F' => {
                client.reply(&changes(session.finish()))?;
                return Some(Next::Idle);
            }
            b'O' => return String::from_utf8(payload).ok().map(Next::Open),
            _ => listen(engine, client, state, rest, kind, &payload)?,
        }
    }
}

fn idle(engine: &Engine, client: &mut Client, state: &mut VadState, rest: &mut Vec<f32>) -> Option<Next> {
    loop {
        let (kind, payload) = client.receive()?;
        match kind {
            b'O' => return String::from_utf8(payload).ok().map(Next::Open),
            b'A' | b'F' => client.refuse("closed")?,
            _ => listen(engine, client, state, rest, kind, &payload)?,
        }
    }
}

fn converse(engine: &Engine, stream: UnixStream) {
    let _ = stream.set_read_timeout(Some(IDLE));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));
    let mut client = Client { stream };
    let (mut state, mut rest) = (VadState::new(), Vec::new());
    let mut next = Some(Next::Idle);
    while let Some(step) = next {
        next = match step {
            Next::Idle => idle(engine, &mut client, &mut state, &mut rest),
            Next::Open(code) => recognise(engine, &mut client, &mut state, &mut rest, &code),
        };
    }
}

fn serve(engine: Arc<Engine>) -> Result<(), String> {
    let path = engine.settings.socket.clone();
    let _ = std::fs::remove_file(&path);
    let listener = UnixListener::bind(&path).map_err(|e| format!("socket: {e}"))?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o660)).map_err(|e| format!("socket: {e}"))?;
    eprintln!("ready: {} languages, {} sessions", engine.language.len(), engine.settings.sessions);
    // Each dictation holds up to three connections: listening, recognising, replaying.
    let connections = Arc::new(AtomicUsize::new(0));
    for stream in listener.incoming() {
        let Ok(stream) = stream else { continue };
        let (engine, connections) = (engine.clone(), connections.clone());
        let limit = 4 * engine.settings.sessions + 8;
        let started = std::thread::Builder::new().stack_size(8 << 20).spawn(move || {
            let Some(_slot) = Slot::take(&connections, limit) else { return };
            if catch_unwind(AssertUnwindSafe(|| converse(&engine, stream))).is_err() {
                eprintln!("a connection ended on an internal error");
            }
        });
        if started.is_err() {
            eprintln!("no thread for a connection");
        }
    }
    Ok(())
}

/// Loads every recogniser once: each language its file name promises must open.
fn check(engine: &Engine) -> Result<(), String> {
    for recogniser in &engine.recognisers {
        let start = Instant::now();
        let models = Models::load_file(&recogniser.path, engine.settings.models.join("silero_vad.onnx"))?;
        for code in recogniser.name.split('-') {
            Session::new(&models, code, Options::default()).map_err(|e| format!("{}: {code}: {e}", recogniser.name))?;
        }
        println!("{} {:?} {} ms", recogniser.name, models.langs(), start.elapsed().as_millis());
    }
    let mut missing: Vec<&str> = engine.lid.languages().iter().map(String::as_str).filter(|c| !engine.language.contains_key(c.split('-').next().unwrap_or(c))).collect();
    missing.sort();
    println!("identified but not covered: {missing:?}");
    Ok(())
}

fn settings() -> Result<(Settings, bool), String> {
    let mut s = Settings { socket: PathBuf::new(), models: PathBuf::new(), sessions: 4, cache: 4, preload: Vec::new(), prefer: HashMap::new() };
    let mut only_check = false;
    let mut arguments = std::env::args().skip(1);
    while let Some(name) = arguments.next() {
        if name == "--check" {
            only_check = true;
            continue;
        }
        let value = arguments.next().ok_or(format!("{name}: a value is expected"))?;
        let number = || value.parse::<usize>().map_err(|_| format!("{name}: a number is expected"));
        match name.as_str() {
            "--socket" => s.socket = PathBuf::from(&value),
            "--models" => s.models = PathBuf::from(&value),
            "--sessions" => s.sessions = number()?,
            "--cache" => s.cache = number()?,
            "--preload" => s.preload = value.split(',').filter(|c| !c.is_empty()).map(String::from).collect(),
            "--prefer" => {
                for pair in value.split(',') {
                    let (code, file) = pair.split_once('=').ok_or("--prefer: LANGUAGE=MODEL is expected")?;
                    s.prefer.insert(code.into(), file.into());
                }
            }
            _ => return Err(format!("unknown option {name}")),
        }
    }
    if s.models == Path::new("") || (s.socket == Path::new("") && !only_check) {
        return Err("--models and --socket are required".into());
    }
    Ok((s, only_check))
}

fn main() {
    let result = settings().and_then(|(settings, only_check)| {
        let engine = Engine::new(settings)?;
        if only_check { check(&engine) } else { serve(Arc::new(engine)) }
    });
    if let Err(error) = result {
        eprintln!("{error}");
        std::process::exit(1);
    }
}
