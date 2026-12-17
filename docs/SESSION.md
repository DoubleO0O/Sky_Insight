# Sky 桌面会话接口提案

此处描述 Insight 已实现的客户端和可独立运行的测试服务。实际应用是否提供接口取决于其安装版本。不能把测试服务的结果计为真实桌面联动。

按 Ctrl+8 打开“Sky 联动”，选择应用后按需查询。窗口和任务按本次查询的快照显示。进程占用始终取本机采样。没有可用服务时，本机监控、进程表的文件定位和 Gallery 进程历史照常使用。

## 连接约定

- 仅使用当前用户的本地 D-Bus 会话。对象路径为 `/io/github/DoubleO0O/Sky/Session1`，接口为 `io.github.DoubleO0O.Sky.Session1`。所有调用使用 `NO_AUTO_START`。
- 查询固定名称的当前唯一连接名与 UID。只向同用户的唯一连接名发请求。通过本地 Wayland 套接字的设备号和 inode 核对图形会话，不传套接字路径。不能核对时拒绝联动。
- 每次服务启动、重新登录或重新创建桌面会话都要更换代号。使用 16 个随机字节编码成 32 个小写十六进制字符。在同一代号下不得复用窗口、卡片和任务标识。
- 每次查询仅调用已声明的版本和能力。不发送进程表、窗口标题、文件名、命令行或网络地址。返回的数据仅供显示，绝不用于授权进程控制、执行命令或启动任意地址。
- 单次方法调用最多 950 毫秒，整次查询共用 2.1 秒调用预算。界面在独立进程外另设 3 秒上限。响应不得超过 256 KiB，每种列表最多 512 项，同列表不得出现重复标识。
- 以启动会话 ID、总线 GUID、唯一连接、图形套接字、应用和服务代号绑定快照。离开页面即清除，30 秒后必须刷新。定位前重新协商，复读并比对完整目标和实时进程身份。超时、拒绝、对象消失或版本变化后不重发。

| 应用 | 总线名称 | 读取能力与方法 | 可选的手动操作 |
| --- | --- | --- | --- |
| Mirror | `io.github.DoubleO0O.SkyMirror` | `windows` 对应 `ListWindows` | `locate` 对应 `LocateWindow` |
| Harbor | `io.github.DoubleO0O.SkyHarbor` | `tasks` 对应 `ListTasks` | 无 |
| Gallery | `io.github.DoubleO0O.SkyGallery` | `tasks` 对应 `ListTasks` | 无 |
| Modules | `io.github.DoubleO0O.SkyModules` | `modules` 对应 `ListModules` | `manage` 对应 `ShowModule` |

以后新增应用时，在 `ui/partners.py` 登记固定名称和类型，补充正常、缺失、换代和不兼容版本测试。只接受明确注册的方法，不扫描或执行服务提供的动态入口。

## 版本 1 的参数

表中列出 D-Bus 方法参数，返回数组内每项为一个结构体。标识符最长 128 个 ASCII 字符，首字符为字母、数字或下划线，其余还可使用点、加号、冒号、@ 和连字符。不得把路径或自由文本用作标识符。

| 方法 | 输入 | 输出 | 字段含义 |
| --- | --- | --- | --- |
| `GetCapabilities` | 无 | `usttas` | 版本 1、服务代号、Wayland 套接字设备号、inode、能力名数组 |
| `ListWindows` | `s` 服务代号 | `a(ssuusbut)` | 窗口标识、应用 ID、工作区编号、格位 1 至 4、卡片标识、是否可见、PID、进程启动 ticks |
| `ListTasks` | `s` 服务代号 | `a(ssuttt)` | 任务标识、操作类型、PID、进程启动 ticks、完成项数、总项数 |
| `ListModules` | `s` 服务代号 | `a(ssss)` | 模块标识、版本、安装来源、状态 |
| `LocateWindow` | `ss` 服务代号和窗口标识 | `b` | 已核对并接受用户选中的窗口定位请求 |
| `ShowModule` | `ss` 服务代号和模块标识 | `b` | 已核对并接受打开对应管理页的请求 |

进程启动 ticks 为本次 Linux 启动以来的 `/proc/PID/stat` 第 22 项，使用与 Insight 相同的 PID 命名空间。共享一个进程的窗口或任务只计一次，无法分摊的资源标记为共享。进程无法对应到当前用户时不显示占用或提供定位。任务类型可为 `decode`、`export`、`copy`、`move`、`scan`、`index` 或 `other`。总项数为 0 表示未知。

