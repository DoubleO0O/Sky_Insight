//! Decode Linux procfs counters without treating a missing observation as zero.
use std::collections::HashMap;
use std::io;

use crate::counters::{TaskIo, TaskRates};
use serde::Serialize;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Cpu(pub [u64; 8]);

#[derive(Debug, Clone, Serialize)]
pub struct CpuUsage {
    pub busy: Option<f64>,
    pub iowait: Option<f64>,
    pub busy_ticks: u64,
    pub iowait_ticks: u64,
    pub elapsed_ticks: u64,
    pub expected_ticks: f64,
}

impl Cpu {
    pub fn parse(columns: &str) -> Option<Self> {
        let mut fields = columns.split_ascii_whitespace();
        let mut ticks = [0; 8];
        // guest and guest_nice are already included in user and nice.
        for value in &mut ticks {
            *value = fields.next()?.parse().ok()?;
        }
        Some(Self(ticks))
    }

    pub fn since(&self, before: Self, expected_ticks: f64) -> Option<CpuUsage> {
        if !expected_ticks.is_finite() || expected_ticks <= 0.0 {
            return None;
        }
        let mut delta = [0_u64; 8];
        for (i, output) in delta.iter_mut().enumerate() {
            *output = self.0[i].checked_sub(before.0[i])?;
        }
        let elapsed_ticks = delta.iter().try_fold(0_u64, |s, v| s.checked_add(*v))?;
        if elapsed_ticks == 0 && expected_ticks <= 8.0 {
            return None;
        }
        // Each of the eight USER_HZ columns is quantized independently.
        // A large difference from monotonic time is a warning, never a
        // correction factor. Preserve counters for independent inspection.
        let drift = (elapsed_ticks as f64 - expected_ticks).abs();
        let credible = elapsed_ticks > 0 && drift <= (expected_ticks * 0.10).max(8.0);
        let percent = |t: u64| credible.then(|| 100.0 * t as f64 / elapsed_ticks as f64);
        let busy_ticks = elapsed_ticks - delta[3] - delta[4];
        Some(CpuUsage {
            busy: percent(busy_ticks),
            iowait: percent(delta[4]),
            busy_ticks,
            iowait_ticks: delta[4],
            elapsed_ticks,
            expected_ticks,
        })
    }
}

#[derive(Debug, Serialize)]
pub struct Memory {
    pub total: u64,
    pub available: Option<u64>,
    pub used: Option<u64>,
    pub cache: Option<u64>,
    pub swap_total: Option<u64>,
    pub swap_used: Option<u64>,
}

pub fn kib_fields(text: &str) -> HashMap<&str, u64> {
    text.lines()
        .filter_map(|line| {
            let (name, raw) = line.split_once(':')?;
            let mut parts = raw.split_ascii_whitespace();
            let value = parts.next()?.parse::<u64>().ok()?;
            if parts.next()? != "kB" {
                return None;
            }
            Some((name, value.checked_mul(1024)?))
        })
        .collect()
}

impl Memory {
    pub fn parse(text: &str) -> Option<Self> {
        let values = kib_fields(text);
        let bytes = |key: &str| values.get(key).copied();
        let total = bytes("MemTotal").filter(|n| *n > 0)?;
        let available = bytes("MemAvailable").filter(|n| *n <= total);
        let swap_total = bytes("SwapTotal");
        Some(Self {
            total,
            available,
            used: available.map(|free| total - free),
            cache: bytes("Cached"),
            swap_total,
            swap_used: swap_total.and_then(|total| total.checked_sub(bytes("SwapFree")?)),
        })
    }
}

#[derive(Debug, Serialize, Clone)]
pub struct Process {
    pub pid: u32,
    pub start: u64,
    pub name: String,
    pub state: char,
    pub parent: u32,
    pub threads: u32,
    pub nice: i32,
    pub uid: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scope: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub gallery: Option<crate::gallery::Member>,
    pub ticks: u64,
    pub virtual_bytes: u64,
    pub rss: Option<u64>,
    pub cpu: Option<f64>,
    pub io: Option<TaskIo>,
    pub io_rates: Option<TaskRates>,
    pub io_error: Option<&'static str>,
}

impl Process {
    /// Field 2 is enclosed in parentheses but may itself contain ')', spaces or LF.
    pub fn parse(stat: &str, page_size: u64) -> Option<Self> {
        let (pid, rest) = stat.split_once(" (")?;
        let (name, fields) = rest.rsplit_once(") ")?;
        let mut fields = fields.split_ascii_whitespace();
        let state = fields.next()?.chars().next()?;
        let parent = fields.next()?.parse().ok()?;
        let user: u64 = fields.nth(9)?.parse().ok()?; // 14
        let kernel = fields.next()?.parse().ok()?;
        let nice = fields.nth(3)?.parse().ok()?; // 19
        let threads = fields.next()?.parse().ok()?;
        let start = fields.nth(1)?.parse().ok()?; // 22
        let virtual_bytes = fields.next()?.parse().ok()?;
        let rss = fields
            .next()?
            .parse::<u64>()
            .ok()
            .and_then(|n| n.checked_mul(page_size));
        Some(Self {
            pid: pid.parse().ok()?,
            name: name
                .chars()
                .map(|c| {
                    if c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}')
                    {
                        '�'
                    } else {
                        c
                    }
                })
                .collect(),
            state,
            parent,
            threads,
            nice,
            start,
            virtual_bytes,
            rss,
            ticks: user.checked_add(kernel)?,
            uid: None,
            scope: None,
            gallery: None,
            cpu: None,
            io: None,
            io_rates: None,
            io_error: None,
        })
    }

    pub fn rate(&self, previous: &Self, duration: f64, hz: u64) -> Option<f64> {
        if self.pid != previous.pid || self.start != previous.start || duration <= 0.0 || hz == 0 {
            return None;
        }
        let elapsed = self.ticks.checked_sub(previous.ticks)?;
        Some(elapsed as f64 * 100.0 / (duration * hz as f64))
    }
}

