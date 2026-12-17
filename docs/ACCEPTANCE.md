# 验证入口

当前是开发分支。以下条目区分可复跑的开发检查与最终验收。未提供同一候选、干净安装、原始样本、预期及复测记录的项目均不计作稳定版通过。

| 范围 | 用例与检查入口 | 尚需的独立验证 |
| --- | --- | --- |
| U1 至 U3 | `tests/test_table.py`、`tests/test_groups.py`、`tests/test_details.py`、`tests/gtk_smoke.py` | 窄窗、多进程应用、连续 60 秒锁行、分数缩放 |
| U4 至 U6 | `tests/test_actions.py`、`tests/test_priority.py`、`tests/gtk_priority.py`、`tests/test_services.py`、`tests/test_autostart.py`、`tests/gtk_management.py` | 独立来宾的超时、拒绝、PID 复用、同名进程和下一次登录 |
| U7 至 U8 | `tests/test_layouts.py`、`tests/gtk_panels.py`、`tests/test_report.py`、`tests/gtk_report.py` | 双屏拔插、布局持久化、报告预览、保存及脱敏回读 |
| D1 至 D2 | `src/procfs.rs`、`src/sampler.rs` | 独立复算、共享映射及至少 30 对同窗样本 |
| D3 至 D6 | `tests/test_hardware.py`、`tests/test_probe.py`、`src/counters.rs` | 实际驱动、厂商对照、硬件休眠、设备热插拔、各接口的动态计量 |
| D5 连接 | `tests/test_tcp_usage.py`、`tests/gtk_tcp.py` | 仅对受控的本地连接确认一次测量，检查收发量、拒绝、连接变化、共享限制及清除。另核对虚拟接口和回环计数 |
| H1 至 H5 | `tests/test_history.py`、`tests/test_diagnostics.py`、`tests/test_memory_session.py`、`tests/test_login.py`、`tests/gtk_background.py`、`tests/test_archive.py`、`tests/test_recording.py`、`tests/gtk_archive.py` | 有界存储、关窗及重开、真实登录、负载、数据故障、休眠与重启 |
| P1 至 P2 | 功耗、性能和连续运行 | 真实混合显卡、冷热启动、受限压力、完整 8 小时 |
| S1 至 S4 | [会话接口及样例](SESSION.md)、`tests/test_partners.py`、`tests/test_gallery_catalogue.py`、`tests/dbus_partners.py`、`tests/gtk_links.py` | 同环境真实包、共享窗口、手动定位、文件选中与反查、解码及批处理、组件选择与安装状态、断连恢复 |
| 安装生命周期 | `scripts/prepare-arch.sh`、`packaging/arch/PKGBUILD` | 干净构建与另一干净来宾安装、离线、升级回退、卸载重装 |

### 网络接口与重建

在隔离来宾中用临时虚拟网卡和独立网络命名空间交换已知长度的数据，记录收发字节、协议开销和每个采样窗。先让新接口取得不同编号，再用原名称和原编号重建接口。两种情况下都要检查首个采样点保留累计值、速率缺测，下一点按新接口计算。另测无流量时的真实零值及单方向计数回退。

对照 `/proc/net/dev` 和 `/sys/class/net`。设备、回环与虚拟接口分组显示，未确认类型的接口仍能看到累计量。未知类型存在时总览和历史暂停合计，避免报告部分流量。纯模型检查见 `tests/test_interfaces.py`，同名重建及采样途中替换见 `src/counters.rs` 的接口测试。

### 独显与通用传感器

短暂休眠也会中断硬件读数。运行 `tests/test_probe.py` 中的时钟与异步返回测试，分别覆盖缓存仍在刷新周期内、探测跨越休眠、采集线程临时失去调度。唤醒后旧读数只能保留更新时间，历史中对应的温度、频率和 GPU 占用应缺测。首份新读数不能沿用休眠前的显卡计数器。检查原监控档位保持不变，尤其是已关闭的 GPU 探测。

另在隔离来宾实测短于节能探测周期的一次内核休眠。记录唤醒前后的启动时钟和单调时钟，检查同一进程中的缓存、历史断点、下一次有效读数和退出状态。时钟替身和一般调度延迟不能替代这项验证。

`tests/test_hardware.py` 使用临时 sysfs 目录验证 PCI 显卡下挂的 I²C 传感器、平台 DRM 子设备、父设备链接失效和 PCI 类别不可读。检查通用温度、风扇和功率采集均不会读取这些通道，同时正常读取可识别的主板和存储传感器。

在实机另做无监控、默认总览、最小化、关闭 GPU 监控、完整采集和退出后的对照。确认独显原本能休眠。固定负载与亮度，每种场景至少十分钟、独立重复三次。记录内核、驱动、唤醒源、独显状态与耗电，避免厂商对照工具干扰休眠观察。临时目录检查不能证明实机续航。

### 中文桌面的安装检查

准备只含基本西文字体的干净桌面。确认安装前中文标签有缺字，再让 pacman 解析本包的依赖并安装。核对安装的字体包，分别从普通和应急入口启动。在专用 Wayland 来宾运行 `tests/gtk_chinese.py --installed`，用 Pango 检查安装目录中界面代码使用的汉字在常规和粗体下均无缺字。另查看窄窗和分数缩放截图，确认操作名称可读。仅在已有中文字体的开发桌面运行检查不足以证明依赖齐全。

