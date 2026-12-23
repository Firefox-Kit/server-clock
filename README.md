# Server Clock

A small Windows desktop clock that shows the current time of any web server to the millisecond. It also has an alarm that goes off by the server's time.

## Features

- Enter an address to measure and show that server's time. It is measured again every 60 seconds.
- See how far the server is from your PC's clock (Offset) and how far off the measurement may be (Uncertainty).
- Set an alarm by the server's time, with countdown beeps at the seconds you choose.
- Switch between 24-hour and 12-hour time, and show or hide milliseconds.
- The window adapts its size to your screen, and you can resize it in proportion by dragging a corner.

## Installation

1. Download `Server_clock.exe` from [Releases](../../releases).
2. Run it. There is nothing to install.

**Requirements:** 64-bit Windows 10 or 11, the [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/) and an internet connection. The program has only been tested on Windows 11. Without WebView2, the window stays empty.

The program is not code-signed, so Windows may show a warning the first time you run it.

## Usage

| To do this | Do this |
|---|---|
| Change the server | Enter an address and press **Go** |
| Set an alarm | Open **Timer**, enter the target time and press **Set**. A time that has already passed counts as tomorrow. |
| Choose the countdown beeps | Open the menu to the left of the minimize button and enter the seconds left, for example `1-5, 8, 11-13` |
| Change the volume | Drag the slider on the right, or use the mouse wheel or the Up and Down keys |
| See past measurements | Press **Log** |
| Save past measurements | Press **Log** 5 times within 1.5 seconds. A text file is saved in the folder of the EXE. |
| Resize the window | Drag any corner. The window and everything in it keep their proportions. |
| Make the log taller | With the log open, drag the bottom edge |
| Restore the window's position or automatic size | Choose **Reset Position** or **Reset Size** in the menu to the left of the minimize button |

Times are shown in your PC's time zone.

### Window size

The window takes up the same share of every screen, and adapts when the resolution changes or you move it to another monitor.

| Screen | Automatic size |
|---|---|
| 1920 × 1080 | 420 × 168 |
| 2560 × 1440 | 560 × 224 |
| 3840 × 2160 | 840 × 336 |

To keep the text readable, the window never gets smaller than 420 × 168 at 100% Windows display scaling (630 × 252 at 150%). A size you choose yourself lasts until you close the program.

## Accuracy

The `Date` header in a server's response only goes down to the second. The program sends several requests around the moment the second changes to narrow the time down to milliseconds. The remaining error depends mostly on the round-trip time to the server and is shown as Uncertainty.

Some servers send a `Date` that is late or early. Known types are recognized automatically.

| Server | How it is handled |
|---|---|
| nginx, Apache and similar | `Date` is used as is |
| IIS, Kestrel and others that can be up to 1 second late | The expiry times of pages and cookies are used. If there are none, the uncertainty is widened. |
| CDNs and caches | Stored responses are detected, then avoided or corrected with `Age` |
| Amazon S3 | Measured with GET requests |

**Known limits**

- If a server is late and nothing in its responses reveals this, the first measurements can be off by more than the uncertainty shown (up to about 0.7 seconds in tests).
- Servers that send no `Date` or do not answer HEAD requests cannot be measured.
- If the server's own clock is wrong, the wrong time is shown.

## Network use

- The program sends short requests to the server you enter every 60 seconds, usually 12 or fewer each time and about 40 at most. If the server redirects to another address, the program follows it.
- At startup it loads a font from Google Fonts. If that fails, it uses a system font.
- It does not collect or send any usage data.

## Running from source

Tested with Python 3.14.

```powershell
python -m pip install -r requirements.txt
python Server_clock.py
```

## Building the EXE

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --icon icon.ico --add-data "icon.ico;." Server_clock.py
```

The result is `dist\Server_clock.exe`.

## License

The source code of this program is released under the [MIT License](LICENSE). The licenses of the other open-source components included in the EXE are in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).