pub fn system_scale() -> io::Result<(u64, u64)> {
    fn positive(key: libc::c_int) -> io::Result<u64> {
        // SAFETY: sysconf takes one integer selector, has no pointer parameters,
        // borrows nothing, and returns a signed long. Reject unsupported values.
        let value = unsafe { libc::sysconf(key) };
        if value > 0 {
            Ok(value as u64)
        } else {
            Err(io::Error::other("invalid kernel counter unit"))
        }
    }
    Ok((positive(libc::_SC_CLK_TCK)?, positive(libc::_SC_PAGESIZE)?))
}

#[cfg(test)]
mod tests {
    use super::*;
    const LINE: &str = "501 (a) b\nc) S 18 1 2 3 4 5 6 7 8 9 120 30 5 6 20 -4 3 0 889 65536 8 0";

    #[test]
    fn guest_time_is_not_counted_twice() {
        let end = Cpu::parse("20 10 10 30 10 5 5 10 10 5").unwrap();
        let usage = end.since(Cpu([0; 8]), 100.0).unwrap();
        assert_eq!(
            (usage.busy, usage.iowait, usage.elapsed_ticks),
            (Some(60.0), Some(10.0), 100)
        );
    }

    #[test]
    fn iowait_regression_invalidates_window() {
        assert!(
            Cpu([20, 0, 0, 11, 2, 0, 0, 0])
                .since(Cpu([0, 0, 0, 0, 3, 0, 0, 0]), 30.0)
                .is_none()
        );
    }

    #[test]
    fn zero_elapsed_is_missing() {
        let cpu = Cpu([2; 8]);
        assert!(cpu.since(cpu, 0.0).is_none());
        assert!(cpu.since(cpu, 3.0).is_none());
        let stopped = cpu.since(cpu, 100.0).unwrap();
        assert!(stopped.busy.is_none() && stopped.iowait.is_none());
        assert_eq!(stopped.elapsed_ticks, 0);
    }

    #[test]
    fn cpu_clock_guard_preserves_raw_counters_and_never_rescales_percentages() {
        for (ticks, expected) in [(1196, 2007.2), (1509, 2009.3), (450, 400.0)] {
            let end = Cpu([ticks - 101, 0, 0, 100, 1, 0, 0, 0]);
            let usage = end.since(Cpu([0; 8]), expected).unwrap();
            assert_eq!((usage.busy, usage.iowait), (None, None));
            assert_eq!(usage.busy_ticks, ticks - 101);
            assert_eq!(usage.iowait_ticks, 1);
            assert_eq!(usage.elapsed_ticks, ticks);
        }
        let rounded = Cpu([10, 0, 0, 10, 0, 0, 0, 0]);
        let normal = rounded.since(Cpu([0; 8]), 25.0).unwrap();
        assert_eq!(normal.busy, Some(50.0));
        assert_eq!(normal.iowait, Some(0.0));
        assert!(rounded.since(Cpu([0; 8]), f64::NAN).is_none());
    }

    #[test]
    fn proc_stat_preserves_identity_across_odd_names() {
        let p = Process::parse(LINE, 4096).unwrap();
        assert_eq!(
            (p.pid, p.parent, p.name.as_str(), p.start, p.ticks),
            (501, 18, "a) b�c", 889, 150)
        );
        assert_eq!(
            (p.nice, p.threads, p.virtual_bytes, p.rss),
            (-4, 3, 65536, Some(32768))
        );
    }

    #[test]
    fn process_utilization_can_exceed_one_core() {
        let p = Process::parse(LINE, 4096).unwrap();
        let mut baseline = p.clone();
        baseline.ticks = 0;
        assert_eq!(p.rate(&baseline, 1.0, 100), Some(150.0));
    }

    #[test]
    fn same_pid_different_start_cannot_inherit_cpu_time() {
        let p = Process::parse(LINE, 4096).unwrap();
        let mut old = p.clone();
        old.start -= 1;
        assert!(p.rate(&old, 1.0, 100).is_none());
    }

    #[test]
    fn malformed_fields_are_rejected() {
        for input in ["", "15 (a) S 1", "2 (a", "x (b) R"] {
            assert!(Process::parse(input, 4096).is_none());
        }
    }

    #[test]
    fn absent_available_is_not_free_or_zero() {
        let mem = Memory::parse("MemTotal: 16 kB\nMemFree: 1 kB\n").unwrap();
        assert_eq!(mem.used, None);
    }

    #[test]
    fn kernel_kilobytes_use_binary_scale() {
        let mem = Memory::parse(
            "MemTotal: 20 kB\nMemAvailable: 15 kB\nSwapFree: 0 kB\nSwapTotal: 0 kB\n",
        )
        .unwrap();
        assert_eq!((mem.used, mem.swap_used), (Some(5120), Some(0)));
    }

    #[test]
    fn bad_units_or_overflow_are_not_observations() {
        assert!(Memory::parse("MemTotal: 18446744073709551615 kB").is_none());
        assert!(Memory::parse("MemTotal: 1 MB").is_none());
    }
}