模块来源可为 `system`、`user`、`bundle` 或 `unknown`。状态可为 `active`、`disabled`、`broken`、`pending` 或 `absent`。服务自行核实来源和完整性。Insight 不借此安装、启用或卸载模块。

服务端必须核对调用者、桌面会话、服务代号以及对象是否仍为同一实例，在实际操作时原子地完成验证。查询不得更改焦点、工作区或窗口可见性。只有用户明确选择定位后才允许显示目标。定位请求只发一次。没有应答时，无法确定对端是否已经执行。

## 对接样例与真实联测

### Harbor 文件定位

文件定位与任务列表分别协商。只有用户点击定位按钮才发起。启动 Harbor 时不把所选路径放进进程参数。客户端向会话总线查询 `io.github.DoubleO0O.SkyHarbor` 的唯一连接，在发送前核对连接凭据中的 UID、PID 和 ProcessFD、已安装的可执行文件、login1 登录归属及本地文件身份。系统无法提供必要凭据时停止定位。

若 Harbor 的同一连接已提供 `org.freedesktop.FileManager1.ShowItems`，使用该方法。否则检查 Harbor 的 `org.gtk.Application.CommandLine` 签名，向同一个已核实的唯一连接传递 `--select --` 和单个本地文件 URI。不会向其他文件管理器转发，不修改默认文件管理器，也不会在一次调用失败后改用另一接口重发。

复测时在同一个账号下建立两次独立登录，各使用独立的 Wayland 显示，共用用户总线。先在甲登录打开 Harbor，在乙登录从进程详情中定位临时文件。预期乙登录收到拒绝提示，甲窗口标题和选中项保持原样。再从甲登录定位另一个文件，核对原窗口与“属性”里的完整路径。还应覆盖首次启动、未注册文件管理器接口、接口被其他应用占用、进程退出和路径被替换。

### Gallery 只读组件目录

此入口与 Gallery 会话任务列表相互独立。选择 Gallery 后点击“读取 Gallery 组件”，只调用系统安装的 `/usr/bin/sky-gallery --catalogue-v1`。仅向子进程提供固定的程序搜索路径、语言以及当前用户的主目录和配置目录。查询不连接桌面显示或用户总线，不附加验证、安装或首次登录参数。切换应用或离开页面会取消读取。

客户端核对版本 1、只读标志、包名、组件版本及选择状态，拒绝重复键、过量记录和矛盾状态。最多读取 256 KiB，调用限时 2.5 秒。系统包来源表示 Gallery 报告了本机安装版本，不能据此确认下载仓库或签名。卸载后仍可能保留个人选择。待验证的组件不计为已确认可用。包管理器忙、读取期间升级或版本不兼容时清空旧列表。

独立复测时，记录已安装的 Gallery 核心和可选包版本。分别选用和停用一个已安装组件，保留至少一个未安装项。将查询结果与 `pacman -Q` 及 Gallery 设置对照，确认读取前后配置、包清单和应用窗口不变。切换到任务列表、另一应用和其他页面，确认旧回复不会重新出现。当前目录接口不提供管理跳转，可在 Gallery 中按 Ctrl+, 打开“格式与组件”。

### 可选的版本化服务

独立样例见 [会话服务与客户端测试](../tests/dbus_partners.py)。它在专用总线提供临时服务，演示两个窗口共享进程、隐藏窗口定位、任务进度和模块读取。需要 Python、PyGObject、GIO 与 D-Bus。

在专用 Linux 测试环境执行下列命令。第一条运行纯数据与身份检查。第二条使用真实的私有消息总线和模拟的显示标识。第三条需在普通测试用户拥有的独立 Wayland 会话中运行，会额外核验实际套接字和独立客户端进程。

```sh
python3 -B -m unittest discover -s tests -p test_partners.py
SKY_TEST_SESSION=isolated dbus-run-session -- python3 -B tests/dbus_partners.py --synthetic-display
SKY_TEST_SESSION=isolated dbus-run-session -- python3 -B tests/dbus_partners.py
```

正式联测必须换用相应应用的真实成品，记录包版本、提交、会话及操作结果。Mirror 需提供可查询工作区、格位、可见性和进程身份的服务，以及手动定位接口。仅作为其 Wayland 客户端运行无法证明这些能力。未提供任务接口时，Gallery 的工作进程与历史由独立的本地识别逻辑处理，不能据此推算模块成本。
