//! Device counters use a common monotonic interval, and never bridge missing samples.
use std::collections::BTreeMap;
use std::fs;
use std::io::ErrorKind;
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
    pub fn read_at(path: &Path) -> Result<Self, &'static str> {
        let text = fs::read_to_string(path).map_err(|e| match e.kind() {
            ErrorKind::PermissionDenied => "denied",
            ErrorKind::NotFound => "absent",
            _ => "unreadable",
        })?;
        Self::parse(&text).ok_or("invalid")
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

#[derive(Clone, Debug, Serialize)]
pub struct Disk {
    pub name: String,
    pub major: u32,
    pub minor: u32,
    pub sequence: Option<u64>,
    pub layer: &'static str,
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
    fn classify(&mut self) {
        let path = format!("/sys/dev/block/{}:{}", self.major, self.minor);
        let path = Path::new(&path);
        if !path.is_dir() {
            return;
        }
        self.sequence = fs::read_to_string(path.join("diskseq"))
            .ok()
            .and_then(|s| s.trim().parse().ok());
        self.layer = if path.join("partition").exists() {
            "partition"
        } else if path.join("dm").is_dir() || path.join("md").is_dir() {
            "mapped"
        } else if path.join("device").exists() {
            "device"
        } else {
            "virtual"
        };
    }
    fn derive(&mut self, old: &Self, seconds: f64) {
        if (self.major, self.minor, self.sequence) != (old.major, old.minor, old.sequence)
            || self.name != old.name
        {
            return;
        }
        self.read_bps = rate(self.read_bytes, old.read_bytes, seconds);
        self.write_bps = rate(self.write_bytes, old.write_bytes, seconds);
        self.busy = rate(self.busy_ms, old.busy_ms, seconds).map(|v| v / 10.0);
        let Some(ops) = self
            .reads
            .checked_sub(old.reads)
            .and_then(|n| n.checked_add(self.writes.checked_sub(old.writes)?))
        else {
            return;
        };
        self.iops = rate(ops, 0, seconds);
        if ops > 0 && seconds > 0.0 {
            self.latency_ms = self
                .read_ms
                .checked_sub(old.read_ms)
                .and_then(|n| n.checked_add(self.write_ms.checked_sub(old.write_ms)?))
                .map(|ms| ms as f64 / ops as f64);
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
    pub physical: bool,
}

impl Interface {
    fn parse(line: &str) -> Option<Self> {
        let (key, counters) = line.rsplit_once(':')?;
        let name = key.trim();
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
            physical: false,
        })
    }
    fn derive(&mut self, prev: &Self, seconds: f64) {
        if self.index.is_none() || self.index != prev.index || self.name != prev.name {
            return;
        }
        self.rx_bps = rate(self.rx, prev.rx, seconds);
        self.tx_bps = rate(self.tx, prev.tx, seconds);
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
    pub fn sample(last: &Self, interval: Option<Duration>, page_size: u64) -> Self {
        let mut next = Self::default();
        let seconds = interval.map_or(0.0, |d| d.as_secs_f64());
        let mut read = |file: &str| match fs::read_to_string(file) {
            Ok(value) => Some(value),
            Err(e) => {
                next.errors.insert(file.into(), format!("{:?}", e.kind()));
                None
            }
        };
        if let Some(data) = read("/proc/diskstats") {
            for mut disk in data.lines().filter_map(Disk::parse) {
                if disk.name.starts_with("ram") || disk.name.starts_with("loop") {
                    continue;
                }
                disk.classify();
                if let Some(prev) = last.disks.get(&disk.name) {
                    disk.derive(prev, seconds);
                }
                next.disks.insert(disk.name.clone(), disk);
            }
        }
        if let Some(data) = read("/proc/net/dev") {
            for mut net in data.lines().skip(2).filter_map(Interface::parse) {
                let base = Path::new("/sys/class/net").join(&net.name);
                net.index = fs::read_to_string(base.join("ifindex"))
                    .ok()
                    .and_then(|s| s.trim().parse().ok());
                net.physical = base.join("device").exists();
                if let Some(prev) = last.interfaces.get(&net.name) {
                    net.derive(prev, seconds);
                }
                next.interfaces.insert(net.name.clone(), net);
            }
        }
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
    fn disk_delta_uses_512_byte_sectors_and_read_write_completions() {
        let old = Disk::parse("8 0 sda 10 3 13 5 50 7 9 30 0 100 130").unwrap();
        let mut new = Disk::parse("8 0 sda 13 3 21 14 52 7 109 36 0 1100 2500").unwrap();
        new.derive(&old, 2.0);
        assert_eq!((new.read_bps, new.write_bps), (Some(2048.0), Some(25600.0)));
        assert_eq!(
            (new.latency_ms, new.iops, new.busy),
            (Some(3.0), Some(2.5), Some(50.0))
        );
    }

    #[test]
    fn idle_disk_has_zero_iops_but_no_latency_sample() {
        let mut x = Disk::parse("8 1 sda1 10 0 200 1 0 0 0 0 0 0").unwrap();
        x.derive(&x.clone(), 1.0);
        assert_eq!((x.iops, x.latency_ms), (Some(0.0), None));
    }

    #[test]
    fn reuse_of_device_number_does_not_inherit_a_rate() {
        let old = Disk::parse("8 0 sda 1 0 2 0 0 0 0 0 0 0").unwrap();
        let mut new = old.clone();
        new.sequence = Some(4);
        new.derive(&old, 1.0);
        assert!(new.read_bps.is_none());
    }

    #[test]
    fn interface_reset_and_replacement_invalidate_rates() {
        let mut before = Interface::parse("vpn0: 100 0 0 0 0 0 0 0 200 1 0").unwrap();
        before.index = Some(7);
        let mut after = before.clone();
        after.tx = 300;
        after.rx = 2;
        after.derive(&before, 2.0);
        assert_eq!((after.rx_bps, after.tx_bps), (None, Some(50.0)));
        let mut replacement = before.clone();
        replacement.index = Some(8);
        replacement.derive(&before, 1.0);
        assert!(replacement.tx_bps.is_none());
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
