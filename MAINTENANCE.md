# 安装、维护与构建

日常使用、模式说明和常见问题见[使用说明](README.md)。本页面向负责安装、排障、构建和发布的维护者。

## 安装

从 [GitHub Releases](https://github.com/adogecheems/panasonic-posture-manager/releases) 下载同一版本的安装包和 `SHA256SUMS`，放在同一目录并先校验：

```sh
sha256sum --ignore-missing --check SHA256SUMS
```

Linux 校验输出中应包含目标安装包，结果为 `OK`。Windows 可在下载目录打开 PowerShell，运行以下命令，将所选文件的 Hash 与 `SHA256SUMS` 中同名文件的摘要逐位核对。

```powershell
Get-FileHash -Algorithm SHA256 -Path .\*.msi | Format-List Path, Hash
```

| 平台 | 安装命令 |
| --- | --- |
| Arch Linux | `sudo pacman -U ./panasonic-posture-manager-3.2.2-1-x86_64.pkg.tar.zst` |
| Ubuntu / Debian | `sudo apt install ./panasonic-posture-manager_3.2.2-1_amd64.deb` |
| Fedora | `sudo dnf install ./panasonic-posture-manager-3.2.2-1.x86_64.rpm` |
| Windows（简体中文） | 双击 `panasonic-posture-manager-3.2.2-zh-CN-windows-x64.msi`，按提示重启 |
| Windows（英文） | 双击 `panasonic-posture-manager-3.2.2-en-US-windows-x64.msi`，按提示重启 |
| Windows（日语） | 双击 `panasonic-posture-manager-3.2.2-ja-JP-windows-x64.msi`，按提示重启 |

文件名以实际发布版本为准。Ubuntu/Debian 需要 GTK 4.12+ 和 libadwaita 1.4+，依赖由包管理器安装。

Arch 用户也可通过 AUR 安装。以下两条命令任选一条，第一条从源码构建，第二条安装预构建包。

```sh
yay -S panasonic-posture-manager
yay -S panasonic-posture-manager-bin
```

安装或升级 Linux 包后注销并重新登录。需要立即重启当前用户会话服务时运行：

```sh
systemctl --user restart panasonic-posture-manager-session.service
```

## 排查

校准失败时，先确认物理开关明确报告已展开，再将底座平放并静置约两秒。校准只接受最近两秒内的稳定重力读数。折叠、开关读数丢失、挂起或恢复后需要重新收集样本。

设置无法保存时，检查服务日志和设置文件所在目录的读写权限。Linux 使用 `/var/lib/panasonic-posture-manager/settings.json`，Windows 使用下文的受保护目录。损坏的文件会保留为 `settings.json.corrupt-*`。如果读取或隔离失败，服务只在内存中使用默认值并拒绝覆盖原件。先备份原件并排除存储或权限故障，再重新启动服务加载设置。不要放宽目录访问权限。

### Linux

在登录界面选择 GNOME 或 KDE Plasma 6 的 Wayland 会话。登录后可用 `echo "$XDG_SESSION_TYPE"` 确认输出为 `wayland`。仅支持 x86_64。若 Plasma 报旋转锁错误，请检查 KScreen 返回的内屏自动旋转策略。内屏声明支持自动旋转却没有返回可识别的策略时，应用无法确认写入，需保留未完成的显示恢复记录。

排查触摸亮屏时，先区分熄屏和系统挂起。帐篷、支架复用输入接管进程。笔记本和物理平板在姿态已应用、传感器和物理开关正常且会话就绪时启用独立的 `relay --touch-only`，只读观察唯一直接触摸屏，不抓取键盘、触控板或折叠开关。监听失败时保留原姿态，稍后重试。检查服务日志中的监听进程错误，并分别验证直接折叠、从帐篷折叠和展开后的触摸亮屏与键盘输入。发出 `KEY_WAKEUP` 不代表桌面已点亮屏幕。挂起时释放监听，不配置硬件唤醒。

查看当前用户的桌面会话服务：

```sh
systemctl --user status panasonic-posture-manager-session.service
journalctl --user -b -u panasonic-posture-manager-session.service
```

查看系统硬件服务：

```sh
systemctl status panasonic-posture-manager.service
journalctl -b -u panasonic-posture-manager.service
```

姿态已切换但界面仍提示切换耗时较长时，读取服务当前快照：

```sh
gdbus call --system --dest work.mmoe.panasonic.Posture \
  --object-path /work/mmoe/panasonic/Posture --method work.mmoe.panasonic.Posture.GetState
```

查看同一快照的 `generation`、`target` 和 `applied`。若 `applied` 已匹配 `target`，检查界面的 `StateChanged` 信号和每秒一次的只读状态刷新。若 `applied` 仍为空，对齐系统服务和桌面会话日志，查看当前代次的显示回执与输入执行结果。

若输入抓取曾失败，等当前目标的 Relay 回执恢复健康后，确认会话重新完成显示事务再发布 `applied`。桌面锁定查询和通知使用会话适配器的独立线程，排查续租间隔时可分别检查桌面请求和系统服务回执。

排查挂起恢复时「先旋转再转回」：对齐系统服务的 `PrepareForSleep`、目标变化和用户会话的显示错误，检查 `${XDG_STATE_HOME:-$HOME/.local/state}/panasonic-posture-manager/display.json`。旧记录可能在笔记本方向为 0 时仍把帐篷或平板方向保存为 `original_transform`，导致挂起释放时先恢复旧方向，唤醒后再转回。成功完成并回读的笔记本显示事务会将方向恢复基准更新为 0，同时保留原有旋转锁偏好；事务或记录写入失败仍回滚至此前基准。不要手动改写恢复记录；排障时保留原文件和日志。

KDE Plasma 6 Wayland 为实验性支持，尚未完成真实 Plasma 会话或真机验收；自动化测试通过不代表兼容性验收通过。Plasma 6 需要 `kscreenctl` 或 `kscreen-doctor`；两者都缺失时检查发行版的 KScreen 软件包。

只读硬件探测：

```sh
panasonic-posture-manager-probe
```

探测只读取 sysfs 和机型配置，不改设备状态，也不会提升支持等级。

### Windows

确认硬件服务状态和管理日志：

```powershell
Get-Service PanasonicPostureManagerHardware
Get-Content "$env:ProgramData\PanasonicPostureManager\Logs\hardware-service.log" -Tail 100
```

桌面会话日志位于：

```text
%LOCALAPPDATA%\PanasonicPostureManager\native-display.log
```

| 现象 | 维护操作 |
| --- | --- |
| 服务缺失或界面断线 | 在本地控制台以普通用户打开界面。若服务缺失或启动失败，检查服务日志，用 MSI 修复并按提示重启。特权服务只能从受保护的安装目录运行。 |
| 服务运行但桌面未就绪 | 等待最多五秒。若显示「重试」，查看桌面会话日志，区分显示失败与硬件尚未就绪。 |
| 唤醒后未识别姿态 | 将设备放稳。具有唯一可读物理指示器的机器在取得新鲜读数后可恢复识别，包括保持折叠唤醒。完全没有匹配指示器、使用事件来源的机器需要新的物理折叠事件。 |
| 唤醒后姿态生效慢 | 对齐服务日志的电源边界、首次姿态目标和会话日志中的显示结果，分别计算识别和显示耗时。WinRT 采样中断后可立即重连一次，持续失败时每次重试前等待两秒。 |
| 以平板姿态启动时未识别平板 | 所有机型均先尝试以只读方式打开唯一的 `ACPI\INT33D3`，并收到新鲜读数。检查安装后是否已按提示重启。指示器路径独立运行，启动时直接获取新鲜物理读数。枚举确认没有该设备时才启动 ETW，需展开再折回以触发物理事件。设备歧义、权限或读取错误时先排查对应设备。 |
| 软件姿态写入失败 | 检查服务是否能读写 `HKLM\SYSTEM\CurrentControlSet\Control\PriorityControl` 下的 `ConvertibleSlateMode`（DWORD，0 为平板，1 为笔记本）。服务先保存 `%ProgramData%\PanasonicPostureManager\State\registry-slate.json`，再赋值并回读。保留未完成的恢复记录，恢复物理准入后由服务重试。 |
| 平板姿态下内置键盘不能唤醒，但电源键可以 | 短按电源键唤醒并确认能否正常打字。若熄屏期间已展开为笔记本仍不能用键盘唤醒，不应仅归因于折叠时的输入限制。应用的 Windows 输入端口不禁用键盘，也不配置键盘唤醒；已知熄屏且会话仍有资格时，姿态和显示交接继续执行。实际睡眠时应另查系统唤醒路径。微软的 [Modern Standby 唤醒来源说明](https://learn.microsoft.com/en-us/windows-hardware/design/device-experiences/modern-standby-wake-sources)区分处理器唤醒与屏幕点亮。 |
| 锁屏后方向变化 | 已运行的会话会切回自动模式并继续调整方向。服务刚重启时，先解锁以启动桌面会话。 |
| 平板展开后屏幕方向迟迟未稳定 | 展开后最多等待两秒，期间只补旋转锁。若仍无稳定姿态，会话交还显示控制，待目标稳定后再应用。检查服务与会话日志中物理开关、姿态目标和显示回执的先后顺序。 |

检测偏好与校准位于 `%ProgramData%\PanasonicPostureManager\State\settings.json`，由服务写入。外观设置和显示日志位于当前用户的 `%LOCALAPPDATA%\PanasonicPostureManager`。排查恢复失败时保留恢复记录和日志。

排查「熄屏期间展开后键盘不能唤醒」时，先记录复现时间，再只读检查电源能力和系统事件：

```powershell
powercfg /a
powercfg /devicequery wake_armed
powercfg /devicequery wake_programmable
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-Power'; Id=506,507} -MaxEvents 16 |
    Select-Object TimeCreated, Id, Message
```

将进入/退出 Modern Standby 的时间及唤醒原因与服务日志中的物理状态、目标变化和会话日志对齐。退出待机记录本身不证明屏幕已点亮，设备列表也不足以单独归因。区分单纯熄屏、实际待机、键盘恢复打字和键盘触发唤醒；需要真机比较应用运行与正常退出后的同一折叠顺序，自动化 fixture 不代替此项验收。

## 卸载

Linux 先停止用户会话，让程序恢复屏幕方向和输入状态：

```sh
systemctl --user stop panasonic-posture-manager-session.service
```

| 平台 | 卸载命令 |
| --- | --- |
| Arch Linux | `sudo pacman -Rns panasonic-posture-manager` |
| Arch Linux（`-bin` 包） | `sudo pacman -Rns panasonic-posture-manager-bin` |
| Ubuntu / Debian | `sudo apt remove panasonic-posture-manager` |
| Fedora | `sudo dnf remove panasonic-posture-manager` |
| Windows | 在「已安装的应用」中卸载，按提示重启 |

Linux 卸载后会保留以下状态，确认屏幕方向已恢复后可手动删除：

- `/var/lib/panasonic-posture-manager/settings.json`
- `${XDG_STATE_HOME:-$HOME/.local/state}/panasonic-posture-manager/`

Windows MSI 会停止并移除服务，同时恢复安装前的平板指示器配置。用户日志和恢复记录可在确认应用已正常退出后，从 `%LOCALAPPDATA%\PanasonicPostureManager` 清理。

## 开发运行

Linux 依赖 Python 3.11+、C11 编译器、Make、gettext、PyGObject、GTK 4、libadwaita 和桌面 Wayland 组件。执行 `make` 构建 relay 和翻译后运行：

```sh
PYTHONPATH=src /usr/bin/python3 -m panasonic_posture.linux.app.cli
```

Windows 使用 64 位 Python 3.11+。在本地控制台用普通用户启动界面，并连接已安装的硬件服务。

```bat
py -3 -m venv .venv-windows
.venv-windows\Scripts\python -m pip install -r packaging\windows\dependencies\requirements-ui.txt
packaging\windows\dev\run.cmd --language zh_CN
```

Linux 默认根据会话语言选择界面，开发时可用 `LANGUAGE=ja` 覆盖。Windows 默认使用系统显示语言，也支持 `--language en|zh_CN|ja` 和 `--background`。

## 构建与验证

### 测试

Linux 完整检查：

```sh
make WERROR=1 check
```

在可见真实硬件的开发宿主上，`check-dbus` 的会话总线本身不会隔离设备探测。应在屏蔽真实 `/sys` 和设备节点的环境中运行；安装了 Bubblewrap 时可单独执行以下检查，根文件系统只读，临时配置仍写入 `/tmp`：

```sh
bwrap --ro-bind / / --tmpfs /sys --dev /dev --proc /proc --bind /tmp /tmp \
    --unshare-pid --die-with-parent --setenv PYTHONDONTWRITEBYTECODE 1 make check-dbus
```

按改动选择目标测试、Windows 完整检查和跳过项记录方法，见 [AGENTS.md 第 6、10 节](AGENTS.md)。

### CI

Arch 源码包和 AUR `-bin` 共用 `/usr/lib/panasonic-posture-manager/python` 中的纯 Python 负载，系统 PyGObject 仍由当前解释器加载。构建 `-bin` 时使用已更新布局的发布归档；带版本化 `site-packages` 的旧归档需先从源码重建。`make check-package` 核对包内路径、入口和依赖。

每次 push、PR 和手动触发都会运行 Linux、Windows 工作流，不按修改路径过滤，因此文档、版本元数据和跨平台资源也会接受检查。

Linux 分为两类作业：Python 3.11/3.13 矩阵运行指定的兼容性测试，Make 步骤显式使用矩阵解释器；Ubuntu 24.04 系统 Python 作业安装发行版 PyGObject、GTK 和 libadwaita，执行完整 `make WERROR=1 PYTHON=/usr/bin/python3 check`，包括全量单测、私有 Broadway 界面测试和临时会话总线上的 D-Bus 集成检查。桌面测试前先检查 GI 和 Broadway 依赖，避免依赖缺失导致界面测试被跳过。

Windows 使用 Python 3.13 x64，运行 Windows、共享界面、会话刷新和翻译检查，构建简体中文、英文和日语 MSI，执行管理解包及内置运行时的 UI 导入检查，并上传安装包。此流程不包含实际安装、服务运行或真机姿态验收。

发布工作流在自身源码提交上复用 Linux 工作流；Linux 检查和四路打包全部成功后才允许上传 Release 附件，随后更新 AUR。手动重建仍检查所选源码提交，不借用其他提交或此前运行的检查结果。自动化检查不代替真实桌面会话和真机验收。

### 打包

Windows 首次构建前先按下方“Windows 构建依赖”准备 Python 依赖和 WiX。

Windows 打包文件按职责放在 `packaging/windows/` 的以下子目录：

| 目录 | 职责 |
| --- | --- |
| `scripts/` | 应用负载组装、MSI 构建和品牌图生成 |
| `dependencies/` | UI 依赖清单和随包分发的第三方许可证 |
| `msi/` | WiX 定义、安装器语言与许可资源、快捷方式修复脚本 |
| `service/` | 硬件服务和 CSM 配置的安装维护脚本 |
| `dev/` | 源码启动入口和不随正式包发布的驱动开发工具 |

这些是仓库路径；构建器仍将安装所需脚本放到 MSI 约定的固定位置，开发工具不进入正式负载。

| 平台 | 命令 | 输出 |
| --- | --- | --- |
| Arch | `(cd packaging/linux/aur && makepkg --cleanbuild)` | 当前目录 |
| Debian / Ubuntu | `make package-deb` | `dist/packages/` |
| Fedora | `make package-rpm` | `dist/packages/` |
| Windows MSI（正式） | `python packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --culture all` | `dist/windows/` 下三个带 culture 的文件名 |
| Windows MSI（安装测试） | 运行 `python packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --test-build` | `dist/windows/` 下带 `build<N>` 的文件名 |

Windows 正式构建生成 `zh-CN`、`en-US` 和 `ja-JP` MSI，每份均包含三种应用界面语言。每次安装测试使用新的 `--test-build` 编号（也可指定，如 `--test-build 7`）。自动编号依据同版本已有构建，请保留输出目录。测试版高于相同基础版本的正式包，安装该正式包前需先卸载测试版。

MSI 完整交互界面在检测旧版本前显示 WiX 的非模态准备页，并在注册表搜索、安装空间计算期间保持可见，随后进入欢迎或维护页面。不要仅为消除快速机器上的短暂准备页而移除它，否则初始化较慢时会出现无窗口等待。此页面只覆盖 MSI 界面序列；Windows Installer 启动界面序列前的系统准备耗时不在其控制范围内。静默安装保持无界面。

静默安装指定 `INSTALLFOLDER` 时，请使用本地固定磁盘上的完整绝对路径，末级目录为 `PanasonicPostureManager`。服务固定安装到 `Program Files\PanasonicPostureManagerService`。

#### Windows 构建依赖

使用 Windows x64 CPython 3.11+ 完整安装。Windows CI 使用与 MSI 内置运行时一致的 Python 3.13，执行完整测试以及三种语言的 MSI 构建和解包验证。其他 Python 版本的源码兼容性按需检查。先确认 `python --version` 能输出版本。若 `Get-Command python` 指向 `WindowsApps` 且无法运行，请使用已安装解释器的绝对路径。可以建立项目专用虚拟环境来隔离构建依赖。

```powershell
# python 应为可运行的 x64 CPython；也可替换为其绝对路径。
python -m venv .venv-windows
& .\.venv-windows\Scripts\python.exe -m pip install -r packaging\windows\dependencies\requirements-ui.txt
& .\.venv-windows\Scripts\python.exe -m pip install --no-compile --target build\windows-dependencies -r packaging\windows\dependencies\requirements-ui.txt
dotnet tool install --global wix --version 5.0.2
wix extension add -g WixToolset.UI.wixext/5.0.2
wix extension add -g WixToolset.Util.wixext/5.0.2
& .\.venv-windows\Scripts\python.exe packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --check-environment
& .\.venv-windows\Scripts\python.exe packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --culture all
```

切换解释器时重新创建依赖目录。`--check-environment` 校验运行时、UI 依赖及许可证，实际构建另行验证 WiX 扩展和 MSI。修改安装器时保留依赖许可证，含非 ASCII 文本的 PowerShell 脚本使用带 BOM 的 UTF-8。

两平台共用的品牌图片、PNG 图标和姿态 SVG 位于 `data/assets/common/{branding,icons,postures}/`，Windows 专属图标和安装器图片位于 `data/assets/windows/`。修改共用浅色品牌图后，运行 `packaging/windows/scripts/prepare-branding.ps1` 生成深色版本并核对两种主题。Linux 安装树和 Windows 安装负载均保留图片分类。

Windows MSI 在 `HKLM\Software\Classes\AppUserModelId\work.mmoe.panasonic.PostureManager` 注册通知标题区的 `DisplayName` 和 `IconUri`；后者指向主安装目录的 `data\assets\icons\work.mmoe.panasonic.PostureManager-square.png`。这是预制的矩形 logo，托盘和通知大图标仍使用共用的原版圆角 PNG。注册值由 MSI 安装、修复和卸载管理，修改后需安装新 MSI 才会生效；源码运行不能据此声明已验证通知标题区外观。

Windows 姿态提示由常驻界面按需加载 PyWinRT，以现有 AppUserModelID 发送普通 Toast，使用 `ToastNotificationPriority.High`。此设置影响连接待机时的投递，部分设备可能亮屏，不保证延长横幅显示时间。原生接口不可用或发送失败时回退到 Qt 托盘消息。排查时检查 UI 依赖目录中的 `winrt/_winrt*.pyd`、通知和 XML DOM 绑定，以及已安装的开始菜单快捷方式。点击回调必须在 Qt 线程核对当前通知和姿态快照。

Linux D-Bus 集成脚本位于 `tests/integration/linux/`，包验收脚本位于 `tests/package/linux/`；常用 Make 入口保持不变。手工验收脚本位于 `tests/manual/{linux,windows}/`，必须取得目标机验收授权后才运行；路径回归测试只解析路径表达式，不导入或执行这些脚本。

#### Arch 包验证

在隔离环境中检查已构建的包：

```sh
make check-package PACKAGE=/path/to/package.pkg.tar.zst PACKAGE_NO_INSTALL=1
```

省略 `PACKAGE_NO_INSTALL=1` 会测试安装、重装和卸载，需要 root 或可用的 `unshare`。用 `PREVIOUS_PACKAGE=/path/to/old.pkg.tar.zst` 可测试升级。

## 发布

1. 同步版本号、中英日文 README、AUR 配方和翻译文件头。运行 `python packaging/common/release_version.py --tag v3.2.2`，标签换成本次版本。
2. 复制[简短双语模板](docs/releases/TEMPLATE.md)为 `docs/releases/v<版本>.md`，按下方规则整理自上个发布版本以来的变化，再翻译成英文并核对事实一致。
3. 审核双语正文，通过完整检查并取得发布授权后推送版本标签。工作流用该文件创建 Release，附上 Arch、Deb、RPM、三种语言的 Windows MSI 和 `SHA256SUMS`，随后更新两个 AUR 包。
4. 重建已有版本时，从所选源码提交手动运行发布工作流并指定原标签。同名附件会被替换，已有发布正文会保留。若重建影响用户，须同步更新线上中英文说明并注明实际构建提交。

### 发布说明写法

- 每种语言以一句话概述本版重点，通常保留 3～5 条主要变化；变化少时按实际条数写，删除模板中未受影响的平台条目，不为凑数添加内容。
- 每条标明受影响的平台，用普通用户能理解的一句话写清「什么场景下，解决了什么问题或新增什么能力」。同类修复合并，不逐条翻译 Git 提交。
- 支持范围未变时链接对应语言的 README，不重复整段平台和机型清单；支持范围有变化时明确写出，实验性支持仍须标注。
- 升级只写用户实际需要执行的操作。常规安装步骤链接 README，额外重启、重新登录、重新校准等要求仅在确有必要时写出。
- 已知问题仅保留会影响使用或升级决定的内容；不得把尚未确认的问题写成已修复，也不得把自动化检查写成真机验证。
- 内部协议、恢复记录、目录整理、测试数量和构建过程不列为用户变化；必要的维护细节写入本指南，动机与实际验证结果写入提交正文。中英文保留相同的变化、限制和升级要求，发布前删除模板占位内容。
