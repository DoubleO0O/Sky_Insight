//! Optional, local display hints for packaged Sky Gallery. No hint authorizes
//! process control. Only the fixed launcher prefix is compared, never emitted.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::Read;
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;

use serde::Serialize;

use crate::procfs::Process;

const LAUNCHER: &[u8] = b"/usr/bin/python3\0-sB\0/usr/lib/sky-gallery/launcher.py\0";
const DECODER: &[u8] = b"/usr/bin/python3\0-IB\0/app/worker.py\0";

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Role {
    Main,
    Sandbox,
    Decoder,
}

#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
pub struct Member {
    pid: u32,
    start: u64,
    role: Role,
}

type FileId = (u64, u64);

fn trusted_file(path: &str) -> Option<FileId> {
    let meta = fs::metadata(path).ok()?;
    (meta.is_file() && meta.uid() == 0 && meta.mode() & 0o022 == 0)
        .then(|| (meta.dev(), meta.ino()))
}

pub struct Installation {
    owner: u32,
    interpreter: FileId,
    sandbox: Option<FileId>,
}

impl Installation {
    pub fn detect() -> Option<Self> {
        trusted_file("/usr/lib/sky-gallery/launcher.py")?;
        Some(Self {
            owner: fs::metadata("/proc/self").ok()?.uid(),
            interpreter: trusted_file("/usr/bin/python3")?,
            sandbox: trusted_file("/usr/bin/bwrap"),
        })
    }

    fn role(&self, task: &Process) -> Option<Role> {
        if task.uid != Some(self.owner) || !matches!(task.name.as_str(), "python3" | "bwrap") {
            return None;
        }
        let dir = File::open(format!("/proc/{}", task.pid)).ok()?;
        let root = format!("/proc/self/fd/{}", dir.as_raw_fd());
        let exe = fs::metadata(format!("{root}/exe")).ok()?;
        let id = (exe.dev(), exe.ino());
        let role = if id == self.interpreter {
            let mut args = File::open(format!("{root}/cmdline")).ok()?;
            let mut data = [0; LAUNCHER.len()];
            args.read_exact(&mut data[..DECODER.len()]).ok()?;
            if data[..DECODER.len()] == *DECODER {
                Role::Decoder
            } else {
                if data[..DECODER.len()] != LAUNCHER[..DECODER.len()] {
                    return None;
                }
                args.read_exact(&mut data[DECODER.len()..]).ok()?;
                if data != LAUNCHER {
                    return None;
                }
                Role::Main
            }
        } else if Some(id) == self.sandbox {
            Role::Sandbox
        } else {
            return None;
        };
        let stat = fs::read(format!("{root}/stat")).ok()?;
        let current = Process::parse(&String::from_utf8_lossy(&stat), 1)?;
        (current.pid == task.pid && current.start == task.start && current.parent == task.parent)
            .then_some(role)
    }

    pub fn identify(&self, tasks: &mut [Process]) {
        let entries: HashMap<_, _> = tasks
            .iter()
            .filter_map(|t| Some((t.pid, (t.start, t.parent, self.role(t)?))))
            .collect();
        for task in tasks {
            task.gallery = member(&entries, task.pid);
        }
    }
}

fn member(entries: &HashMap<u32, (u64, u32, Role)>, pid: u32) -> Option<Member> {
    let &(mut start, mut parent, role) = entries.get(&pid)?;
    let mut root = pid;
    let mut kind = role;
    // A decoder must descend from the matched launcher via its sandbox.
    // Reject missing parents, cycles and inconsistent start times.
    for depth in 0..=4 {
        if kind == Role::Main {
            if role == Role::Decoder && depth < 2 {
                return None;
            }
            return Some(Member {
                pid: root,
                start,
                role,
            });
        }
        let &(older, ancestor, parent_kind) = entries.get(&parent)?;
        if older > start || parent_kind == Role::Decoder {
            return None;
        }
        root = parent;
        (start, parent, kind) = (older, ancestor, parent_kind);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sandbox_descendants_share_the_launcher_instance() {
        let entries = HashMap::from([
            (5, (9, 1, Role::Main)),
            (7, (10, 5, Role::Sandbox)),
            (8, (10, 7, Role::Sandbox)),
            (9, (10, 8, Role::Decoder)),
        ]);
        assert_eq!(
            member(&entries, 9),
            Some(Member {
                pid: 5,
                start: 9,
                role: Role::Decoder
            })
        );
    }

    #[test]
    fn unrelated_decoders_and_recycled_or_cyclic_parents_are_not_attributed() {
        let entries = HashMap::from([
            (1, (10, 0, Role::Main)),
            (2, (15, 1, Role::Decoder)),
            (3, (9, 1, Role::Sandbox)),
            (4, (10, 5, Role::Sandbox)),
            (5, (10, 4, Role::Sandbox)),
            (6, (14, 91, Role::Decoder)),
        ]);
        for pid in 2..=6 {
            assert_eq!(member(&entries, pid), None);
        }
    }
}
