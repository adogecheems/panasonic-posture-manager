<p align="center">
  <img src="data/assets/common/icons/work.mmoe.panasonic.PostureManager.png" alt="Panasonic 2-in-1 Tablet Posture Management Tool" width="144" height="144">
</p>

# Panasonic 2-in-1 Tablet Posture Management Tool

[简体中文](README.md) | English | [日本語](README.ja.md)

On **Windows and Linux**, this app automatically adjusts the built-in screen orientation to match how you position your convertible laptop.

The display on a Panasonic Let's note can turn the wrong way in tent or stand mode. I built this app to rotate the picture 180° in tent mode and keep it in normal landscape orientation in stand mode.

**Current version: 3.4.1** | [Download the app](https://github.com/adogecheems/panasonic-posture-manager/releases)

## Supported devices and installation

The app has been tested on the Panasonic Let's note QV8, QV9 and QV1 series. On other 360° convertibles, including the RZ series and models from other brands, Windows and Linux enable the features supported by the hardware. You don’t need to select a model.

| System | Installation steps |
| --- | --- |
| Windows 10 or 11 (x64) | Download the Windows installer in your preferred language. Double-click it and follow the instructions. Restart if prompted, then open the app once. |
| Linux (64-bit Intel or AMD, GNOME desktop) | Download and install the package for Arch Linux, Ubuntu, Debian or Fedora. On Arch Linux, you can also install from the AUR. Sign out and back in after installation. |

If you can choose a desktop at sign-in, check the [Linux desktop requirements (in Chinese)](MAINTENANCE.md#linux). KDE Plasma 6 support is experimental and untested on hardware.

If your system display language is Simplified Chinese or Japanese, the app uses that language. Otherwise, it uses English.

## Everyday use

The default mode is **Automatic**. Keep the laptop still for a moment so the app can detect its position.

| Posture | How to position the laptop | Built-in screen |
| --- | --- | --- |
| Laptop | Open it as you would for typing, with the keyboard facing up | Normal landscape |
| Tent | Prop it up in an inverted V | Rotates 180° |
| Stand | Rest the keyboard face down with the screen upright | Normal landscape |
| Tablet | Fold the screen all the way back against the base | The operating system controls automatic rotation |

In **Settings → Mode selection**, choose **Laptop**, **Tent** or **Stand** to switch manually. Select **Automatic** to resume automatic switching. **Tablet mode requires folding the screen all the way back.** This clears your manual selection.

### Confirm a switch

By default, the app asks before switching from Laptop to Tent and enters Stand automatically. In **Settings → Automatic mode**, you can toggle each prompt separately or turn off automatic tent detection.

If you briefly tilt the screen out of Tent while adjusting the hinge, you can usually return without confirming again. Once the device settles in Laptop or stays out of Tent for longer, the app follows your confirmation setting again.

Click the notification text to confirm. If you dismissed the notification or can't confirm directly, open **Current posture** and select **Enter tent mode** or **Enter stand mode**.

| Linux (GNOME) | Windows |
| --- | --- |
| ![Linux waiting for confirmation to enter tent mode](docs/screenshots/linux-en.png) | ![Windows waiting for confirmation to enter tent mode](docs/screenshots/windows-en.png) |

Linux withdraws prompts that no longer apply. Windows may keep them in the notification center. Clicking an expired prompt just opens the app.

### Startup and input

On **Windows**, the app starts at sign-in by default. You can turn off **Start at login** in Settings. Closing the window leaves the app running in the system tray. Click its icon to reopen the window or right-click and choose **Quit** to stop posture management. In Tent and Stand, the built-in keyboard and touchpad stay active. The app doesn't open the on-screen keyboard automatically.

On **Linux**, devices that report their fold state at startup can start in Tablet mode. After sign-in, the system can rotate the built-in display automatically without you having to unfold the screen first. In Tent and Stand, Linux disables the built-in keyboard and touchpad. Depending on your desktop settings, tapping a text field may open the on-screen keyboard. In any posture, try tapping the touchscreen to turn the display back on. If the laptop is asleep, use the power button.

On both platforms, the laptop and operating system handle input when the screen is fully folded back.

## Troubleshooting

| Problem | What to try |
| --- | --- |
| The app can't connect | On Linux, sign out and back in after installation, then reopen the app. On Windows, wait a moment. If the app still can't connect, run the installer, choose Repair and restart your PC. |
| The app detects the wrong posture | Open the laptop and place the base flat on a level desk. Leave it still for about two seconds, then select **Settings → Sensor → Calibrate** and confirm. |
| The screen doesn't rotate | Check **Current posture** for a confirmation prompt. Select **Retry** if available. If you're using an external display, turn off mirroring or disconnect it temporarily and try again. |
| On Linux, the app shows Tablet after startup but the built-in display doesn't rotate | Check that rotation lock is off. If the display still doesn't rotate, open the laptop and fold the screen all the way back again. |
| The built-in keyboard or touchpad stays disabled | Return the device to laptop position and select **Settings → Mode selection → Automatic**. |
| The app shows “Posture unconfirmed” after startup or doesn't detect tablet mode | Some devices only report their posture when the hinge moves. Open the laptop, then fold the screen all the way back against the base. You don't need to restart the app. |
| The keyboard can't wake Windows in tablet mode | Press the power button briefly. If you unfolded the laptop while the screen was off and the keyboard still can't wake it, see [Windows wake troubleshooting (in Chinese)](MAINTENANCE.md#windows). |

[Installation, removal and maintenance guide (in Chinese)](MAINTENANCE.md) | [License (AGPL-3.0-or-later)](LICENSE)
