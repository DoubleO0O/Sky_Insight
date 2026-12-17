use std::collections::{BTreeMap, HashMap};
use std::ffi::CStr;
use std::fs;
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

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
    pub suspended_ms: Option<u64>,
    pub window_ms: Option<u64>,
    /// Denominator for whole-machine process rates, only across a stable CPU set.
    pub window_cores: Option<usize>,
    pub scan_us: u64,
    pub ticks_per_second: u64,
    pub cpu: Option<CpuUsage>,
    pub cores: BTreeMap<String, Option<CpuUsage>>,
    pub memory: Option<Memory>,
    pub system: Option<System>,
    pub processes: Vec<Process>,
    pub unreadable: usize,
    pub dropped: u64,
    pub engine_backlog: u8,
}

pub struct Sampler {
    desktop: Option<crate::gallery::Installation>,
    boot: String,
    last: Option<(Instant, u64)>,
    sequence: u64,
    previous: HashMap<u32, Process>,
    cpus: BTreeMap<String, Cpu>,
    hz: u64,
    page_size: u64,
    system: Option<System>,
}

/// Linux CLOCK_BOOTTIME is comparable across collector restarts within a boot.
/// Instant uses CLOCK_MONOTONIC here and stops during suspend.
fn boottime_ms() -> io::Result<u64> {
    let mut stamp = std::mem::MaybeUninit::<libc::timespec>::uninit();
    // SAFETY: stamp is writable and correctly aligned for one timespec.
    if unsafe { libc::clock_gettime(libc::CLOCK_BOOTTIME, stamp.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: a successful clock_gettime initializes the entire timespec.
    let stamp = unsafe { stamp.assume_init() };
    Ok(stamp.tv_sec as u64 * 1000 + stamp.tv_nsec as u64 / 1_000_000)
}

fn suspension(before: u64, after: u64, active: Duration) -> Option<u64> {
    let diff = after
        .saturating_sub(before)
        .saturating_sub(active.as_millis() as u64);
    // Allow for scheduling and rounding between the two clock reads.
    (diff > 250).then_some(diff)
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

fn window_cores(now: &BTreeMap<String, Cpu>, prev: &BTreeMap<String, Cpu>) -> Option<usize> {
    // A replacement can change the set without changing its size. The "cpu"
    // entry holds the aggregate counters and is not itself a logical CPU.
    if now.len() > 1 && now.keys().eq(prev.keys()) {
        Some(now.len() - 1)
    } else {
        None
    }
}

fn cpu_usage(
    key: &str,
    current: &BTreeMap<String, Cpu>,
    previous: &BTreeMap<String, Cpu>,
    window: Option<Duration>,
    capacity: Option<usize>,
    hz: u64,
) -> Option<CpuUsage> {
    let count = if key == "cpu" { capacity? } else { 1 };
    let expected = window?.as_secs_f64() * hz as f64 * count as f64;
    current.get(key)?.since(*previous.get(key)?, expected)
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

/// Reuse one scratch buffer for the current scan. Open every field relative
/// to the same proc directory even if its PID has since been recycled.
#[derive(Default)]
struct ProcessReader {
    buffer: Vec<u8>,
}

impl ProcessReader {
    fn field(&mut self, dir: &fs::File, name: &CStr) -> io::Result<&[u8]> {
        const LIMIT: u64 = 1024 * 1024;
        let flags = libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NOFOLLOW;
        // SAFETY: dir stays open and name is NUL-terminated. These flags
        // cannot create a file, so openat takes no mode argument.
        let fd = unsafe { libc::openat(dir.as_raw_fd(), name.as_ptr(), flags) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: openat returned a fresh descriptor. Transfer ownership once.
        let file = unsafe { fs::File::from_raw_fd(fd) };
        self.buffer.clear();
        if file.take(LIMIT + 1).read_to_end(&mut self.buffer)? as u64 > LIMIT {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "oversized proc record",
            ));
        }
        Ok(&self.buffer)
    }

    fn process(&mut self, root: &Path, page_size: u64, with_io: bool) -> io::Result<Process> {
        let dir = fs::File::open(root)?;
        let bytes = self.field(&dir, c"stat")?;
        let mut entry = Process::parse(&String::from_utf8_lossy(bytes), page_size)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid process record"))?;
        entry.uid = dir.metadata().ok().map(|m| m.uid());
        if with_io {
            entry.scope = self
                .field(&dir, c"cgroup")
                .ok()
                .and_then(|s| std::str::from_utf8(s).ok())
                .and_then(application_scope);
            match TaskIo::from_record(self.field(&dir, c"io")) {
                Ok(data) => entry.io = Some(data),
                Err(reason) => entry.io_error = Some(reason),
            }
        }
        Ok(entry)
    }
}

// Field 22 of /proc/PID/stat truncates CLOCK_BOOTTIME to USER_HZ ticks.
// Before that tick ends, even a matching PID, start, owner and name could
// describe a successor. Never expose the first read of such a task.
fn birth_wait_ms(start: u64, now_ms: u64, hz: u64) -> u64 {
    let end = start.saturating_add(1).saturating_mul(1000).div_ceil(hz);
    end.saturating_sub(now_ms).min(1000_u64.div_ceil(hz))
}

fn reread_new_tasks(
    tasks: &mut Vec<Process>,
    first_tick: u64,
    second_tick: u64,
    mut read: impl FnMut(u32) -> io::Result<Process>,
) -> usize {
    let mut missed = 0;
    tasks.retain_mut(|task| {
        if task.start < first_tick {
            return true;
        }
        match read(task.pid) {
            Ok(current) if current.pid == task.pid && current.start < second_tick => {
                *task = current;
                true
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => false,
            _ => {
                missed += 1;
                false
            }
        }
    });
    missed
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
        let elapsed_ms = boottime_ms()?;
        let wall_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_millis() as u64;
        let suspended_ms = self
            .last
            .and_then(|(last, before)| suspension(before, elapsed_ms, now.duration_since(last)));
        let window = self
            .last
            .filter(|_| suspended_ms.is_none())
            .map(|(last, _)| now.duration_since(last));
        if suspended_ms.is_some() {
            self.cpus.clear();
        }
        let current = read_cpus()?;
        let window_cores = window.and_then(|_| window_cores(&current, &self.cpus));
        let usage = |key: &str| cpu_usage(key, &current, &self.cpus, window, window_cores, self.hz);
        let cpu = usage("cpu");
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
        let mut latest_start = 0;
        let mut reader = ProcessReader::default();
        let first_tick = elapsed_ms.saturating_mul(self.hz) / 1000;
        for item in fs::read_dir("/proc")? {
            let Ok(entry) = item else {
                unreadable += 1;
                continue;
            };
            let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
                continue;
            };
            match reader.process(&entry.path(), self.page_size, self.system.is_some()) {
                Ok(p) if p.pid == pid => {
                    latest_start = latest_start.max(p.start);
                    processes.push(p);
                }
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                _ => unreadable += 1,
            }
        }
        if latest_start >= first_tick {
            // One shared wait on the collector thread, at most one tick.
            // The second cutoff must precede reopening any proc directory.
            let mut at = boottime_ms()?;
            let delay = birth_wait_ms(latest_start, at, self.hz);
            if delay > 0 {
                std::thread::sleep(Duration::from_millis(delay));
                at = boottime_ms()?;
            }
            let second_tick = at.saturating_mul(self.hz) / 1000;
            unreadable += reread_new_tasks(&mut processes, first_tick, second_tick, |pid| {
                let path = format!("/proc/{pid}");
                reader.process(Path::new(&path), self.page_size, self.system.is_some())
            });
        }
        if let Some(dt) = window {
            for p in &mut processes {
                if let Some(old) = self.previous.get(&p.pid) {
                    p.cpu = p.rate(old, dt.as_secs_f64(), self.hz);
                    if p.start == old.start
                        && let (Some(current), Some(before)) = (p.io, old.io)
                    {
                        p.io_rates = Some(current.since(before, dt.as_secs_f64()));
                    }
                }
            }
        }
        if let Some(installation) = &self.desktop {
            installation.identify(&mut processes);
        }
        self.previous.clear();
        self.previous
            .extend(processes.iter().map(|p| (p.pid, p.clone())));
        self.cpus = current;
        self.last = Some((now, elapsed_ms));
        self.sequence += 1;
        Ok(Frame {
            schema: 1,
            boot: self.boot.clone(),
            sequence: self.sequence,
            wall_ms,
            elapsed_ms,
            suspended_ms,
            window_ms: window.map(|d| d.as_millis() as u64),
            window_cores,
            scan_us: now.elapsed().as_micros() as u64,
            ticks_per_second: self.hz,
            cpu,
            cores,
            memory,
            system,
            processes,
            unreadable,
            dropped: 0,
            engine_backlog: 0,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_shared_wait_is_bounded_even_for_a_future_start() {
        assert_eq!(birth_wait_ms(12, 129, 100), 1);
        assert_eq!(birth_wait_ms(12, 130, 100), 0);
        assert_eq!(birth_wait_ms(12, 135, 100), 0);
        assert_eq!(birth_wait_ms(12, 120, 100), 10);
        assert_eq!(birth_wait_ms(u64::MAX, 120, 100), 10);
        assert_eq!(birth_wait_ms(12, 49, 250), 3);
    }

    fn task(pid: u32, start: u64) -> Process {
        let line = format!("{pid} (same) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 0 1 0 {start} 32 4");
        Process::parse(&line, 4096).unwrap()
    }

    #[test]
    fn linked_fields_cannot_borrow_another_tasks_counters() {
        let root = std::env::temp_dir().join(format!("insight-field-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        fs::write(
            root.join("stat"),
            "82 (owner) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 0 1 0 38 32 4",
        )
        .unwrap();
        fs::write(
            root.join("other"),
            "rchar: 40\nwchar: 2\nread_bytes: 4\nwrite_bytes: 1\n",
        )
        .unwrap();
        std::os::unix::fs::symlink("other", root.join("io")).unwrap();
        let row = ProcessReader::default().process(&root, 4096, true).unwrap();
        for name in ["stat", "other", "io"] {
            fs::remove_file(root.join(name)).unwrap();
        }
        fs::remove_dir(root).unwrap();
        assert_eq!((row.pid, row.start), (82, 38));
        assert!(row.io.is_none());
        assert_eq!(row.io_error, Some("unreadable"));
    }

    #[test]
    fn scratch_space_never_supplies_a_previous_record_or_a_truncated_prefix() {
        let root = std::env::temp_dir().join(format!("insight-buffer-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let dir = fs::File::open(&root).unwrap();
        let mut reader = ProcessReader::default();
        let path = root.join("stat");
        let long = vec![b'a'; 16_385];
        fs::write(&path, &long).unwrap();
        assert_eq!(reader.field(&dir, c"stat").unwrap(), long);
        assert_eq!(
            reader.field(&dir, c"io").unwrap_err().kind(),
            io::ErrorKind::NotFound
        );
        fs::write(&path, b"short").unwrap();
        assert_eq!(reader.field(&dir, c"stat").unwrap(), b"short");
        fs::File::create(&path)
            .unwrap()
            .set_len(1024 * 1024 + 1)
            .unwrap();
        let oversized = reader.field(&dir, c"stat").unwrap_err();
        fs::write(&path, []).unwrap();
        assert!(reader.field(&dir, c"stat").unwrap().is_empty());
        drop(dir);
        fs::remove_file(path).unwrap();
        fs::remove_dir(root).unwrap();
        assert_eq!(oversized.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn an_open_proc_directory_stops_yielding_data_after_reaping() {
        let mut child = std::process::Command::new("true").spawn().unwrap();
        let directory = fs::File::open(format!("/proc/{}", child.id()));
        assert!(child.wait().unwrap().success());
        let mut reader = ProcessReader::default();
        let error = reader.field(&directory.unwrap(), c"stat").unwrap_err();
        assert!(matches!(
            error.raw_os_error(),
            Some(libc::ENOENT | libc::ESRCH)
        ));
    }

    #[test]
    fn full_and_emergency_reads_keep_one_identity_without_carrying_io() {
        let mut reader = ProcessReader::default();
        let root = Path::new("/proc/self");
        let full = reader.process(root, 4096, true).unwrap();
        let lean = reader.process(root, 4096, false).unwrap();
        assert_eq!(full.pid, std::process::id());
        assert_eq!(
            (full.pid, full.start, full.uid),
            (lean.pid, lean.start, lean.uid)
        );
        assert!(full.io.is_some() || full.io_error.is_some());
        assert!(lean.io.is_none() && lean.io_error.is_none() && lean.scope.is_none());
    }

    #[test]
    fn same_tick_replacement_only_exposes_the_fresh_record() {
        let mut rows = vec![task(40, 7), task(41, 8)];
        let skipped = reread_new_tasks(&mut rows, 8, 9, |pid| {
            assert_eq!(pid, 41);
            let mut replacement = task(pid, 8);
            replacement.threads = 17;
            replacement.uid = Some(3000);
            Ok(replacement)
        });
        assert_eq!(skipped, 0);
        assert_eq!(rows.len(), 2);
        assert_eq!((rows[1].threads, rows[1].uid), (17, Some(3000)));
        assert_eq!(rows[0].threads, 1);
    }

    #[test]
    fn disappeared_or_still_ambiguous_tasks_never_get_an_actionable_row() {
        let mut rows = vec![task(12, 8), task(13, 8), task(14, 8), task(15, 8)];
        let skipped = reread_new_tasks(&mut rows, 8, 9, |pid| match pid {
            12 => Err(io::ErrorKind::NotFound.into()),
            13 => Err(io::ErrorKind::PermissionDenied.into()),
            14 => Ok(task(92, 8)),
            _ => Ok(task(pid, 9)),
        });
        assert!(rows.is_empty());
        assert_eq!(skipped, 3);
    }

    #[test]
    fn missing_cpu_ticks_do_not_look_like_a_measured_percentage() {
        let mut previous = BTreeMap::new();
        let mut current = BTreeMap::new();
        for (key, ticks) in [("cpu", 140), ("cpu0", 100), ("cpu1", 40)] {
            previous.insert(key.to_owned(), Cpu([0; 8]));
            current.insert(key.to_owned(), Cpu([ticks, 0, 0, 0, 0, 0, 0, 0]));
        }
        let window = Some(Duration::from_secs(1));
        let capacity = window_cores(&current, &previous);
        assert_eq!(capacity, Some(2));
        let read = |key| cpu_usage(key, &current, &previous, window, capacity, 100).unwrap();
        let total = read("cpu");
        assert_eq!((total.elapsed_ticks, total.expected_ticks), (140, 200.0));
        assert!(total.busy.is_none() && total.iowait.is_none());
        assert_eq!(read("cpu0").busy, Some(100.0));
        assert!(read("cpu1").busy.is_none());
        assert!(cpu_usage("cpu", &current, &previous, None, capacity, 100).is_none());
        previous.remove("cpu1");
        let capacity = window_cores(&current, &previous);
        assert!(capacity.is_none());
        assert!(cpu_usage("cpu", &current, &previous, window, capacity, 100).is_none());
    }

    #[test]
    fn distinguish_suspend_from_a_long_active_interval() {
        assert_eq!(suspension(500, 61500, Duration::from_secs(1)), Some(60_000));
        assert_eq!(suspension(500, 61500, Duration::from_secs(61)), None);
        assert_eq!(suspension(500, 1501, Duration::from_secs(1)), None);
        assert_eq!(suspension(500, 499, Duration::ZERO), None);
    }

    #[test]
    fn resume_starts_fresh_baselines_for_cpu_tasks_and_devices() {
        let mut sampler = Sampler::new().unwrap();
        let before = sampler.sample().unwrap();
        assert!(before.elapsed_ms <= boottime_ms().unwrap());
        sampler.last = Some((Instant::now(), before.elapsed_ms.saturating_sub(60_000)));
        let frame = sampler.sample().unwrap();
        assert!(frame.suspended_ms.is_some());
        assert!(frame.window_cores.is_none());
        assert!(frame.window_ms.is_none() && frame.cpu.is_none());
        assert!(frame.cores.values().all(Option::is_none));
        assert!(
            frame
                .processes
                .iter()
                .all(|p| p.cpu.is_none() && p.io_rates.is_none())
        );
        let system = frame.system.unwrap();
        assert!(system.swap_out_bps.is_none());
        assert!(system.interfaces.values().all(|i| i.rx_bps.is_none()));
        assert!(system.disks.values().all(|d| d.write_bps.is_none()));
    }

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
        let map = |id: &str| {
            BTreeMap::from([
                ("cpu".to_string(), Cpu([2; 8])),
                (id.to_string(), Cpu([2; 8])),
            ])
        };
        let first = map("cpu0");
        let second = map("cpu1");
        assert_eq!(window_cores(&first, &first), Some(1));
        assert_eq!(window_cores(&first, &second), None);
        assert_eq!(window_cores(&second, &first), None);
    }

    #[test]
    fn changed_cpu_membership_only_invalidates_one_aggregate_interval() {
        let mut s = Sampler::new().unwrap().lean();
        let initial = s.sample().unwrap();
        assert_eq!(initial.window_cores, None);
        s.cpus.insert("cpu-test".into(), Cpu([0; 8]));
        let changed = s.sample().unwrap();
        assert!(changed.cpu.is_none() && changed.window_cores.is_none());
        let stable = s.sample().unwrap();
        assert_eq!(stable.window_cores, Some(stable.cores.len()));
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
