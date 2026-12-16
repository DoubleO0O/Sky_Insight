use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use serde::Serialize;

use crate::counters::{System, TaskIo};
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
    pub system: Option<System>,
    pub processes: Vec<Process>,
    pub unreadable: usize,
    pub dropped: u64,
}

pub struct Sampler {
    desktop: Option<crate::gallery::Installation>,
    boot: String,
    origin: Instant,
    last: Option<Instant>,
    sequence: u64,
    previous: HashMap<u32, Process>,
    cpus: BTreeMap<String, Cpu>,
    hz: u64,
    page_size: u64,
    system: Option<System>,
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

/// Keep only recognized systemd desktop application units. Never infer an
/// application from a shared executable name or a whole user session.
fn application_scope(cgroup: &str) -> Option<String> {
    let path = cgroup.lines().find_map(|s| s.strip_prefix("0::/"))?;
    if path.len() > 4096 || !path.bytes().all(|c| c.is_ascii_graphic()) {
        return None;
    }
    let mut pos = 0;
    let mut app_slice = false;
    for part in path.split('/') {
        pos += part.len();
        if app_slice && part.starts_with("app-") {
            let service = part.strip_suffix(".service").is_some_and(|s| s.len() > 4);
            let scope = part.strip_suffix(".scope").is_some_and(|s| {
                s[4..]
                    .rsplit_once('-')
                    .is_some_and(|(id, tag)| !id.is_empty() && !tag.is_empty())
            });
            if service || scope {
                return Some(format!("/{}", &path[..pos]));
            }
        }
        app_slice |= part == "app.slice";
        pos += 1;
    }
    None
}

pub fn read_process(root: &Path, page_size: u64, with_io: bool) -> io::Result<Process> {
    // Read through the open proc directory so a recycled PID cannot supply a
    // new task's metadata between reads. Directory ownership is a display hint.
    use std::os::fd::AsRawFd;
    let dir = fs::File::open(root)?;
    let bytes = fs::read(format!("/proc/self/fd/{}/stat", dir.as_raw_fd()))?;
    let mut entry = Process::parse(&String::from_utf8_lossy(&bytes), page_size)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid process record"))?;
    entry.uid = dir.metadata().ok().map(|m| m.uid());
    if with_io {
        entry.scope = fs::read_to_string(format!("/proc/self/fd/{}/cgroup", dir.as_raw_fd()))
            .ok()
            .and_then(|s| application_scope(&s));
        let path = format!("/proc/self/fd/{}/io", dir.as_raw_fd());
        match TaskIo::read_at(Path::new(&path)) {
            Ok(data) => entry.io = Some(data),
            Err(reason) => entry.io_error = Some(reason),
        }
    }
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
            desktop: None,
            boot,
            hz,
            page_size,
            origin: Instant::now(),
            last: None,
            sequence: 0,
            previous: HashMap::new(),
            cpus: BTreeMap::new(),
            system: Some(System::default()),
        })
    }

    pub fn lean(mut self) -> Self {
        self.system = None;
        self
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
        let system = self
            .system
            .as_ref()
            .map(|old| System::sample(old, window, self.page_size));
        self.system.clone_from(&system);
        let mut unreadable = 0;
        if self.system.is_some() && self.sequence.is_multiple_of(30) {
            self.desktop = crate::gallery::Installation::detect();
        }
        let mut processes = Vec::with_capacity(self.previous.len());
        for item in fs::read_dir("/proc")? {
            let Ok(entry) = item else {
                unreadable += 1;
                continue;
            };
            let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
                continue;
            };
            match read_process(&entry.path(), self.page_size, self.system.is_some()) {
                Ok(mut p) if p.pid == pid => {
                    if let (Some(old), Some(dt)) = (self.previous.get(&pid), window) {
                        p.cpu = p.rate(old, dt.as_secs_f64(), self.hz);
                        if p.start == old.start
                            && let (Some(current), Some(before)) = (p.io, old.io)
                        {
                            p.io_rates = Some(current.since(before, dt.as_secs_f64()));
                        }
                    }
                    processes.push(p);
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                _ => unreadable += 1,
            }
        }
        if let Some(installation) = &self.desktop {
            installation.identify(&mut processes);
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
            system,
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
    fn desktop_units_keep_full_instance_and_collapse_only_descendant_groups() {
        let scope =
            "/user.slice/user-1.slice/user@1.service/app.slice/app-org.example.Draw-42.scope";
        assert_eq!(
            application_scope(&format!("0::{scope}/render\n")).as_deref(),
            Some(scope)
        );
        let service = "/app.slice/app-gnome-org.example.Draw@other.service";
        assert_eq!(
            application_scope(&format!("0::{service}")).as_deref(),
            Some(service)
        );
    }

    #[test]
    fn generic_slices_and_unrecognized_units_do_not_imply_an_application() {
        for text in [
            "0::/user.slice/session-1.scope",
            "0::/app.slice/terminal.service",
            "0::/app.slice/app-.service",
            "0::/app.slice/app-org.example.scope",
            "0::/system.slice/app-org.example-33.scope",
            "0::/app.slice/app-example\t-3.scope",
        ] {
            assert_eq!(application_scope(text), None);
        }
    }

    #[test]
    fn hotplug_invalidates_the_aggregate_window() {
        let first = BTreeMap::from([("cpu0".to_string(), Cpu([2; 8]))]);
        let second = BTreeMap::from([("cpu1".to_string(), Cpu([4; 8]))]);
        assert!(!same_topology(&first, &second));
    }

    #[test]
    fn emergency_avoids_device_and_io_reads() {
        let snapshot = Sampler::new().unwrap().lean().sample().unwrap();
        assert!(snapshot.system.is_none());
        assert!(
            snapshot
                .processes
                .iter()
                .all(|p| p.io.is_none() && p.io_error.is_none())
        );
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