### 压力事件回放

在隔离的 GTK 显示上运行 `tests/gtk_history_events.py`。使用固定数据核对事件按钮、曲线、时间、读数、进程顺序和单位。先搜索一个无关进程，再点击“查看峰值”，确认曲线重新可见、旧筛选清空，原导出选区仍在。另测单进程超过 100%、传感器时间与采样时间不同、同类事件由不同指标触发。

键盘聚焦“查看峰值”后继续采样，分别让同一事件出现更高峰值、让另一事件插到前面。确认焦点跟随原事件，激活后打开更新的峰值。原事件从最近五项移出时，焦点应移到“更早的事件”，过期按钮不能打开别的事件。再用同一时刻的内存记录和归档检查显示内容，回到空白时间线时应清除旧读数和总点数。

在独立 Arch 来宾用安装包复测真实 CPU、内存和临时文件负载。保留各阶段的原始数据、起止时间、进程身份和界面截图。任务退出后逐一点击事件，将光标、指标名、量值和当时排行与原始记录对照。只命中时间点不能判为通过。

### 从总览查找进程

在专用显示和独立 PID 命名空间运行 `tests/gtk_overview.py`。检查上次搜索没有隐藏“查看全部”中的其他进程，原有锁定、暂停排序和暂停刷新均保持。核对整机 CPU 口径和从排行进入的真实详情。另在按住按钮时替换测试快照的启动时刻，确认同号新实例不会收到旧的查看请求。这个替换只覆盖界面防护，真实 PID 复用须在来宾中另测。

### 显示设置与退出

`tests/test_preferences.py` 检查字段、未知版本、链接和并发修改保护。在专用桌面运行 `tests/gtk_preferences.py`，按不同场景启动独立进程，临时配置目录随测试创建。X11 需将 `SKY_INSIGHT_TEST_DISPLAY` 设为专用显示，已安装包模式使用 `--installed`、无头 Wayland 和 `SKY_TEST_SESSION=isolated`。截图仅可在隔离会话中生成。

核对重启后的列顺序、宽度、单位及主题。应急窗口不加载显示设置。另测读取晚于用户调整、写入中继续调整、慢写入时关窗与取消、写入失败、配置冲突、无效文件及恢复默认值。将 GTK 严重错误视为失败。检查写入的 JSON 不包含搜索词或任何后台授权。

在独立 Arch 测试来宾中运行 `tests/gtk_record_close.py --installed`，再加 `--slow` 复测 5.2 秒的延迟写入。两次均应在程序返回时看到线程已退出、采集器已释放和一条逐字段相同的 SQLite 记录。慢写时需看到等待提示，实时采样仍前进。

`tests/gtk_pending_saves.py --installed` 使用独立的临时配置目录，先注入一次登录设置写入拒绝，核对没有误报退订成功。重新读取后，同时延迟保存布局和取消登录记录，立即关窗，确认程序返回前两项写入均已完成。仅在无头虚拟桌面及隔离测试账号中运行。X11 开发模式只检查布局。

### 列表选中项的可读性

在专用的 1 倍缩放测试桌面中，安装 Pillow，用 `tests/gtk_selection.py` 检查浅色、深色下的选中行。分别在列表内和把键盘焦点移到刷新按钮后取样，要求文字与实际行底色的对比度至少为 4.5 比 1。选中行的侧边标记和键盘焦点框应能区分。X11 需要 xdotool、独立显示与空的证据目录，已安装包模式使用无头 Wayland、grim 和专用工作目录。脚本会保存桌面截图，请仅在隔离测试会话运行。

### 隔离的进程操作检查

在允许创建非特权用户及 PID 命名空间的 Linux 测试环境中，以普通用户执行以下命令。需要 util-linux 的 `unshare`。末尾加 `--installed` 可检查已安装的程序。

```sh
SKY_TEST_SESSION=isolated unshare --user --map-current-user --pid --fork --mount-proc \
    python3 -IBu tests/pid_namespaces.py
```

外层启动两个同名测试进程，核对句柄后取消操作。内层保留外层的进程列表，再启动两个同名进程。此时两个不同实例在各自的命名空间内都叫 PID 3。预期在打开管理句柄前拒绝发送信号和调整 Nice。测试拦截实际信号与优先级修改，最后四个进程都应自行退出。不支持命名空间时需另找独立来宾验证。

## 可复建的候选

仅从干净提交制作候选。先在联网开发环境中取齐锁定依赖，再将产出的 PKGBUILD、两份 tar、candidate.txt 和 SHA256SUMS 放到独立构建来宾。打包版本中的修订计数和短哈希标识来源。不要直接在源树运行模板 PKGBUILD。

```sh
cargo fetch --locked
bash scripts/check.sh
bash scripts/prepare-arch.sh ../insight-build
```

在已具备 base-devel、rust 及运行依赖的全新 Arch 环境中，用普通用户进入上述构建输入目录执行以下命令。

```sh
sha256sum -c SHA256SUMS
makepkg
sha256sum -- *.pkg.tar.zst
```

构建完成后记录源码完整 SHA、依赖锁摘要、包 SHA-256、安装后版本、内核、显卡驱动和桌面会话。按用例记录脚本版本、命令、退出码、操作、预期、实际、缺陷和复测。安装体验、稳定性和功耗、真实联动、发行版验证分别判定。公开发布另行处理。
