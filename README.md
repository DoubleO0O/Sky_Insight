# Sky Insight · 天空洞察

面向 Arch Linux x86-64 和 Sky Linux 的原生系统监视器。普通用户可在本机查看进程，按名称或 PID 搜索，在排序变化时跟踪同一实例。

**开发中**。当前分支按增量验证，尚未通过稳定版验收。

## 开发环境运行

需要 Linux procfs、Rust 稳定版、Python 3、GTK 4.12 或更高、PyGObject 和 Pycairo。Arch 的对应包包括 `rust`、`python`、`gtk4`、`python-gobject`、`python-cairo`。中文界面需要可显示中文的字体。

在图形会话中以普通用户运行以下命令。

```sh
cargo build --release --locked
python3 -B ui/main.py
```

如使用外部 Cargo 目标目录，开发环境可设置 `SKY_INSIGHT_ENGINE` 为其中 `release/sky-insight-engine` 的绝对路径。

## 总览和历史

按 Ctrl+1 查看 CPU、内存、磁盘、网络和压力变化，按 Ctrl+2 进入进程表，按 Ctrl+3 打开历史。点击指标卡可直接查看对应时间轴。滚轮缩放，拖动图表或用方向键逐点回看，设置时间范围后可以定位峰值。

默认只在窗口运行期间保留最近 15 分钟的内存记录，可选 30 或 60 分钟。每次采样保留 CPU、RSS 和有实际 I/O 的前五个进程及固定关注项，最多 14,401 个点和 90,000 条进程样本。达到容量时实际时间范围会缩短。退出后临时记录清空。历史只读，未采样的时间不会补造，压力提示只说明观测到的现象。

## 硬件与网络

按 Ctrl+4 选择处理器与内存、显卡、存储、网络或传感器页。整盘、分区和映射分层显示。网络接口分别显示累计量与区间速率，虚拟接口和回环不纳入总览。缺少驱动读数时保留空缺。

默认使用均衡模式，每 10 秒读取一次慢速传感器，休眠或电源状态未知时推迟 GPU 计量。节能模式仅查询显卡身份和电源状态，可以单独关闭 GPU 探测。完整监控需要另行确认，只对本次运行生效。它会尝试使用系统的 NVIDIA 工具及同用户的 DRM 客户端统计，可能唤醒显卡并增加功耗。共享客户端只列一次，每个引擎以 100% 为基准。驱动能力与实际耗电需要在对应设备上分别验证。

## 使用进程表

- 应急入口可从桌面应用菜单或 `sky-insight --emergency` 独立启动。它不复用常规窗口。可在桌面设置中将此命令绑定到快捷键。
- Ctrl+E 打开终止确认。“管理进程”只操作当前选中的活跃实例，确认前后都会验证身份。取消、过期或无权限时拒绝执行。请先保存工作。架构要求内核和 Python 支持 pidfd。
- 按 Ctrl+F 搜索，按回车选中第一项。Ctrl+K 锁定选中行，Ctrl+D 将进程固定在顶部。
- Ctrl+L 暂停排序，数值继续变化。Ctrl+P 暂停刷新，F5 单步显示新快照。Ctrl+Q 退出。
- 在右上角菜单选择显示列、CPU 口径及内存单位。进程默认以单核为 100%，多线程可能超过 100%。整机忙碌率排除 idle 和 iowait，guest 不重复计入。进程 RSS 包含共享页，不能直接作为应用独占内存相加。
- 进程身份由本次启动标识、PID 以及内核启动时刻共同确定。退出记录不能指向复用 PID 的新进程。

## 开发检查

```sh
cargo fmt --all --check
cargo clippy --workspace --all-targets --all-features --locked -- -D warnings
cargo test --workspace --locked
python3 -B -m unittest discover -s tests
```

`tests/gtk_smoke.py` 使用 xdotool 向专用 X11 测试显示发送键盘事件。仅在隔离的测试会话中运行，设置 `SKY_INSIGHT_TEST_DISPLAY` 与专用 `DISPLAY` 一致。桌面交互、Wayland、功耗和长期运行需要分别验证。
