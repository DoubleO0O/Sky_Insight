//! Device counters use a common monotonic interval, and never bridge missing samples.
use std::collections::{BTreeMap, BTreeSet};
use std::ffi::{OsStr, OsString};
use std::fs;
use std::io::ErrorKind;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::time::Duration;

use serde::Serialize;

fn rate(after: u64, before: u64, seconds: f64) -> Option<f64> {
    if !seconds.is_finite() || seconds <= 0.0 {
        return None;
    }
    Some(after.checked_sub(before)? as f64 / seconds)
}

fn number(input: &str, key: &str) -> Option<u64> {
    input.lines().find_map(|line| {
        let mut pair = line.split_ascii_whitespace();
        if pair.next()? == key {
            pair.next()?.parse().ok()
        } else {
            None
        }
    })
}

#[derive(Clone, Copy, Debug, Serialize)]
pub struct TaskIo {
    pub logical_read: u64,
    pub logical_write: u64,
    pub read: u64,
    pub write: u64,
    pub cancelled_write: Option<i64>,
}

#[derive(Clone, Copy, Debug, Serialize)]
pub struct TaskRates {
    pub logical_read: Option<f64>,
    pub logical_write: Option<f64>,
    pub read: Option<f64>,
    pub write: Option<f64>,
}

impl TaskIo {
    fn parse(text: &str) -> Option<Self> {
        Some(Self {
            logical_read: number(text, "rchar:")?,
            logical_write: number(text, "wchar:")?,
            read: number(text, "read_bytes:")?,
            write: number(text, "write_bytes:")?,
            cancelled_write: text.lines().find_map(|line| {
                line.strip_prefix("cancelled_write_bytes:")?
                    .trim()
                    .parse()
                    .ok()
            }),
        })
    }
    pub fn from_record(record: std::io::Result<&[u8]>) -> Result<Self, &'static str> {
        let bytes = record.map_err(|e| match e.kind() {
            ErrorKind::PermissionDenied => "denied",
            ErrorKind::NotFound => "absent",
            _ => "unreadable",
        })?;
        let text = std::str::from_utf8(bytes).map_err(|_| "unreadable")?;
        Self::parse(text).ok_or("invalid")
    }
    pub fn since(self, previous: Self, seconds: f64) -> TaskRates {
        TaskRates {
            logical_read: rate(self.logical_read, previous.logical_read, seconds),
            logical_write: rate(self.logical_write, previous.logical_write, seconds),
            read: rate(self.read, previous.read, seconds),
            write: rate(self.write, previous.write, seconds),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Partition {
    node: u64,
    index: u64,
    start_sector: u64,
}

fn block_value(path: &Path) -> Option<u64> {
    fs::read_to_string(path).ok()?.trim().parse().ok()
}

fn sysfs_node(path: &Path) -> Option<(u64, u64)> {
    let meta = path.metadata().ok()?;
    meta.is_dir().then(|| (meta.dev(), meta.ino()))
}

// A device number or interface name can be reused during a procfs read.
// Check the underlying node again after looking up the device attributes.
fn sysfs_nodes(root: &Path) -> BTreeMap<OsString, (u64, u64)> {
    let Ok(entries) = fs::read_dir(root) else {
        return BTreeMap::new();
    };
    entries
        .filter_map(Result::ok)
        .filter_map(|entry| Some((entry.file_name(), sysfs_node(&entry.path())?)))
        .collect()
}

// An inaccessible or dangling device link does not prove a virtual device.
fn sysfs_directory(path: &Path) -> Option<bool> {
    match path.symlink_metadata() {
        Ok(meta) if meta.is_symlink() => path.metadata().ok()?.is_dir().then_some(true),
        Ok(meta) => meta.is_dir().then_some(true),
        Err(err) if err.kind() == ErrorKind::NotFound => Some(false),
        Err(_) => None,
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct Disk {
    pub name: String,
    pub major: u32,
    pub minor: u32,
    pub sequence: Option<u64>,
    pub layer: &'static str,
    pub capacity: Option<u64>,
    pub rate_status: &'static str,
    #[serde(skip)]
    partition: Option<Partition>,
    pub read_bytes: u64,
    pub write_bytes: u64,
    pub reads: u64,
    pub writes: u64,
    pub read_ms: u64,
    pub write_ms: u64,
    pub busy_ms: u64,
    pub read_bps: Option<f64>,
    pub write_bps: Option<f64>,
    pub iops: Option<f64>,
    pub latency_ms: Option<f64>,
    pub busy: Option<f64>,
}

impl Disk {
    fn parse(line: &str) -> Option<Self> {
        let mut f = line.split_ascii_whitespace();
        let major = f.next()?.parse().ok()?;
        let minor = f.next()?.parse().ok()?;
        let name = f.next()?.to_string();
        let mut values = [0_u64; 10];
        for v in &mut values {
            *v = f.next()?.parse().ok()?;
        }
        Some(Self {
            name,
            major,
            minor,
            layer: "unknown",
            sequence: None,
            capacity: None,
            rate_status: "unknown_identity",
            partition: None,
            // diskstats always reports 512-byte sectors, including on 4K media.
            read_bytes: values[2].checked_mul(512)?,
            write_bytes: values[6].checked_mul(512)?,
            reads: values[0],
            writes: values[4],
            read_ms: values[3],
            write_ms: values[7],
            busy_ms: values[9],
            read_bps: None,
            write_bps: None,
            iops: None,
            latency_ms: None,
            busy: None,
        })
    }
    fn classify(&mut self, path: &Path) {
        let Ok(node) = path.metadata() else {
            return;
        };
        self.capacity = block_value(&path.join("size")).and_then(|n| n.checked_mul(512));
        let is_partition = match path.join("partition").symlink_metadata() {
            Ok(meta) if meta.is_file() => true,
            Err(err) if err.kind() == ErrorKind::NotFound => false,
            _ => return,
        };
        if is_partition {
            self.layer = "partition";
            // diskseq belongs to the drive. Resolve .. through the sysfs symlink,
            // and distinguish a re-created partition on the same drive.
            self.sequence = block_value(&path.join("../diskseq"));
            if let (Some(index), Some(start_sector)) = (
                block_value(&path.join("partition")),
                block_value(&path.join("start")),
            ) {
                self.partition = Some(Partition {
                    node: node.ino(),
                    index,
                    start_sector,
                });
            }
        } else {
            self.sequence = block_value(&path.join("diskseq"));
            self.layer = match (
                sysfs_directory(&path.join("dm")),
                sysfs_directory(&path.join("md")),
            ) {
                (Some(true), _) | (_, Some(true)) => "mapped",
                (Some(false), Some(false)) => match sysfs_directory(&path.join("device")) {
                    Some(true) => "device",
                    Some(false) => "virtual",
                    None => return,
                },
                _ => return,
            };
        }
        if self.identified() {
            self.rate_status = "baseline";
        }
    }
    fn identified(&self) -> bool {
        self.layer != "unknown"
            && self.sequence.is_some_and(|n| n != 0)
            && (self.layer != "partition" || (self.partition.is_some() && self.capacity.is_some()))
    }
    fn derive(&mut self, old: &Self, seconds: f64) {
        if !self.identified() {
            return;
        }
        if !old.identified() || !seconds.is_finite() || seconds <= 0.0 {
            self.rate_status = "baseline";
            return;
        }
        if (self.major, self.minor, self.sequence) != (old.major, old.minor, old.sequence)
            || self.name != old.name
            || self.layer != old.layer
            || self.partition != old.partition
            || self.capacity != old.capacity
        {
            self.rate_status = "changed";
            return;
        }
        self.rate_status = "counter_reset";
        let Some(ops) = self
            .reads
            .checked_sub(old.reads)
            .and_then(|n| n.checked_add(self.writes.checked_sub(old.writes)?))
        else {
            return;
        };
        let Some(ms) = self
            .read_ms
            .checked_sub(old.read_ms)
            .and_then(|n| n.checked_add(self.write_ms.checked_sub(old.write_ms)?))
        else {
            return;
        };
        if self.read_bytes < old.read_bytes
            || self.write_bytes < old.write_bytes
            || self.busy_ms < old.busy_ms
        {
            return;
        }
        self.rate_status = "ok";
        self.read_bps = rate(self.read_bytes, old.read_bytes, seconds);
        self.write_bps = rate(self.write_bytes, old.write_bytes, seconds);
        self.busy = rate(self.busy_ms, old.busy_ms, seconds).map(|v| v / 10.0);
        self.iops = rate(ops, 0, seconds);
        if ops > 0 {
            self.latency_ms = Some(ms as f64 / ops as f64);
        }
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct Interface {
    pub name: String,
    pub index: Option<u32>,
    pub rx: u64,
    pub tx: u64,
    pub rx_bps: Option<f64>,
    pub tx_bps: Option<f64>,
    pub physical: Option<bool>,
    pub rate_status: &'static str,
    #[serde(skip)]
    node: Option<(u64, u64)>,
}

impl Interface {
    fn parse(line: &str) -> Option<Self> {
        let (key, counters) = line.rsplit_once(':')?;
        let name = key.trim_ascii();
        if name.is_empty() || name.contains('/') || name == "." || name == ".." {
            return None;
        }
        let mut fields = counters.split_ascii_whitespace();
        Some(Self {
            name: name.into(),
            index: None,
            rx: fields.next()?.parse().ok()?,
            tx: fields.nth(7)?.parse().ok()?,
            rx_bps: None,
            tx_bps: None,
            physical: None,
            node: None,
            rate_status: "unknown_identity",
        })
    }

    fn identify(&mut self, root: &Path, before: &BTreeMap<OsString, (u64, u64)>) {
        let Some(&node) = before.get(OsStr::new(&self.name)) else {
            return;
        };
        let path = root.join(&self.name);
        let index = fs::read_to_string(path.join("ifindex"))
            .ok()
            .and_then(|s| s.trim().parse::<u32>().ok())
            .filter(|&n| n > 0);
        let physical = sysfs_directory(&path.join("device"));
        if sysfs_node(&path) != Some(node) {
            self.rate_status = "changed";
            return;
        }
        self.index = index;
        self.physical = physical;
        self.node = Some(node);
        if self.identified() {
            self.rate_status = "baseline";
        }
    }

    fn identified(&self) -> bool {
        self.index.is_some_and(|n| n > 0) && self.node.is_some() && self.physical.is_some()
    }

    fn derive(&mut self, prev: &Self, seconds: f64) {
        if !self.identified() {
            return;
        }
        if !prev.identified() || !seconds.is_finite() || seconds <= 0.0 {
            self.rate_status = "baseline";
            return;
        }
        if self.index != prev.index
            || self.name != prev.name
            || self.node != prev.node
            || self.physical != prev.physical
        {
            self.rate_status = "changed";
            return;
        }
        self.rx_bps = rate(self.rx, prev.rx, seconds);
        self.tx_bps = rate(self.tx, prev.tx, seconds);
        self.rate_status = match (self.rx_bps, self.tx_bps) {
            (Some(_), Some(_)) => "ok",
            (Some(_), None) => "tx_reset",
            (None, Some(_)) => "rx_reset",
            (None, None) => "counter_reset",
        };
    }
}

#[derive(Default, Clone, Debug, Serialize)]
pub struct Pressure {
    pub some_avg10: Option<f64>,
    pub full_avg10: Option<f64>,
    pub some_us: Option<u64>,
    pub full_us: Option<u64>,
    pub stalled: Option<f64>,
}

fn psi(text: &str, mode: &str, key: &str) -> Option<String> {
    let row = text
        .lines()
        .find(|l| l.split_ascii_whitespace().next() == Some(mode))?;
    row.split_ascii_whitespace().find_map(|s| {
        let (k, v) = s.split_once('=')?;
        (k == key).then(|| v.to_owned())
    })
}

impl Pressure {
    fn parse(s: &str) -> Self {
        let average = |mode| {
            psi(s, mode, "avg10")?
                .parse::<f64>()
                .ok()
                .filter(|v| (0.0..=100.0).contains(v))
        };
        let total = |mode| psi(s, mode, "total")?.parse().ok();
        Self {
            some_avg10: average("some"),
            full_avg10: average("full"),
            some_us: total("some"),
            full_us: total("full"),
            stalled: None,
        }
    }
}

#[derive(Default, Debug, Serialize, Clone)]
pub struct System {
    pub disks: BTreeMap<String, Disk>,
    pub interfaces: BTreeMap<String, Interface>,
    pub pressure: BTreeMap<String, Pressure>,
    pub load: Option<[f64; 3]>,
    pub uptime: Option<f64>,
    pub swap_in_pages: Option<u64>,
    pub swap_out_pages: Option<u64>,
    pub swap_in_bps: Option<f64>,
    pub swap_out_bps: Option<f64>,
    pub errors: BTreeMap<String, String>,
}

impl System {
    fn read_disks(
        &mut self,
        last: &Self,
        seconds: f64,
        root: &Path,
        before: &BTreeMap<OsString, (u64, u64)>,
        data: std::io::Result<Vec<u8>>,
    ) {
        let data = match data {
            Ok(bytes) => bytes,
            Err(err) => {
                self.errors
                    .insert("/proc/diskstats".into(), format!("{:?}", err.kind()));
                return;
            }
        };
        let mut incomplete = false;
        let mut numbers = BTreeMap::new();
        let mut conflicts = BTreeSet::new();
        for line in data.split(|&b| b == b'\n').filter(|s| !s.is_empty()) {
            let Some(mut disk) = std::str::from_utf8(line).ok().and_then(Disk::parse) else {
                incomplete = true;
                continue;
            };
            if disk.name.starts_with("ram") || disk.name.starts_with("loop") {
                continue;
            }
            if let Some(other) = numbers.insert((disk.major, disk.minor), disk.name.clone()) {
                conflicts.insert(other);
                conflicts.insert(disk.name.clone());
            }
            let key = format!("{}:{}", disk.major, disk.minor);
            if let Some(&node) = before.get(OsStr::new(&key)) {
                let path = root.join(key);
                disk.classify(&path);
                if sysfs_node(&path) != Some(node) {
                    disk.layer = "unknown";
                    disk.rate_status = "changed";
                    disk.sequence = None;
                    disk.partition = None;
                    disk.capacity = None;
                }
            }
            if let Some(prev) = last.disks.get(&disk.name) {
                disk.derive(prev, seconds);
            }
            if let Some(previous) = self.disks.insert(disk.name.clone(), disk) {
                conflicts.insert(previous.name);
            }
        }
        // Keep unrelated rows, but never use an ambiguous row as a baseline.
        if incomplete || !conflicts.is_empty() {
            for name in conflicts {
                self.disks.remove(&name);
            }
            self.errors
                .insert("/proc/diskstats".into(), "InvalidData".into());
        }
    }

    // Linux interface names are byte strings. One invalid UTF-8 name must
    // not discard the other interfaces or turn a subtotal into a total.
    fn read_network(
        &mut self,
        last: &Self,
        seconds: f64,
        root: &Path,
        before: &BTreeMap<OsString, (u64, u64)>,
        data: std::io::Result<Vec<u8>>,
    ) {
        let data = match data {
            Ok(bytes) => bytes,
            Err(err) => {
                self.errors
                    .insert("/proc/net/dev".into(), format!("{:?}", err.kind()));
                return;
            }
        };
        let mut lines = data.split(|&b| b == b'\n');
        let mut conflicts = BTreeSet::new();
        let mut incomplete = !(lines.next().is_some_and(|s| s.contains(&b'|'))
            && lines.next().is_some_and(|s| s.contains(&b'|')));
        for line in lines.filter(|s| !s.is_empty()) {
            let Some(mut net) = std::str::from_utf8(line).ok().and_then(Interface::parse) else {
                incomplete = true;
                continue;
            };
            net.identify(root, before);
            if let Some(prev) = last.interfaces.get(&net.name) {
                net.derive(prev, seconds);
            }
            if let Some(previous) = self.interfaces.insert(net.name.clone(), net) {
                conflicts.insert(previous.name);
            }
        }
        if incomplete || !conflicts.is_empty() {
            for name in conflicts {
                self.interfaces.remove(&name);
            }
            self.errors
                .insert("/proc/net/dev".into(), "InvalidData".into());
        }
    }

    pub fn sample(last: &Self, interval: Option<Duration>, page_size: u64) -> Self {
        let mut next = Self::default();
        let seconds = interval.map_or(0.0, |d| d.as_secs_f64());
        let net_root = Path::new("/sys/class/net");
        let before = sysfs_nodes(net_root);
        next.read_network(last, seconds, net_root, &before, fs::read("/proc/net/dev"));
        let block_root = Path::new("/sys/dev/block");
        let before = sysfs_nodes(block_root);
        next.read_disks(
            last,
            seconds,
            block_root,
            &before,
            fs::read("/proc/diskstats"),
        );
        let mut read = |file: &str| match fs::read_to_string(file) {
            Ok(value) => Some(value),
            Err(e) => {
                next.errors.insert(file.into(), format!("{:?}", e.kind()));
                None
            }
        };
        for resource in ["cpu", "memory", "io"] {
            if let Some(text) = read(&format!("/proc/pressure/{resource}")) {
                let mut p = Pressure::parse(&text);
                p.stalled = last
                    .pressure
                    .get(resource)
                    .and_then(|prev| rate(p.some_us?, prev.some_us?, seconds))
                    .map(|us| us / 10000.0);
                next.pressure.insert(resource.into(), p);
            }
        }
        if let Some(data) = read("/proc/vmstat") {
            next.swap_in_pages = number(&data, "pswpin");
            next.swap_out_pages = number(&data, "pswpout");
            let bytes = |a: Option<u64>, b: Option<u64>| {
                rate(a?, b?, seconds).map(|n| n * page_size as f64)
            };
            next.swap_in_bps = bytes(next.swap_in_pages, last.swap_in_pages);
            next.swap_out_bps = bytes(next.swap_out_pages, last.swap_out_pages);
        }
        next.load = read("/proc/loadavg").and_then(|s| {
            let mut a = s.split_ascii_whitespace();
            Some([
                a.next()?.parse().ok()?,
                a.next()?.parse().ok()?,
                a.next()?.parse().ok()?,
            ])
        });
        next.uptime =
            read("/proc/uptime").and_then(|s| s.split_ascii_whitespace().next()?.parse().ok());
        next
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disk_broken_rows_do_not_silently_turn_a_subtotal_into_a_total() {
        let input = b"8 0 sda 10 3 13 5 50 7 9 30 0 100 130\n\
                      8 16 bad\xff 10 3 13 5 50 7 9 30 0 100 130\n\
                      8 32 sdc 1 2\n\
                      8 48 sdd 23 0 15 3 0 2 20 0 0 1 4\n";
        let mut sample = System::default();
        sample.read_disks(
            &System::default(),
            1.0,
            Path::new("/sys/dev/block"),
            &BTreeMap::new(),
            Ok(input.to_vec()),
        );
        assert_eq!(sample.errors["/proc/diskstats"], "InvalidData");
        assert_eq!(sample.disks.len(), 2);
        assert_eq!(sample.disks["sda"].read_bytes, 13 * 512);
        assert_eq!(sample.disks["sdd"].write_bytes, 20 * 512);
    }

    #[test]
    fn disk_removed_while_reading_does_not_keep_the_previous_layer() {
        let root = std::env::temp_dir().join(format!("insight-removed-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let before = BTreeMap::from([(OsString::from("8:0"), (1, 42))]);
        let mut sample = System::default();
        sample.read_disks(
            &System::default(),
            1.0,
            &root,
            &before,
            Ok(b"8 0 sda 11 1 10 20 30 40 50 60 0 70 80\n".to_vec()),
        );
        fs::remove_dir(root).unwrap();
        let disk = &sample.disks["sda"];
        assert_eq!((disk.layer, disk.rate_status), ("unknown", "changed"));
        assert_eq!((disk.read_bps, disk.write_bps), (None, None));
        assert_eq!(disk.read_bytes, 5120);
    }

    #[test]
    fn disk_read_errors_are_distinct_from_an_idle_drive() {
        let mut sample = System::default();
        sample.read_disks(
            &System::default(),
            1.0,
            Path::new("/sys/dev/block"),
            &BTreeMap::new(),
            Err(ErrorKind::PermissionDenied.into()),
        );
        assert_eq!(sample.errors["/proc/diskstats"], "PermissionDenied");
        assert!(sample.disks.is_empty());
    }

    #[test]
    fn duplicate_names_mark_device_snapshots_as_incomplete() {
        let mut sample = System::default();
        let input = b"8 0 sda 10 3 13 5 50 7 9 30 0 100 130\n\
                      8 0 sda 20 3 13 5 50 7 9 30 0 100 130\n\
                      8 0 sda 21 3 13 5 50 7 9 30 0 100 130\n\
                      8 16 sdb 22 3 13 5 50 7 9 30 0 100 130\n";
        sample.read_disks(
            &System::default(),
            1.0,
            Path::new("/sys/dev/block"),
            &BTreeMap::new(),
            Ok(input.to_vec()),
        );
        let net = b"Inter-| Receive | Transmit\n face |bytes|bytes\n\
                    net0: 100 0 0 0 0 0 0 0 200\n\
                    net0: 200 0 0 0 0 0 0 0 300\n\
                    net0: 300 0 0 0 0 0 0 0 400\n\
                    net1: 400 0 0 0 0 0 0 0 500\n";
        sample.read_network(
            &System::default(),
            1.0,
            Path::new("/sys/class/net"),
            &BTreeMap::new(),
            Ok(net.to_vec()),
        );
        assert_eq!(sample.errors["/proc/diskstats"], "InvalidData");
        assert_eq!(sample.errors["/proc/net/dev"], "InvalidData");
        // Neither the first nor the last conflicting row can seed a rate.
        assert_eq!(sample.disks.keys().collect::<Vec<_>>(), ["sdb"]);
        assert_eq!(sample.interfaces.keys().collect::<Vec<_>>(), ["net1"]);
    }

    #[test]
    fn conflicting_disk_numbers_force_a_new_baseline_only_for_the_affected_device() {
        let root = std::env::temp_dir().join(format!("insight-alias-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        for key in ["8:0", "8:16"] {
            let path = root.join(key);
            fs::create_dir(&path).unwrap();
            fs::create_dir(path.join("device")).unwrap();
            fs::write(path.join("diskseq"), "42").unwrap();
        }
        let nodes = sysfs_nodes(&root);
        let good = b"8 0 sda 2 0 9 3 4 0 10 4 0 6 7\n8 16 sdb 2 0 8 2 3 0 1 1 0 0 0\n";
        let alias = b"8 0 renamed 2 0 10 3 4 0 10 4 0 6 7\n";
        let mut partial = System::default();
        partial.read_disks(
            &System::default(),
            1.0,
            &root,
            &nodes,
            Ok([&good[..], alias].concat()),
        );
        assert_eq!(partial.errors["/proc/diskstats"], "InvalidData");
        assert_eq!(partial.disks.keys().collect::<Vec<_>>(), ["sdb"]);
        let mut recovered = System::default();
        recovered.read_disks(&partial, 1.0, &root, &nodes, Ok(good.to_vec()));
        assert!(recovered.errors.is_empty());
        assert_eq!(recovered.disks["sda"].rate_status, "baseline");
        assert_eq!(recovered.disks["sda"].read_bps, None);
        assert_eq!(recovered.disks["sdb"].read_bps, Some(0.0));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn disk_unreadable_device_link_is_not_classified_as_a_virtual_disk() {
        let path = std::env::temp_dir().join(format!("insight-unknown-{}", std::process::id()));
        fs::create_dir(&path).unwrap();
        fs::write(path.join("diskseq"), "31").unwrap();
        std::os::unix::fs::symlink("device", path.join("device")).unwrap();
        let mut disk = Disk::parse("8 0 sda 10 3 13 5 50 7 9 30 0 100 130").unwrap();
        disk.classify(&path);
        fs::remove_file(path.join("device")).unwrap();
        fs::remove_dir_all(path).unwrap();
        assert_eq!(
            (disk.layer, disk.rate_status),
            ("unknown", "unknown_identity")
        );
    }

    #[test]
    fn disk_delta_uses_512_byte_sectors_and_read_write_completions() {
        let mut old = Disk::parse("8 0 sda 10 3 13 5 50 7 9 30 0 100 130").unwrap();
        let mut new = Disk::parse("8 0 sda 13 3 21 14 52 7 109 36 0 1100 2500").unwrap();
        old.sequence = Some(7);
        new.sequence = Some(7);
        old.layer = "device";
        new.layer = "device";
        new.derive(&old, 2.0);
        assert_eq!((new.read_bps, new.write_bps), (Some(2048.0), Some(25600.0)));
        assert_eq!(
            (new.latency_ms, new.iops, new.busy),
            (Some(3.0), Some(2.5), Some(50.0))
        );
    }

    #[test]
    fn idle_disk_has_zero_iops_but_no_latency_sample() {
        let mut x = Disk::parse("8 0 sda 10 0 200 1 0 0 0 0 0 0").unwrap();
        x.sequence = Some(8);
        x.layer = "device";
        x.derive(&x.clone(), 1.0);
        assert_eq!((x.iops, x.latency_ms), (Some(0.0), None));
    }

    #[test]
    fn reuse_of_device_number_does_not_inherit_a_rate() {
        let mut old = Disk::parse("8 0 sda 1 0 2 0 0 0 0 0 0 0").unwrap();
        old.sequence = Some(3);
        old.layer = "device";
        let mut new = old.clone();
        new.sequence = Some(4);
        new.derive(&old, 1.0);
        assert!(new.read_bps.is_none());
        assert_eq!(new.rate_status, "changed");
    }

    #[test]
    fn two_unknown_disk_identities_do_not_form_a_baseline() {
        let mut old = Disk::parse("8 0 sda 1 0 2 0 0 0 0 0 0 0").unwrap();
        let mut new = Disk::parse("8 0 sda 3 0 90 8 1 0 4 1 0 8").unwrap();
        old.layer = "device";
        new.layer = "device";
        new.derive(&old, 1.0);
        assert_eq!(
            (
                new.read_bps,
                new.write_bps,
                new.iops,
                new.latency_ms,
                new.busy
            ),
            (None, None, None, None, None)
        );
    }

    #[test]
    fn device_and_partition_with_same_number_and_sequence_cannot_share_rates() {
        let mut disk = Disk::parse("8 0 disk 1 0 2 0 0 0 0 0 0 0").unwrap();
        disk.layer = "device";
        disk.sequence = Some(3);
        let mut partition = disk.clone();
        partition.layer = "partition";
        partition.partition = Some(Partition {
            node: 1,
            index: 1,
            start_sector: 2048,
        });
        partition.capacity = Some(4096);
        disk.capacity = partition.capacity;
        partition.derive(&disk, 1.0);
        assert!(partition.iops.is_none());
        assert_eq!(partition.rate_status, "changed");
    }

    #[test]
    fn partition_rates_require_the_same_drive_node_and_extent() {
        let root = std::env::temp_dir().join(format!("insight-part-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let part = root.join("vda1");
        fs::create_dir(&part).unwrap();
        for (file, value) in [("partition", "1"), ("start", "2048"), ("size", "8192")] {
            fs::write(part.join(file), value).unwrap();
        }
        let sample = || {
            let mut disk = Disk::parse("253 1 vda1 2 0 3 9 12 0 50 7 0 6").unwrap();
            disk.classify(&part);
            disk
        };
        let unknown = sample();
        assert_eq!(unknown.rate_status, "unknown_identity");
        fs::write(root.join("diskseq"), "42\n").unwrap();
        let first = sample();
        assert_eq!(first.sequence, Some(42));
        assert_eq!(first.capacity, Some(4_194_304));
        let mut next = sample();
        next.derive(&first, 1.0);
        assert_eq!((next.rate_status, next.iops), ("ok", Some(0.0)));
        for (field, value) in [("start", "4096"), ("size", "1024"), ("partition", "2")] {
            let path = part.join(field);
            let old = fs::read(&path).unwrap();
            fs::write(&path, value).unwrap();
            let mut moved = sample();
            moved.derive(&first, 1.0);
            assert_eq!(moved.rate_status, "changed", "{field}");
            fs::write(path, old).unwrap();
        }
        let mut recreated = sample();
        recreated.partition.as_mut().unwrap().node ^= 1;
        recreated.derive(&first, 1.0);
        assert!(recreated.iops.is_none());
        fs::write(root.join("diskseq"), "43").unwrap();
        let mut replacement = sample();
        replacement.derive(&first, 1.0);
        assert_eq!(replacement.rate_status, "changed");
        fs::write(part.join("start"), "?").unwrap();
        assert_eq!(sample().rate_status, "unknown_identity");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn mixed_counter_rollback_invalidates_the_disk_window_then_recovers() {
        let mut old = Disk::parse("8 0 sda 5 0 8 3 1 0 4 1 0 8").unwrap();
        old.sequence = Some(7);
        old.layer = "device";
        let mut reset = old.clone();
        reset.reads = 2;
        reset.write_bytes += 2048;
        let mut recovered = reset.clone();
        reset.derive(&old, 1.0);
        assert_eq!(
            (reset.rate_status, reset.write_bps),
            ("counter_reset", None)
        );
        recovered.write_bytes += 4096;
        recovered.derive(&reset, 2.0);
        assert_eq!(
            (recovered.rate_status, recovered.write_bps),
            ("ok", Some(2048.0))
        );
    }

    #[test]
    fn interface_decode_failure_keeps_other_rows_and_marks_the_snapshot_incomplete() {
        let mut system = System::default();
        let data = b"Inter-| Receive | Transmit\n face |bytes|bytes\n\
                     good0: 100 0 0 0 0 0 0 0 200\n\
                     bad\xff: 120 0 0 0 0 0 0 0 700\n\
                     good1: 140 0 0 0 0 0 0 0 500\n";
        system.read_network(
            &System::default(),
            1.0,
            Path::new("/sys/class/net"),
            &BTreeMap::new(),
            Ok(data.to_vec()),
        );
        assert_eq!(system.errors["/proc/net/dev"], "InvalidData");
        assert_eq!(system.interfaces.len(), 2);
        assert_eq!(
            (system.interfaces["good0"].rx, system.interfaces["good1"].tx),
            (100, 500)
        );
    }

    #[test]
    fn interface_permission_errors_are_distinguishable_from_empty_counters() {
        let mut system = System::default();
        system.read_network(
            &System::default(),
            1.0,
            Path::new("/sys/class/net"),
            &BTreeMap::new(),
            Err(std::io::ErrorKind::PermissionDenied.into()),
        );
        assert_eq!(system.errors["/proc/net/dev"], "PermissionDenied");
    }

    #[test]
    fn interface_recreated_with_the_same_name_and_index_needs_a_fresh_baseline() {
        let root = std::env::temp_dir().join(format!("insight-net-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let path = root.join("net0");
        let create = || {
            fs::create_dir(&path).unwrap();
            fs::write(path.join("ifindex"), "7\n").unwrap();
        };
        let read = |nodes, rx| {
            let mut link = Interface::parse(&format!("net0: {rx} 0 0 0 0 0 0 0 200")).unwrap();
            link.identify(&root, nodes);
            link
        };
        create();
        let original = sysfs_nodes(&root);
        let first = read(&original, 20);
        fs::rename(&path, root.join("previous")).unwrap();
        create();
        let during = read(&original, 60);
        assert_eq!(during.rate_status, "changed");
        assert_eq!(during.physical, None);
        let replacement = sysfs_nodes(&root);
        let mut second = read(&replacement, 170);
        assert_eq!(first.index, Some(7));
        assert_eq!(first.index, second.index);
        second.derive(&first, 1.0);
        assert_eq!(second.rate_status, "changed");
        assert_eq!((second.rx_bps, second.tx_bps), (None, None));
        let mut third = read(&replacement, 190);
        third.derive(&second, 1.0);
        assert_eq!((third.rx_bps, third.tx_bps), (Some(20.0), Some(0.0)));
        assert_eq!(third.rate_status, "ok");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn interface_keeps_raw_counters_when_sysfs_identity_is_missing() {
        let mut link = Interface::parse("net0: 100 0 0 0 0 0 0 0 200").unwrap();
        link.identify(Path::new("/sys/class/net"), &BTreeMap::new());
        assert_eq!((link.rx, link.tx), (100, 200));
        assert_eq!((link.index, link.physical), (None, None));
        assert_eq!(link.rate_status, "unknown_identity");
    }

    #[test]
    fn interface_index_zero_does_not_identify_a_link() {
        let mut before = Interface::parse("vpn0: 100 0 0 0 0 0 0 0 200").unwrap();
        before.index = Some(0);
        before.node = Some((1, 201));
        before.physical = Some(false);
        let mut after = before.clone();
        after.derive(&before, 1.0);
        assert_eq!((after.rx_bps, after.tx_bps), (None, None));
    }

    #[test]
    fn interface_type_change_must_break_the_rate_window() {
        let mut before = Interface::parse("net0: 100 0 0 0 0 0 0 0 200").unwrap();
        before.index = Some(7);
        before.node = Some((1, 201));
        before.physical = Some(false);
        let mut after = before.clone();
        after.physical = Some(true);
        after.tx = 5_200;
        after.derive(&before, 1.0);
        assert_eq!((after.rx_bps, after.tx_bps), (None, None));
    }

    #[test]
    fn interface_reset_and_replacement_invalidate_rates() {
        let mut before = Interface::parse("vpn0: 100 0 0 0 0 0 0 0 200 1 0").unwrap();
        before.index = Some(7);
        before.node = Some((1, 201));
        before.physical = Some(false);
        let mut after = before.clone();
        after.tx = 300;
        after.rx = 2;
        after.derive(&before, 2.0);
        assert_eq!((after.rx_bps, after.tx_bps), (None, Some(50.0)));
        assert_eq!(after.rate_status, "rx_reset");
        let mut replacement = before.clone();
        replacement.index = Some(8);
        replacement.derive(&before, 1.0);
        assert!(replacement.tx_bps.is_none());
        assert_eq!(replacement.rate_status, "changed");
    }

    #[test]
    fn missing_process_io_never_becomes_zero() {
        for (kind, expected) in [
            (ErrorKind::PermissionDenied, "denied"),
            (ErrorKind::NotFound, "absent"),
            (ErrorKind::UnexpectedEof, "unreadable"),
        ] {
            assert_eq!(TaskIo::from_record(Err(kind.into())).unwrap_err(), expected);
        }
        assert_eq!(
            TaskIo::from_record(Ok(b"rchar: 0\n")).unwrap_err(),
            "invalid"
        );
        assert_eq!(TaskIo::from_record(Ok(&[0xff])).unwrap_err(), "unreadable");
        let zero = TaskIo::from_record(Ok(b"rchar: 0\nwchar: 0\nread_bytes: 0\nwrite_bytes: 0\n"))
            .unwrap();
        assert_eq!(
            (zero.logical_read, zero.logical_write, zero.read, zero.write),
            (0, 0, 0, 0)
        );
    }

    #[test]
    fn kernel_task_io_keeps_page_cache_and_physical_accounting_separate() {
        let io = TaskIo::parse(
            "rchar: 1\nwchar: 50\nread_bytes: 0\nwrite_bytes: 4096\ncancelled_write_bytes: -1024\n",
        )
        .unwrap();
        assert_eq!(
            (io.logical_write, io.write, io.cancelled_write),
            (50, 4096, Some(-1024))
        );
    }

    #[test]
    fn partial_psi_has_no_artificial_full_pressure() {
        let p = Pressure::parse("some avg10=0.50 avg60=0.01 avg300=0.02 total=12700\n");
        assert_eq!(
            (p.some_avg10, p.full_avg10, p.some_us),
            (Some(0.5), None, Some(12700))
        );
    }
}
