<p align="center">
  <img src="data/assets/common/icons/work.mmoe.panasonic.PostureManager.png" alt="Panasonic 2-in-1 Tablet Posture Management Tool" width="144" height="144">
</p>

# Panasonic 2-in-1 Tablet Posture Management Tool

[简体中文](README.md) - English - [日本語](README.ja.md)

This cross-platform tool detects the posture of Let's note convertible laptops such as the Let's note QV and Let's note RZ, and automatically adjusts the built-in screen orientation on **Windows and Linux**.

I developed this app because these 2-in-1 laptops can sit in tent or stand posture, but their built-in hardware and software don't handle those positions correctly. In tent posture, the picture rotates 180° automatically. In stand posture, the screen stays in landscape for touch input.

**Current version: 3.2.2** - [Download an installer](https://github.com/adogecheems/panasonic-posture-manager/releases)

## Screenshots

| Linux (GNOME) | Windows |
| --- | --- |
| ![Linux current posture page awaiting confirmation to enter tent mode](docs/screenshots/linux-en.png) | ![Windows current posture page awaiting confirmation to enter tent mode](docs/screenshots/windows-en.png) |

## Supported devices and installation

The tool has been verified on the Panasonic Let's note QV8, QV9 and QV1 series. On other 360° convertibles, available features depend on the hardware. The app uses the system display language to select English, Simplified Chinese or Japanese.

| System | How to install |
| --- | --- |
| Windows 10 or 11 (64-bit) | Choose an installer language on the downloads page, double-click the installer and follow the prompts. Restart if prompted. |
| Linux (64-bit Intel or AMD, GNOME desktop) | Download and install the package for Arch Linux, Ubuntu, Debian or Fedora. Arch Linux users can also build the package from the AUR. Sign out and back in after installation. |

Linux users can also try KDE Plasma 6. Support is experimental and has yet to be verified on hardware. If you have several desktop options at sign-in, check the [desktop session requirements (Chinese)](MAINTENANCE.md#linux).

## Everyday use

The app starts at sign-in by default. Once the device is steady, the built-in screen follows its posture.

| How you position the laptop | What the screen does |
| --- | --- |
| Laptop, keyboard facing up | Stays in normal landscape orientation |
| Tent, propped up in an inverted V | Rotates 180° |
| Stand, keyboard facing down | Stays in normal landscape orientation |
| Tablet, screen folded all the way back | The operating system takes over automatic rotation |

In tent and stand modes, Linux disables the built-in keyboard and touchpad. Depending on your desktop settings, tapping a text field can bring up the on-screen keyboard. Windows keeps the built-in keyboard and touchpad available, and the app does not open the on-screen keyboard automatically. When the screen is folded all the way back, the device and operating system handle input.

- **Choose a mode.** Under **Settings → Mode selection**, choose Automatic, Laptop, Tent or Stand. To use the device as a tablet, fold the screen all the way back.
- **Confirm a switch.** By default, the app asks before switching from laptop to tent. Let the device settle, then click the notification body or confirm on the home page. You can change the tent and stand prompts separately under **Settings → Automatic mode**.
- **Tap to wake on Linux.** When the display turns off, try tapping the touchscreen to wake it in laptop, tent, stand or fully folded tablet posture.
- **Linux posture alerts.** Use the home page to confirm if the notification asks you to do so or if you dismiss it. The app withdraws the alert when the device moves out of the posture that triggered it.
- **Windows posture alerts.** Earlier alerts may still appear in the notification center after the device changes posture.

## Troubleshooting

| Symptom | What to try |
| --- | --- |
| The app shows that it is disconnected | Reopen the app. If you just installed it on Linux, sign out and back in first. On Windows, if it still can't connect, run the installer, choose Repair and restart. |
| The app detects the wrong posture | Open the device as a laptop and place the base on a level desk. Leave it still for about two seconds, then choose **Calibrate** under **Settings → Sensor**. |
| The screen doesn't rotate | Click **Retry**. If an external display is connected, check display mirroring and arrangement. |
| The keyboard or touchpad stays disabled | Return the device to laptop posture and choose **Automatic** under **Settings → Mode selection**. |
| The device doesn't enter tablet posture when fully folded | Unfold the screen, then fold it all the way back again. |
| The built-in keyboard cannot wake Windows after the screen turns off in tablet posture | Briefly press the power button to wake the device. The built-in keyboard may be unable to wake it when fully folded back. If it still cannot wake the device after you unfold it into laptop posture while the screen is off, further investigation is needed. |

[Installation, removal and maintenance guide (Chinese)](MAINTENANCE.md) - [License (AGPL-3.0-or-later)](LICENSE)
