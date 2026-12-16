use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;

use crate::procfs::{Cpu, CpuUsage, Memory, Process, system_scale};

#[derive(Serialize, Debug)]
pub struct Frame {
    pub schema: u8,
    pub boot: String,
    pub sequence: u64,
    pub wall_ms: u64,
    pub elapsed_ms: u64,
    pub window_ms: Option<u64>,
    pub scan_us: u64,
    pub ticks_per_second: u64,
    pub cpu: Option<CpuUsage>,
    pub cores: BTreeMap<String, Option<CpuUsage>>,
    pub memory: Option<Memory>,
    pub processes: Vec<Process>,
    pub unreadable: usize,
    pub dropped: u64,
}

pub struct Sampler {
    boot: String,
    origin: Instant,
    last: Option<Instant>,
    sequence: u64,
    previous: HashMap<u32, Process>,
    cpus: BTreeMap<String, Cpu>,
    hz: u64,
    page_size: u64,
}

fn read_cpus() -> io::Result<BTreeMap<String, Cpu>> {
    let data = fs::read_to_string("/proc/stat")?;
    let all: BTreeMap<String, Cpu> = data
        .lines()
        .take_while(|line| line.starts_with("cpu"))
        .filter_map(|line| {
            let (key, columns) = line.split_once(' ')?;
            Some((key.to_owned(), Cpu::parse(columns)?))
        })
        .collect();
    if !all.contains_key("cpu") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "missing CPU totals",
        ));
    }
    Ok(all)
}

fn same_topology(now: &BTreeMap<String, Cpu>, prev: &BTreeMap<String, Cpu>) -> bool {
    now.keys().eq(prev.keys())
}

pub fn read_process(root: &Path, page_size: u64) -> io::Result<Process> {
    // Read through the open proc directory so a recycled PID cannot supply a
    // new task's metadata between reads. Directory ownership is a display hint.
    use std::os::fd::AsRawFd;
    let dir = fs::File::open(root)?;
    let bytes = fs::read(format!("/proc/self/fd/{}/stat", dir.as_raw_fd()))?;
    let mut entry = Process::parse(&String::from_utf8_lossy(&bytes), page_size)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid process record"))?;
    entry.uid = dir.metadata().ok().map(|m| m.uid());
    Ok(entry)
}

impl Sampler {
    pub fn new() -> io::Result<Self> {
        let (hz, page_size) = system_scale()?;
        let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id")?
            .trim()
            .to_owned();
        if boot.is_empty() {
            return Err(io::Error::other("boot identity unavailable"));
        }
        Ok(Self {
            boot,
            hz,
            page_size,
            origin: Instant::now(),
            last: None,
            sequence: 0,
            previous: HashMap::new(),
            cpus: BTreeMap::new(),
        })
    }

    pub fn sample(&mut self) -> io::Result<Frame> {
        let now = Instant::now();
        let wall_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_millis() as u64;
        let window = self.last.map(|last| now.duration_since(last));
        let current = read_cpus()?;
        let usage = |key: &str| current.get(key)?.since(*self.cpus.get(key)?);
        let cpu = same_topology(&current, &self.cpus)
            .then(|| usage("cpu"))
            .flatten();
        let cores = current
            .keys()
            .filter(|s| *s != "cpu")
            .map(|s| (s.clone(), usage(s)))
            .collect();
        let memory = fs::read_to_string("/proc/meminfo")
            .ok()
            .and_then(|s| Memory::parse(&s));
        let mut unreadable = 0;
        let mut processes = Vec::with_capacity(self.previous.len());
        for item in fs::read_dir("/proc")? {
            let Ok(entry) = item else {
                unreadable += 1;
                continue;
            };
            let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
                continue;
            };
            match read_process(&entry.path(), self.page_size) {
                Ok(mut p) if p.pid == pid => {
                    if let (Some(old), Some(dt)) = (self.previous.get(&pid), window) {
                        p.cpu = p.rate(old, dt.as_secs_f64(), self.hz);
                    }
                    processes.push(p);
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                _ => unreadable += 1,
            }
        }
        self.previous.clear();
        self.previous
            .extend(processes.iter().map(|p| (p.pid, p.clone())));
        self.cpus = current;
        self.last = Some(now);
        self.sequence += 1;
        Ok(Frame {
            schema: 1,
            boot: self.boot.clone(),
            sequence: self.sequence,
            wall_ms,
            elapsed_ms: now.duration_since(self.origin).as_millis() as u64,
            window_ms: window.map(|d| d.as_millis() as u64),
            scan_us: now.elapsed().as_micros() as u64,
            ticks_per_second: self.hz,
            cpu,
            cores,
            memory,
            processes,
            unreadable,
            dropped: 0,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hotplug_invalidates_the_aggregate_window() {
        let first = BTreeMap::from([("cpu0".to_string(), Cpu([2; 8]))]);
        let second = BTreeMap::from([("cpu1".to_string(), Cpu([4; 8]))]);
        assert!(!same_topology(&first, &second));
    }

    #[test]
    fn first_snapshot_captures_this_task_without_inventing_a_rate() {
        let mut s = Sampler::new().unwrap();
        let frame = s.sample().unwrap();
        let me = frame
            .processes
            .iter()
            .find(|p| p.pid == std::process::id())
            .unwrap();
        assert!(me.start > 0 && me.cpu.is_none() && frame.cpu.is_none());
        assert!(!frame.cores.is_empty() && frame.memory.is_some());
    }
}
