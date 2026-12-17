# 依赖与接口

程序由一个普通用户 Rust 进程采集数据，GTK4 原生窗口通过私有管道读取快照。PyGObject 复用发行版的 GTK、GIO 和 Cairo，减少本地打包所需的编译量。状态机与采集器分别测试。性能结论须来自安装后的完整进程树。

## 系统组件

以下为开发时核对的 Arch x86-64 软件包元数据。实际版本随系统更新，验收需另存候选环境的 pacman 清单。

| 组件 | 参考包版本 | 上游许可证 | 用途 |
| --- | --- | --- | --- |
| Python | 3.14.10-1 | PSF-2.0 | 界面、交互状态 |
| SQLite | 由 Python 标准库 sqlite3 调用 | 公共领域 | 可选的单用户本地长期记录 |
| GTK4 | 4.24.2-1 | LGPL-2.1-or-later | 原生窗口、控件、输入和无障碍 |
| adobe-source-han-sans-cn-fonts | 2.005-2 | OFL-1.1-RFN | 为普通和应急窗口提供简体中文字形 |
| python-gobject | 3.58.2-1 | LGPL-2.1-or-later | GTK 与 GIO 类型绑定 |
| python-cairo | 1.29.2-1 | LGPL-2.1 或 MPL | 趋势图 |
| Rust | 1.100.1-1 | Apache-2.0 或 MIT | 编译器和 Cargo |
| glibc | 2.44 系列 | LGPL-2.1-or-later 等 | Linux 系统接口 |

安装包通过 Arch 依赖引入[思源黑体](https://github.com/adobe-fonts/source-han-sans)。此版本下载约 44 MB，安装约 59 MB。软件包只包含字体和许可文件，无需更改用户的字体配置。应用仍使用 GTK 的系统字体选择。仅有西文字体时，关键操作和风险提示可能显示成方框。

## Rust 锁定依赖

`Cargo.lock` 固定版本与校验和。离线构建输入由 `cargo vendor --frozen` 从已经校验过的缓存生成。依赖许可证随包放在 `/usr/share/licenses/sky-insight/dependencies`，项目自身的授权条款尚未选定。

| crate | 版本 | Cargo 声明 |
| --- | --- | --- |
| libc | 0.2.191 | MIT OR Apache-2.0 |
| serde、serde_core、serde_derive | 1.0.230 | MIT OR Apache-2.0 |
| serde_json | 1.0.157 | MIT OR Apache-2.0 |
| itoa | 1.0.19 | MIT OR Apache-2.0 |
| memchr | 2.8.4 | Unlicense OR MIT |
| proc-macro2 | 1.0.107 | MIT OR Apache-2.0 |
| quote | 1.0.47 | MIT OR Apache-2.0 |
| syn | 3.0.10 | MIT OR Apache-2.0 |
| unicode-ident | 1.0.27 | (MIT OR Apache-2.0) AND Unicode-3.0 |
| zmij | 1.0.23 | MIT |

## 核对入口

- [Linux procfs](https://docs.kernel.org/filesystems/proc.html) 和 [进程 stat 字段](https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html)
- [本地套接字诊断接口](https://man7.org/linux/man-pages/man7/sock_diag.7.html)、[内核连接身份字段](https://github.com/torvalds/linux/blob/master/include/uapi/linux/inet_diag.h) 和 [TCP 计数定义](https://github.com/torvalds/linux/blob/master/include/uapi/linux/tcp.h)。仅在确认后查询选定连接的 `INET_DIAG_INFO`，以套接字 cookie、inode、端点、当前用户、网络命名空间及进程实例核对同一连接。单调时钟计时，`tcpi_bytes_received`、`tcpi_bytes_sent`、`tcpi_bytes_retrans` 各取两次的差值。分子为字节，分母为秒。内核缺字段或计数回退时放弃测量。
- [systemd 桌面应用分组](https://systemd.io/DESKTOP_ENVIRONMENTS/)、[打开的文件描述符](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html) 与 [TCP 表格式](https://docs.kernel.org/networking/proc_net_tcp.html)。关联连接时核对进程身份、描述符与套接字 inode。
- [压力停顿指标 PSI](https://docs.kernel.org/accounting/psi.html) 与 [pidfd_open](https://man7.org/linux/man-pages/man2/pidfd_open.2.html)
- [PID 命名空间与 procfs](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html) 和 [Linux 的 pidfd 句柄信息](https://github.com/torvalds/linux/blob/v6.18/fs/pidfs.c)。先核对当前进程编号与 `/proc/self`，再从同一 procfs 读取句柄的 `Pid`。编号不一致、不可见或句柄已失效时，拒绝发送信号和调整优先级。
- [进程建立顺序](https://github.com/torvalds/linux/blob/v6.18/kernel/fork.c)、[进程启动时刻](https://github.com/torvalds/linux/blob/v6.18/fs/proc/array.c)和[计时单位换算](https://github.com/torvalds/linux/blob/v6.18/kernel/time/time.c)。Linux 先分配 PID，再取启动时刻。采集器只采用读取前已经结束的启动刻度。仍在当前刻度内的进程由采集线程统一等待至多一个刻度后重读。之后的管理操作仍须单独打开并复核 pidfd。
- [setpriority](https://man7.org/linux/man-pages/man2/setpriority.2.html)、[setpgid](https://man7.org/linux/man-pages/man2/setpgid.2.html) 和 [Linux 进程编号生命周期](https://github.com/torvalds/linux/blob/master/kernel/pid.c)。主线程 Nice 调整由同会话的一次性辅助进程执行。辅助进程先核对原 pidfd，临时加入已有的目标进程组，再次检查原句柄、用户和实例。辅助进程本身持有与目标 PID 相同的组号，使内核在调用期间不能将该编号重新发放。只调用 `PRIO_PROCESS`。无法满足条件时拒绝操作。
- [systemd 图形会话目标](https://www.freedesktop.org/software/systemd/man/latest/systemd.special.html#graphical-session.target) 和 [单元条件](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#ConditionPathExists=)。登录记录同时检查服务条件与本人的授权文件。前后台切换通过只读封印的匿名内存文件传递有限历史。
- [内核 DRM 客户端统计](https://docs.kernel.org/gpu/drm-usage-stats.html)、[硬件监控](https://docs.kernel.org/hwmon/sysfs-interface.html)、[电源类接口](https://docs.kernel.org/power/power_supply_class.html)
- [AMD 设备计数器](https://docs.kernel.org/gpu/amdgpu/driver-misc.html) 和 [NVIDIA SMI](https://docs.nvidia.com/deploy/nvidia-smi/)。后者按需调用已安装的程序，不随包分发。
- [GTK ColumnView](https://docs.gtk.org/gtk4/class.ColumnView.html) 及 [PyGObject 安装说明](https://pygobject.gnome.org/getting_started.html)
- [systemd 的本机服务管理接口](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.systemd1.html) 与 [XDG 桌面自动启动规范](https://specifications.freedesktop.org/autostart/latest/)。系统管理动作由 D-Bus 服务端授权，桌面登录项按配置目录优先级处理。
- [Arch PKGBUILD](https://man.archlinux.org/man/PKGBUILD.5.en) 与 [Arch 官方包](https://archlinux.org/packages/)
