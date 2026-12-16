//! A private, read-only NDJSON stream. No listening socket, privilege or daemon.
mod counters;
mod gallery;
mod procfs;
mod sampler;

use std::io::{self, BufRead, Write};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use sampler::{Frame, Sampler};

#[derive(Default)]
struct Mailbox {
    latest: Option<io::Result<Frame>>,
    closed: bool,
    dropped: u64,
}

enum Request {
    Interval(Duration),
    Refresh,
    Quit,
}

fn commands(sender: mpsc::SyncSender<Request>) {
    for line in io::stdin().lock().lines().map_while(Result::ok) {
        let command = match line.trim() {
            "quit" => break,
            "sample" => Request::Refresh,
            other => {
                let Some(ms) = other
                    .strip_prefix("interval ")
                    .and_then(|s| s.parse::<u64>().ok())
                else {
                    continue;
                };
                if !(250..=60_000).contains(&ms) {
                    continue;
                }
                Request::Interval(Duration::from_millis(ms))
            }
        };
        if sender.send(command).is_err() {
            return;
        }
    }
    let _ = sender.send(Request::Quit);
}

fn stream(mut sampler: Sampler) -> io::Result<()> {
    let (tx, rx) = mpsc::sync_channel(4);
    thread::Builder::new()
        .name("controls".into())
        .spawn(move || commands(tx))?;
    let mailbox = Arc::new((Mutex::new(Mailbox::default()), Condvar::new()));
    let producer = Arc::clone(&mailbox);
    thread::Builder::new()
        .name("procfs".into())
        .spawn(move || {
            let (slot, ready) = &*producer;
            let mut interval = Duration::from_secs(1);
            loop {
                let start = Instant::now();
                let mut sample = sampler.sample();
                {
                    let mut state = slot.lock().unwrap_or_else(|e| e.into_inner());
                    if state.latest.is_some() {
                        state.dropped += 1;
                    }
                    if let Ok(frame) = sample.as_mut() {
                        frame.dropped = state.dropped;
                        frame.engine_backlog = u8::from(state.latest.is_some());
                    }
                    state.latest = Some(sample);
                    ready.notify_one();
                }
                loop {
                    let timeout = interval.saturating_sub(start.elapsed());
                    match rx.recv_timeout(timeout) {
                        Ok(Request::Interval(period)) => interval = period,
                        Ok(Request::Refresh) | Err(mpsc::RecvTimeoutError::Timeout) => break,
                        Ok(Request::Quit) | Err(mpsc::RecvTimeoutError::Disconnected) => {
                            slot.lock().unwrap_or_else(|e| e.into_inner()).closed = true;
                            ready.notify_one();
                            return;
                        }
                    }
                }
            }
        })?;
    let (slot, ready) = &*mailbox;
    let mut output = io::BufWriter::new(io::stdout().lock());
    loop {
        let item = {
            let lock = slot.lock().unwrap_or_else(|e| e.into_inner());
            let mut state = ready
                .wait_while(lock, |s| !s.closed && s.latest.is_none())
                .unwrap_or_else(|e| e.into_inner());
            if state.closed {
                return Ok(());
            }
            state.latest.take()
        };
        match item {
            Some(Ok(frame)) => serde_json::to_writer(&mut output, &frame)?,
            Some(Err(e)) => {
                serde_json::to_writer(&mut output, &serde_json::json!({"error":e.to_string()}))?
            }
            None => continue,
        }
        writeln!(output)?;
        output.flush()?;
    }
}

fn main() -> io::Result<()> {
    match std::env::args().nth(1).as_deref() {
        Some("--once") => {
            serde_json::to_writer(io::stdout().lock(), &Sampler::new()?.sample()?)?;
            println!();
        }
        Some("--stream") => stream(Sampler::new()?)?,
        Some("--emergency-stream") => stream(Sampler::new()?.lean())?,
        Some("--version") => println!("sky-insight-engine {}", env!("CARGO_PKG_VERSION")),
        _ => println!("sky-insight-engine --once | --stream | --emergency-stream | --version"),
    }
    Ok(())
}
