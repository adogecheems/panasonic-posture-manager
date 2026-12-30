# 安装、维护与构建

本指南供维护者使用。日常操作、姿态模式和常见问题见[使用说明](README.md)。

[安装](#安装) | [排查](#排查) | [卸载](#卸载) | [开发运行](#开发运行) | [构建与验证](#构建与验证) | [发布](#发布)

## 安装

### 校验下载文件

从 [GitHub Releases](https://github.com/adogecheems/panasonic-posture-manager/releases) 下载同一版本的安装包和 `SHA256SUMS`，放在同一目录。校验不通过或找不到对应文件名时，请重新核对版本和下载文件，暂缓安装。

**Linux**　在下载目录运行以下命令。确认输出中列出了准备安装的文件，且结果为 `OK`。`--ignore-missing` 会跳过未下载的其他平台安装包。

```sh
sha256sum --ignore-missing --check SHA256SUMS
```

**Windows**　在下载目录打开 PowerShell，运行以下命令。将所选 MSI 的 `Hash` 与 `SHA256SUMS` 中同名文件的摘要逐位核对，字母大小写可忽略。

```powershell
Get-FileHash -Algorithm SHA256 -Path .\*.msi | Format-List Path, Hash
```

### 安装软件包

下表以 3.4.0 为例。请使用实际下载的文件名。Ubuntu 和 Debian 需要 GTK 4.12 及以上版本、libadwaita 1.4 及以上版本，由包管理器安装依赖。

| 平台 | 安装方法 |
| --- | --- |
| Arch Linux | `sudo pacman -U ./panasonic-posture-manager-3.4.0-1-x86_64.pkg.tar.zst` |
| Ubuntu / Debian | `sudo apt install ./panasonic-posture-manager_3.4.0-1_amd64.deb` |
| Fedora | `sudo dnf install ./panasonic-posture-manager-3.4.0-1.x86_64.rpm` |
| Windows（简体中文） | 双击 `panasonic-posture-manager-3.4.0-zh-CN-windows-x64.msi`，按提示重启 |
| Windows（英文） | 双击 `panasonic-posture-manager-3.4.0-en-US-windows-x64.msi`，按提示重启 |
| Windows（日语） | 双击 `panasonic-posture-manager-3.4.0-ja-JP-windows-x64.msi`，按提示重启 |

Arch Linux 也可通过 AUR 安装，按需选择其中一种方式。

- 从源码构建并安装 `yay -S panasonic-posture-manager`
- 安装预构建包 `yay -S panasonic-posture-manager-bin`

安装或升级 Linux 包后，请注销并重新登录。若要立即启用或重启当前用户的会话服务，可在图形会话中运行以下命令。

```sh
systemctl --user restart panasonic-posture-manager-session.service
```

## 排查

先记下故障发生时间、设备姿态及最近一次操作，再查看对应平台的[Linux 日志](#linux)或 [Windows 日志](#windows)。

**校准失败**　确认物理开关已报告设备展开。将底座平放，静置约两秒后再校准。校准只接受最近两秒内的稳定重力读数。经历折叠、开关读数丢失、挂起或唤醒后，需重新收集样本。

**设置无法保存**　检查服务日志、存储空间和服务对设置目录的读写权限。检测偏好与校准数据由服务保存。

| 平台 | 设置文件 |
| --- | --- |
| Linux | `/var/lib/panasonic-posture-manager/settings.json` |
| Windows | `%ProgramData%\PanasonicPostureManager\State\settings.json` |

服务会将损坏的文件改名为 `settings.json.corrupt-*`，再使用默认设置。如果无法读取或隔离原文件，服务会在内存中使用默认值并阻止写入。请先备份原文件，排除存储或权限故障，再重启服务加载设置。不要放宽目录访问权限。

### Linux

仅支持 x86_64。登录时选择 GNOME 或 KDE Plasma 6 的 Wayland 会话，登录后运行 `echo "$XDG_SESSION_TYPE"`，输出应为 `wayland`。

#### 查看服务和日志

在当前用户的图形会话中检查桌面会话服务。

```sh
systemctl --user status panasonic-posture-manager-session.service
journalctl --user -b -u panasonic-posture-manager-session.service
```

再检查系统硬件服务。两组 `journalctl` 命令都只显示本次启动以来的日志。

```sh
systemctl status panasonic-posture-manager.service
journalctl -b -u panasonic-posture-manager.service
```

#### 折成平板开机后未识别

在第一次展开之前，运行 `panasonic-posture-manager-probe` 查看物理候选，再按下文[读取服务快照](#姿态已切换界面仍提示切换耗时较长)。若开关尚未注册，系统服务也可能已取得启动读数。折叠时应看到 `hardware_status=ok`、`hardware=true` 和 `target.mode=hardware`。姿态识别成功后还需检查 `applied`。

Linux 的 `panasonic-posture-manager-fold.service` 在主服务前运行一次。存在平板开关时优先使用开关。否则，辅助服务只在有唯一的嵌入式控制器、Intel HID 等待首次事件、且 ACPI 表中可验证从控制器字段到 `VGBS` 笔记本标志的映射时读取。判断依据是固件和驱动能力，不按厂商或型号放行。当前识别的映射为控制器 `0xB4` 的位 1，置位表示展开，清零表示折叠。未识别的固件编码不会触发读取。

辅助服务不执行固件方法，不修改驱动参数。它检查 `ec_sys` 的只读模式，只读一个字节，随后只卸载自己临时加载的模块。常驻服务没有加载模块的权限。内核对[直接访问控制器的风险](https://github.com/torvalds/linux/blob/master/drivers/acpi/Kconfig#L132-L147)有明确提示，排障时请勿扫描寄存器或开启写入。若模块不可用、系统禁止访问调试接口或读取失败，服务仍按普通开关路径运行。可用 `journalctl -b -u panasonic-posture-manager-fold.service` 检查本次启动的失败信息。

启动读数只在受保护的运行目录内交接一次，必须在 5 秒内接收且驱动实例和 ACPI 路径一致。主服务接收后持续检查物理开关。出现平板开关节点、开关异常、事件来源消失或改变、进入睡眠时均丢弃启动读数。复合输入节点不能作为独立开关抓取。若不能取得初值，自动模式显示“姿态待确认”，展开再完全折回即可触发开关。

使用 `Intel HID switches` 时，可进一步查看内核的开关注册方式。

```sh
cat /sys/module/intel_hid/parameters/enable_sw_tablet_mode
```

- `1` 表示首次收到折叠或展开事件时才注册开关。新节点出现后，服务在下一次轮询重新验证身份、能力和唯一性，读取当前状态。开关和启动读数都缺失时，`hardware_status=absent` 和 `hardware=false` 允许软件模式继续工作，不能证明屏幕已经展开。
- `2` 表示驱动加载时即尝试通过固件 VGBS 读取姿态。首次读取成功后，应看到 `hardware_status=ok`，折叠时 `hardware=true`、`target.mode=hardware`，展开时 `hardware=false`。显示回执另行检查。只看到开关节点不足以验证读数。

[内核驱动](https://github.com/torvalds/linux/blob/master/drivers/platform/x86/intel/hid.c#L527-L579)对部分固件延迟注册，以免错误的平板读数导致内置键盘和触控板不可用。仅在获准真机验证、有备用输入设备时，在引导菜单中临时追加 `intel_hid.enable_sw_tablet_mode=2`，分别以展开和完全折叠姿态冷启动，每次均在转动铰链前核对上述读数。任一读数不符，下次启动去掉该参数。重启应用或服务不会改变驱动加载时的选项。

两种姿态均验证通过且驱动作为模块加载时，可按需使用[可选模块配置](packaging/linux/modprobe.d/panasonic-posture-manager-intel-hid.conf)。先排除冲突选项，再将文件放入 `/etc/modprobe.d/`。若模块在 initramfs 中加载，按发行版要求重新生成 initramfs。撤销时只移除这份配置并按需重新生成 initramfs。配置在下次加载模块时生效，发行包不自动安装它。

#### 折成平板开机后已识别，但内屏没有自动旋转

在第一次展开前查看[服务快照](#姿态已切换界面仍提示切换耗时较长)。若只有启动读数，系统服务会等待传感器提供有效读数和当前会话确认显示，再由 `relay --switch-only` 通过虚拟开关上报 `SW_TABLET_MODE=1`。这个进程不抓取输入设备，触摸亮屏仍由单独的观察进程处理。服务收到当前请求的开关写入回执后才会确认 `applied.mode=hardware`。可在系统服务日志中检查该进程的启动和退出。

物理开关出现时，临时开关按最新物理状态交接，真实开关仍为平板时不会额外发送展开事件。传感器失效、会话失效或挂起时会释放临时开关。服务不会把自己的虚拟开关当作物理读数。

若已应用但仍不旋转，在 GNOME 图形会话中只读检查旋转锁和桌面是否接管内屏方向。

```sh
gsettings get org.gnome.settings-daemon.peripherals.touchscreen orientation-lock
gdbus call --session --dest org.gnome.Mutter.DisplayConfig \
  --object-path /org/gnome/Mutter/DisplayConfig --method org.freedesktop.DBus.Properties.Get \
  org.gnome.Mutter.DisplayConfig PanelOrientationManaged
```

旋转锁应为 `false`。若第二项为 `false`，检查 GNOME 是否进入触摸模式、是否识别到加速度计和内屏。可对照 Mutter 的[触摸模式判断](https://github.com/GNOME/mutter/blob/main/src/backends/native/meta-seat-impl.c#L1818-L1835)和[内屏方向管理条件](https://github.com/GNOME/mutter/blob/main/src/backends/meta-monitor-manager.c#L1057-L1084)。开关写入回执无法证明桌面已经接管方向。

#### 姿态已切换，界面仍提示切换耗时较长

读取系统服务的当前状态快照。

```sh
gdbus call --system --dest work.mmoe.panasonic.Posture \
  --object-path /work/mmoe/panasonic/Posture --method work.mmoe.panasonic.Posture.GetState
```

对照同一快照中的代次 `generation`、目标状态 `target` 和已应用状态 `applied`。

- 若 `applied` 与 `target` 一致，检查界面是否收到 `StateChanged` 信号，以及每秒一次的只读刷新是否正常。
- 若 `applied` 仍为空，按时间对照系统服务和桌面会话日志，查看当前代次的显示回执与输入执行结果。从软件姿态折回平板时，若 relay 仍在接管输入，须持续收到与当前目标匹配的回执。回执缺失或不匹配时，`applied` 会清空。
- 若此前抓取输入失败，确认 relay 已成功执行当前目标。会话还需重新完成显示事务，服务才能发布 `applied`。

会话适配器在独立线程中处理通知。没有待确认的提示时，通知线程不轮询锁屏状态。出现新提示时会重新查询，提示有效期间每秒复查。排查续租延迟时，分别核对桌面请求和系统服务回执的时间。

#### 唤醒后屏幕先旋转再转回

按时间对照系统服务的 `PrepareForSleep`、目标变化和用户会话的显示错误。保留日志及 `${XDG_STATE_HOME:-$HOME/.local/state}/panasonic-posture-manager/display.json` 原件，不要手动改写。

检查 `original_transform`。旧记录可能在笔记本方向已为 0 时仍保存帐篷或平板方向，导致挂起时恢复旧方向，唤醒后再转回。笔记本显示事务成功且回读一致后，恢复基准应更新为 0，并保留原有旋转锁偏好。事务或记录写入失败时，系统会回滚到此前的基准。

若切换前读取显示状态或校验布局失败，会话会报告失败并尝试恢复上一次接管的方向和旋转锁。恢复失败时保留日志，先重试恢复，再应用新目标。

#### KDE Plasma 旋转锁错误

KDE Plasma 6 Wayland 为实验性支持，尚未完成真实 Plasma 会话或真机验收。先检查是否有 `kscreenctl` 或 `kscreen-doctor`。两者都没有时，检查发行版的 KScreen 软件包。若内屏声明支持自动旋转，但 KScreen 未返回可识别的旋转策略，应用无法确认写入。请保留未完成的显示恢复记录。

#### 轻触屏幕无法亮屏

先区分熄屏和挂起。系统挂起时会停止触摸监听，应用不配置硬件唤醒。单纯熄屏时，检查系统服务日志中的监听错误。

- 帐篷和支架模式复用接管输入的 relay 进程。
- 笔记本和物理平板模式使用独立的 `relay --touch-only`。只有姿态已应用、会话就绪、传感器和物理开关正常时才会启动。它仅读取唯一可识别的直触式触摸屏的接触事件，不抓取键盘、触控板或折叠开关。监听失败时保留当前姿态，稍后重试。

发出 `KEY_WAKEUP` 只能证明已请求亮屏。在获准进行的真机验收中，分别检查直接折叠、从帐篷折叠和再次展开后的实际亮屏效果与键盘输入。

#### 只读硬件探测

普通用户可以运行以下命令，查看机型配置、输入设备和加速度计的候选信息。

```sh
panasonic-posture-manager-probe
```

探测只读取 sysfs 和机型配置，不改变设备状态。候选设备数量不足以证明机型兼容。

### Windows

在 PowerShell 中查看硬件服务状态和最近 100 行服务日志。

```powershell
Get-Service PanasonicPostureManagerHardware
Get-Content "$env:ProgramData\PanasonicPostureManager\Logs\hardware-service.log" -Tail 100
```

桌面会话日志、显示恢复记录和外观设置位于当前用户的 `%LOCALAPPDATA%\PanasonicPostureManager`。排查显示恢复失败时，请保留以下两个文件。

```text
%LOCALAPPDATA%\PanasonicPostureManager\native-display.log
%LOCALAPPDATA%\PanasonicPostureManager\native-display.json
```

| 现象 | 维护操作 |
| --- | --- |
| 服务缺失或界面断线 | 在本地控制台以普通用户打开界面。若服务缺失或启动失败，检查服务日志，用 MSI 修复并按提示重启。特权服务只能从受保护的安装目录运行。 |
| 服务正在运行，桌面尚未就绪 | 等待最多五秒。若出现“重试”，查看桌面会话日志，区分显示操作失败与硬件尚未就绪。 |
| 启动或唤醒后未识别姿态 | 将设备放稳，按下文步骤检查物理指示器。首次安装后还需确认已按提示重启。 |
| 唤醒后姿态生效慢 | 按时间对照唤醒、首次生成姿态目标和显示操作完成的记录，分别计算识别和显示耗时。WinRT 采样中断后可立即重连一次，持续失败时每次重试前等待两秒。 |
| 锁屏后方向变化 | 已运行的会话会切回自动模式并继续调整方向。服务刚重启时，先解锁以启动桌面会话。 |
| 从平板展开后方向迟迟未稳定 | 会话最多等两秒，期间只在必要时重新锁定旋转。若姿态仍不稳定，会话交还显示控制，待目标稳定后再应用。按时间核对物理开关、姿态目标和显示回执。 |

#### 识别物理姿态

所有机型都先查找唯一的 ACPI 物理指示器。服务检查实例 ID 和[硬件 ID 列表](https://learn.microsoft.com/zh-cn/windows-hardware/drivers/install/devpkey-device-hardwareids)中的 `ACPI\INT33D3`。其他厂商的[标准笔记本和平板指示器](https://learn.microsoft.com/en-us/windows-hardware/drivers/gpiobtn/acpi-descriptor-samples)须在硬件 ID 或兼容 ID 中声明 `PNP0C60`。由于[驱动也可注入状态](https://learn.microsoft.com/en-us/windows-hardware/drivers/gpiobtn/button-implementation)，扩展的只读路径还要求同一设备实例具有已分配的中断资源和活动的 `GUID_GPIOBUTTONS_LAPTOPSLATE_INTERFACE` 接口。根据服务日志区分以下情况。

- **只找到一个且可读**　服务只接受单字节的 0（平板）或 1（笔记本）。启动或唤醒后取得新读数即可恢复识别，即使设备一直折叠也无需重新展开。
- **确认没有匹配设备**　服务才会启用 ETW，等待 Intel HID Event Filter 的新事件 115。仅识别已知格式中通知字段的 `0xCC` 和 `0xCD`。若设备已折成平板，可先展开再折回。
- **匹配多个设备、无权访问或读取失败**　先排查设备和权限。此时服务不会改用 ETW。

#### 软件姿态写入失败

检查服务能否读写 `HKLM\SYSTEM\CurrentControlSet\Control\PriorityControl` 下的 `ConvertibleSlateMode`。这个 DWORD 记录软件输出，0 表示平板，1 表示笔记本。不要据此判断设备是否折叠。

服务首次改值前将原值保存到 `%ProgramData%\PanasonicPostureManager\State\registry-slate.json`，写入后再读回核对。请保留未完成的恢复记录，待服务重新取得可靠的物理读数后重试。

#### 熄屏期间展开后，内置键盘无法唤醒

先短按电源键唤醒，再确认键盘能否正常输入。Windows 版保持内置键盘可用，不配置键盘唤醒。单纯熄屏时，只要会话仍具备控制资格，姿态识别和显示调整就会继续。若设备已展开为笔记本，仍需检查系统是否进入了睡眠或待机。

记下复现时间，用以下只读命令检查电源能力、设备唤醒配置和系统事件。

```powershell
powercfg /a
powercfg /devicequery wake_armed
powercfg /devicequery wake_programmable
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-Power'; Id=506,507} -MaxEvents 16 |
    Select-Object TimeCreated, Id, Message
```

将进入和退出 Modern Standby 的时间、唤醒原因与服务日志中的物理状态、姿态目标和会话日志逐项核对。退出待机记录无法证明屏幕已经点亮，设备列表也不足以确定原因。参见微软的 [Modern Standby 唤醒来源说明](https://learn.microsoft.com/en-us/windows-hardware/design/device-experiences/modern-standby-wake-sources)。

真机验收时，在应用运行和正常退出两种情况下重复相同的折叠操作。分别记录屏幕是否点亮、键盘能否触发唤醒、唤醒后能否打字。自动化测试无法代替这项对照。

## 卸载

Linux 卸载前先停止当前用户的会话服务，让程序恢复屏幕方向和输入状态。

```sh
systemctl --user stop panasonic-posture-manager-session.service
```

| 平台 | 卸载方法 |
| --- | --- |
| Arch Linux | `sudo pacman -Rns panasonic-posture-manager` |
| Arch Linux（`-bin` 包） | `sudo pacman -Rns panasonic-posture-manager-bin` |
| Ubuntu / Debian | `sudo apt remove panasonic-posture-manager` |
| Fedora | `sudo dnf remove panasonic-posture-manager` |
| Windows | 在「已安装的应用」中卸载，按提示重启 |

Linux 卸载后会保留以下文件和目录。确认屏幕方向已恢复后，可按需清理。

- `/var/lib/panasonic-posture-manager/settings.json`
- `${XDG_STATE_HOME:-$HOME/.local/state}/panasonic-posture-manager/`

Windows MSI 会停止并移除服务，恢复安装前的平板指示器配置。确认应用已正常退出、显示已恢复后，可从 `%LOCALAPPDATA%\PanasonicPostureManager` 清理用户日志和恢复记录。

## 开发运行

以下开发、测试和构建命令均从仓库根目录执行。

**Linux**　准备 Python 3.11+、C11 编译器、Make、gettext、PyGObject、GTK 4、libadwaita 和 Wayland 桌面组件。先构建 relay 和翻译文件，再启动界面。

```sh
make
PYTHONPATH=src /usr/bin/python3 -m panasonic_posture.linux.app.cli
```

**Windows**　使用 64 位 Python 3.11+。在本地控制台以普通用户身份打开命令提示符。前两条命令用于首次准备虚拟环境，最后一条启动界面并连接已安装的硬件服务。

```bat
py -3 -m venv .venv-windows
.venv-windows\Scripts\python -m pip install -r packaging\windows\dependencies\requirements-ui.txt
packaging\windows\dev\run.cmd --language zh_CN
```

Linux 默认使用会话语言，开发时可在启动命令前加 `LANGUAGE=ja` 测试日语界面。Windows 默认使用系统显示语言，可用 `--language en|zh_CN|ja` 指定语言，或用 `--background` 在后台启动。

### 按机型调整姿态识别

两个平台都按实际硬件能力工作。找不到机型文件时使用通用配置，仍会探测物理开关、传感器和显示能力。`support_tier` 只标记验证情况。旧机型文件的 `unsupported` 按 `compatible` 处理，保留设备提示、安装方向和调参。旧服务的状态快照仍按原协议解码。

- 设备名称仅用于区分候选。名称变化后仍可选择唯一合格的设备。存在多个合格候选时，提示必须唯一匹配。不能用名称绕过能力、身份或权限校验。
- Linux 的 `switch_name`、`keyboard_name`、`touchpad_name` 分别提示专用开关、内置键盘和触控板。输入接管仍排除外接设备和直接触摸屏。`accel_name` 对应 IIO 设备名称。缓冲读取和 sysfs 读取必须指向同一加速度计。
- Windows 的 `accel_name` 可以填写 WinRT 枚举的标准加速度计设备 ID 或完整名称，区分大小写。优先选用稳定的设备 ID。多个候选时只打开唯一匹配的枚举 ID，重试时继续核对身份。
- 两个平台的 `mount_matrix` 都使用按行排列的九个数，允许近似正交的轴变换和轴反向。用户校准仍须满足独立的旋转矩阵校验。

共享的 v1 机型文件位于 [data/profiles/](data/profiles/)。Linux 优先查找 `/etc/panasonic-posture-manager/profiles/`。Windows 使用随 MSI 安装的受保护文件，调整后需重新构建安装包。不要在用户设置文件中写入机型参数。

只需调参时可以放置一个只包含 `match`、`policy` 和可选 `version` 的 JSON 文件。下面的示例将指定设备的帐篷俯仰角下限改为 60°，进入延迟改为 0.8 秒。请将厂商和产品名换成实际值。

```json
{
  "match": {"vendor": "Example Vendor", "product": "Example Convertible"},
  "policy": {"tent_min_pitch": 60, "enter_seconds": 0.8}
}
```

按目录优先级和文件名字典序查找。第一份匹配的完整机型文件提供硬件信息。排在它之前的第一份匹配调参文件只替换识别参数，保留设备名称、传感器安装方向和支持级别。也可以直接在完整机型文件中添加 `policy`。只填写有实测依据的差异，未填写的参数使用 [PolicyConfig](src/panasonic_posture/policy.py) 的默认值。

| 可选参数 | 含义 |
| --- | --- |
| `tent_min_pitch`、`tent_max_pitch`、`tent_max_roll` | 进入帐篷的俯仰角范围和最大侧倾角 |
| `tent_hold_min_pitch`、`tent_hold_max_pitch`、`tent_hold_max_roll` | 保持帐篷的角度范围，须覆盖进入范围 |
| `stand_min_flat`、`stand_hold_min_flat` | 进入与保持支架的最小平放角 |
| `settle_max_angle_degrees`、`stable_seconds`、`history_seconds` | 相邻样本的稳定角度差上限、稳定时长和平滑窗口 |
| `enter_seconds`、`tent_leave_seconds`、`stand_leave_seconds` | 进入延迟及两种姿态各自的退出延迟 |
| `tent_reentry_seconds` | 离开帐篷模式后可免确认返回的时间，默认 5 秒。设为 0 可关闭宽限。稳定回到笔记本姿态后，宽限立即结束。 |
| `stale_seconds` | 样本有效期 |

角度使用度。帐篷进入范围须跨过 90°，上限低于支架进入角。时间使用秒，取值为 0 到 5，样本有效期必须大于 0。未知字段、错误类型、非有限值或矛盾的范围会使整组 `policy` 失效，服务记录警告并保留有效的硬件配置。调参不会改变物理折叠优先级、用户确认偏好、租约或输入控制权限。

## 构建与验证

### 测试

**先隔离真实设备。** Linux 完整检查包含 `check-dbus`。两项集成测试都通过 `session_daemon.py` 注入模拟机型、传感器、物理开关和执行器。临时会话总线只隔离消息。为避免测试代码变更时触及宿主硬件，请以普通用户在屏蔽真实 `/sys` 和设备节点的环境中运行完整检查。

```sh
make WERROR=1 check
```

若只需在开发机上运行 D-Bus 集成测试，可使用 Bubblewrap。以下命令只读挂载仓库，隔离网络和设备，并为测试提供独立的临时目录。

```sh
bwrap --ro-bind / / --tmpfs /sys --dev /dev --proc /proc \
    --tmpfs /tmp --tmpfs /run --ro-bind "$PWD" /tmp/src --chdir /tmp/src \
    --unshare-pid --unshare-net --die-with-parent --setenv HOME /tmp \
    --unsetenv XDG_RUNTIME_DIR --setenv PYTHONDONTWRITEBYTECODE 1 make check-dbus
```

按改动选择目标测试、执行 Windows 完整检查和记录跳过项的方法见 [AGENTS.md 第 6、10 节](AGENTS.md)。Linux D-Bus 集成测试位于 `tests/integration/linux/`，包验收脚本位于 `tests/package/linux/`。

手工验收脚本位于 `tests/manual/{linux,windows}/`，仅在取得目标机验收授权后运行。自动化路径测试只检查路径表达式，不导入或执行这些脚本。

### CI

每次推送和拉取请求都会触发 Linux 和 Windows 工作流。两者也支持手动运行，不按修改路径过滤。仅修改文档、版本元数据或共用资源时同样会执行检查。

| 工作流 | 运行环境和检查范围 |
| --- | --- |
| [Linux 兼容性检查](.github/workflows/linux.yml) | 使用 Python 3.11 和 3.13 分别执行指定测试。Make 步骤显式指定当前矩阵的解释器。 |
| [Linux 完整检查](.github/workflows/linux.yml) | Ubuntu 24.04 使用系统 Python 和发行版的 PyGObject、GTK、libadwaita。先检查 GI 和 Broadway 依赖，再运行 `make WERROR=1 PYTHON=/usr/bin/python3 check`，包括完整单元测试、独立 Broadway 界面测试和临时会话总线上的 D-Bus 集成测试。 |
| [Windows 检查](.github/workflows/windows.yml) | Python 3.13 x64 运行 Windows、共享界面、会话刷新和翻译测试。构建三种语言的 MSI，执行管理解包，在内置运行时中导入界面模块，最后上传安装包。此流程不实际安装软件或启动服务。 |
| [发布](.github/workflows/release.yml) | 在本次构建的源码提交上复用 Linux 工作流。Linux 检查和 Arch、Deb、RPM、Windows 打包全部成功后，才会上传发布附件并更新 AUR。手动重建也会重新检查所选提交。 |

自动化检查不能代替真实桌面会话和真机验收。

### 打包

首次构建 Windows 包前请先准备 [Python 依赖和 WiX](#windows-构建依赖)。下表的 Windows 命令假定当前 `python` 指向构建用的解释器。

| 平台 | 命令 | 输出 |
| --- | --- | --- |
| Arch Linux | `(cd packaging/linux/aur && makepkg --cleanbuild)` | 默认在 `packaging/linux/aur/` |
| Debian / Ubuntu | `make package-deb` | `dist/packages/` |
| Fedora | `make package-rpm` | `dist/packages/` |
| Windows MSI（正式） | `python packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --culture all` | `dist/windows/` 下三个带语言标识的 MSI |
| Windows MSI（安装测试） | `python packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --test-build` | `dist/windows/` 下带 `build<N>` 的 MSI，默认简体中文 |

Linux 的 Deb 构建会重新编译 relay 和翻译文件，在临时目录中构建 wheel，保留仓库中已有的其他构建产物。RPM 从 `HEAD` 创建源码归档，要求工作树干净。Arch 的默认配方从版本标签获取源码，AUR 构建不再运行 `make check`。发布工作流独立执行完整测试和包验收。请在隔离环境中构建。

Windows 正式构建生成 `zh-CN`、`en-US` 和 `ja-JP` 三个 MSI，每份都包含三种应用界面语言。每次安装测试使用新的 `--test-build` 编号。自动编号取输出目录中同版本已用的最大编号加一，请保留已有测试包。也可显式指定新编号，例如 `--test-build 7`。换回相同基础版本的正式包前，请先卸载测试版。

#### Arch 包验证

Arch 源码包和 AUR `-bin` 都将纯 Python 文件安装在 `/usr/lib/panasonic-posture-manager/python`。当前系统解释器仍从系统目录加载 PyGObject。构建 `-bin` 时，请使用符合此目录布局的发布归档。若旧归档使用带 Python 版本号的 `site-packages`，需先从源码重建。

先在隔离环境中检查包内路径、文件内容、入口和依赖，将示例路径替换为实际包路径。

```sh
make check-package PACKAGE=/path/to/package.pkg.tar.zst PACKAGE_NO_INSTALL=1
```

只有在隔离环境中测试安装、重装和卸载时才省略 `PACKAGE_NO_INSTALL=1`。这些测试需要 root 或可用的 `unshare`。如需测试升级，再传入 `PREVIOUS_PACKAGE=/path/to/old.pkg.tar.zst`。

#### Windows 构建依赖

使用完整安装的 Windows x64 CPython 3.11+ 和 .NET SDK。构建解释器与 MSI 内置运行时的 Python 主次版本、字节码格式和架构必须一致。要复现 Windows CI，请使用 Python 3.13 x64。

先在 PowerShell 中运行 `python --version`。若 `Get-Command python` 指向 `WindowsApps` 且无法启动解释器，请改用已安装解释器的绝对路径。下列命令分别准备开发环境和随包分发的依赖。更换 Python 版本时，请重新创建虚拟环境和依赖目录。

```powershell
python -m venv .venv-windows
& .\.venv-windows\Scripts\python.exe -m pip install -r packaging\windows\dependencies\requirements-ui.txt
& .\.venv-windows\Scripts\python.exe -m pip install --no-compile --target build\windows-dependencies -r packaging\windows\dependencies\requirements-ui.txt
```

首次安装 WiX 及其扩展时，保持以下三个版本一致。

```powershell
dotnet tool install --global wix --version 5.0.2
wix extension add -g WixToolset.UI.wixext/5.0.2
wix extension add -g WixToolset.Util.wixext/5.0.2
```

先用 `--check-environment` 检查运行时、WiX 可执行文件、界面依赖和许可证。通过后再构建三个正式包。构建过程会加载 WiX 扩展并验证每个 MSI。

```powershell
& .\.venv-windows\Scripts\python.exe packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --check-environment
& .\.venv-windows\Scripts\python.exe packaging\windows\scripts\build_msi.py --dependencies build\windows-dependencies --culture all
```

#### Windows 安装器维护

以下路径相对于 `packaging/windows/`。构建器会将安装所需脚本放在 MSI 约定的固定位置。修改安装器时请保留依赖许可证，含非 ASCII 文本的 PowerShell 脚本使用带 BOM 的 UTF-8。

| 目录 | 内容 |
| --- | --- |
| `scripts/` | 应用文件组装、MSI 构建和品牌图生成脚本 |
| `dependencies/` | 界面依赖清单和随包分发的第三方许可证 |
| `msi/` | WiX 定义、安装器语言与许可资源、快捷方式修复脚本 |
| `service/` | 硬件服务和平板指示器配置的安装维护脚本 |
| `dev/` | 源码启动入口和驱动开发工具，不随正式包分发 |

**交互安装**　在检测旧版本前显示 WiX 的非模态准备页。注册表搜索和安装空间计算完成后，再进入欢迎或维护页面。请保留准备页，避免较慢的机器在初始化时长时间没有可见窗口。Windows Installer 进入界面序列之前的系统准备时间不受此页控制。

**静默安装**　全程不显示界面。指定 `INSTALLFOLDER` 时，请使用本地固定磁盘上的完整绝对路径，末级目录为 `PanasonicPostureManager`。硬件服务固定安装到 `Program Files\PanasonicPostureManagerService`。

#### 品牌图片与 Windows 通知

两平台共用的品牌图片、PNG 图标和姿态 SVG 位于 `data/assets/common/{branding,icons,postures}/`，Windows 专属图标和安装器图片位于 `data/assets/windows/`。修改共用浅色品牌图后，运行 `packaging/windows/scripts/prepare-branding.ps1` 生成深色版本并核对两种主题。Linux 安装树和 Windows 安装负载均保留图片分类。

**标题区图标**　MSI 在 `HKLM\Software\Classes\AppUserModelId\work.mmoe.panasonic.PostureManager` 注册 `DisplayName` 和 `IconUri`。`IconUri` 指向主安装目录下预制的矩形图标 `data\assets\icons\work.mmoe.panasonic.PostureManager-square.png`。托盘和通知大图标使用共用的圆角 PNG。注册值由 MSI 在安装、修复和卸载时管理。修改后需安装新 MSI 才能验证标题区外观。

**通知投递**　常驻界面按需加载 PyWinRT，使用现有 AppUserModelID 发送普通 Toast，并设置 `ToastNotificationPriority.HIGH`。该优先级影响连接待机期间的投递，部分设备可能亮屏，但不保证延长横幅显示时间。原生接口不可用或发送失败时，应用改用 Qt 托盘消息。

排查投递失败时，检查界面依赖目录中的 `winrt/_winrt*.pyd`、通知和 XML DOM 绑定，以及已安装的开始菜单快捷方式。处理点击时，必须在 Qt 线程核对当前通知和姿态快照。

## 发布

1. **核对版本。** 同步 `pyproject.toml`、`__version__`、三种语言的 README、AUR 配方和翻译文件头。运行 `python packaging/common/release_version.py --tag v3.4.0`，将示例标签换成本次版本。
2. **准备发布说明。** 将[双语模板](docs/releases/TEMPLATE.md)复制为 `docs/releases/v<版本>.md`。整理上次发布以来的用户可见变化，按下方规则核对中英文内容。
3. **发布新版本。** 审核双语正文、通过完整检查并取得发布授权后，推送版本标签。工作流用该文件创建 Release，上传 Arch、Deb、RPM、三种语言的 Windows MSI 和 `SHA256SUMS`，随后更新两个 AUR 包。

**重建已有版本**　从所选源码提交手动运行发布工作流并指定原标签。工作流会替换同名附件，保留原有发布正文。若重建影响用户，请同步更新线上的中英文说明并注明实际构建提交。

### 发布说明写法

- 保留 `## 简体中文` 和 `## English` 两个标题。每种语言先用一句话概述重点，通常列出 3～5 条变化。变化较少时按实际条数写，删除未受影响的平台条目。
- 每条标明平台，用一句话说明使用场景和用户能看到的改善。合并同类修复。内部协议、恢复记录、目录调整和构建细节留在维护指南，动机与验证结果写入提交正文。
- 安装方法和支持范围用对应语言的 README 链接说明。将模板中链接的 `VERSION` 替换为版本号，保留标签前缀 `v`。若支持范围有变化，直接写明变化并标注实验性支持。
- 升级提醒只列出本次必需的操作，例如重启、重新登录或重新校准。已知问题只列出会影响使用或升级决定的内容。
- 发布前核对两种语言的变化、限制和升级要求，替换所有占位符。不要将未经确认的问题写成已修复，也不要将自动化测试写成真机验收。
