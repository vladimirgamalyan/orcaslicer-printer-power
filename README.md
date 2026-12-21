# Printer Power

An [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) plugin that puts a small **power strip under the 3D view** for a Klipper printer plugged into a Shelly smart plug:

- shows whether the printer is off, booting, ready, printing or in error, with the plug's power draw;
- **Turn on** switches the plug on and shows the boot progress until Klipper is ready;
- **Turn off** powers the printer off safely: heaters off, the nozzle cools below 50 °C with the part fan, the printer's system shuts down, and then the plug cuts power;
- **Power off after print**: a checkbox that makes the printer do all that by itself when the print ends, with no computer needed.

Install it from [Orca Cloud Plugin Hub](https://cloud.orcaslicer.com/app/plugins/plugin-hub/1f3f6cfb-86c4-48e5-b371-ce4f67948d24) (subscribe, then activate it in OrcaSlicer), or download `plugin/printer_power_any.py` and add it in OrcaSlicer under **File → Plugins**.

## Requirements

- OrcaSlicer 2.5.3 or later (plugin support).
- A **Shelly Gen2+ smart plug** (Plus, Pro, Gen3, Gen4: devices with the RPC API) that powers the printer, reachable over HTTP on your LAN, **without a password**. A fixed IP address (a DHCP reservation in your router) is recommended.
- A printer running **Klipper with Moonraker**, reachable from your computer without login (your LAN in Moonraker's `trusted_clients`, as in a standard install).
- The **printer kit** from the `printer/` folder of this repository: Klipper macros for the safe power-off and a small service that has the plug cut power after shutdown. Without it the plugin can still switch the plug on and off, but cannot power the printer off safely.

Optional parts: without `moonraker_url` the plugin only switches the plug; without the plug service the printer shuts its system down and power stays on.

## How it works

The safe power-off lives on the printer, not in the plugin:

1. **Turn off** (or the end of a print with **Power off after print** checked) runs the `POWER_OFF_SAFE` macro: heaters and motors off, the part fan cools the nozzle below 50 °C (at most 20 minutes), then Klipper asks Moonraker to shut the system down. While the nozzle cools, the panel shows the temperature and a **Cancel** button.
2. When the system powers off (not on reboot), the `printer-plug-off` service arms the plug's built-in timer, and the plug switches itself off 30 seconds later, when the system is already down. If the plug is off, missing or something other than the printer is plugged in (judged by its power draw), the service leaves it alone.

So the power-off after a print works with OrcaSlicer closed, and a printer without the plug keeps working as before: it just shuts its system down.

What **Turn off** does depends on the state:

| Printer state | Action |
|---|---|
| ready | `POWER_OFF_SAFE` (cool down, shut down) |
| printing or paused | asks, then `CANCEL_PRINT` and `POWER_OFF_SAFE` |
| nozzle cooling | the button becomes **Cancel** (`POWER_OFF_CANCEL`) |
| Klipper error, no macros | asks, then shuts the system down at once (Moonraker `/machine/shutdown`) |
| not responding | asks, then switches the plug off at once |

Every power-off asks for confirmation first (unless `confirm_off` is `false`).

## Setup

### 1. The plugin

1. Activate the plugin in OrcaSlicer (**File → Plugins**). The panel opens under the 3D view and asks for the plug address.
2. In the plugin's **Config** tab, enter the settings as JSON, for example:

   ```json
   {"plug_url": "http://192.168.1.50", "moonraker_url": "http://192.168.1.60:7125"}
   ```

3. Press **Run** in the Plugins window (or restart OrcaSlicer) to apply them.
4. On the first connection OrcaSlicer asks whether the plugin may access each address: answer **Yes**, then press **Retry** on the panel. The permission is kept; you can review it in the plugin's **Permissions** tab.

| Key | Default | Meaning |
|---|---|---|
| `plug_url` | `""` | address of the Shelly plug, e.g. `http://192.168.1.50` (**required**) |
| `moonraker_url` | `""` | Moonraker address, e.g. `http://192.168.1.60:7125`; empty: the printer is not polled and the button only switches the plug |
| `poll_seconds` | 5 | how often to poll the plug and the printer (every 2 s while something is in progress) |
| `boot_timeout_s` | 180 | after switching on, how long "Booting…" may last before it becomes "No connection" |
| `confirm_off` | `true` | ask before powering off |
| `dock` | `bottom` | where the panel opens: `bottom`, `left`, `right`, `float` |
| `panel_height` | 64 | panel height in pixels (at least 140 at the side or floating) |
| `language` | `auto` | `auto` (follows OrcaSlicer) or a language: `en`, `ru`, `de`, `es`, `fr`, `pt_BR`, `zh_CN`, `zh_TW` |

If you close the panel, **Run** in the Plugins window opens it again.

The panel is in English, Russian, German, Spanish, French, Portuguese (Brazil) and Chinese (Simplified and Traditional), following the language of OrcaSlicer; other languages get English. The translations were not written by native speakers: corrections are welcome in [Issues](https://github.com/vladimirgamalyan/orcaslicer-printer-power/issues).

### 2. The printer kit

Copy the `printer/` folder to the printer (for example with `scp -r printer pi@PRINTER:~/printer-power`), then on the printer:

1. **Macros.** Copy `power.cfg` next to your `printer.cfg` (usually `~/printer_data/config/`, or upload it in Mainsail/Fluidd), and add this line near the end of `printer.cfg`, after the includes of `mainsail.cfg` / `fluidd.cfg` and your own macros:

   ```ini
   [include power.cfg]
   ```

2. **Power off after print.** Add `_AUTO_OFF_AT_END` as the last line of the macro your slicer's end G-code calls (`PRINT_END`, `END_PRINT` or similar):

   ```ini
   [gcode_macro PRINT_END]
   gcode:
     ...
     _AUTO_OFF_AT_END
   ```

3. **Optional: power off after a G-code error during a print** as well. See the `_PRINT_ERROR` section at the end of `power.cfg`: either set `on_error_gcode: _PRINT_ERROR` in `[virtual_sdcard]`, or call `_PRINT_ERROR` first in your own error handler.

4. Restart Klipper (`RESTART`). Check: `AUTO_OFF` in the console answers `Power off after print: no`.

5. **The plug service.** From the copied folder, with the address of your plug:

   ```sh
   sudo sh install.sh http://192.168.1.50
   ```

   Optionally add the printer's power range right away, e.g. `--min-w 8 --max-w 600` (see below).

   It installs `/usr/local/sbin/printer-plug-off`, `printer-plug-off.service` and the shutdown hook `/usr/lib/systemd/system-shutdown/printer-plug-off-halt`, writes the settings to `/etc/default/printer-plug-off`, and finishes with a check like `now: at power-off the plug timer would be set to 30 s: the plug is on, 14 W`. To update the service later, run `sudo sh install.sh` without the address: the settings are kept.

   Settings in `/etc/default/printer-plug-off`:

   | Key | Default | Meaning |
   |---|---|---|
   | `PLUG_URL` | | the plug (required) |
   | `DELAY_S` | 30 | seconds from shutdown start to power-off; must cover the system shutdown |
   | `MIN_W`, `MAX_W` | 2, 4000 | the plug's draw (W) at shutdown that looks like this printer; outside it the plug is left alone |
   | `LOG` | `~/printer_data/logs/printer_plug_off.log` if that folder exists | log file (also visible in Mainsail/Fluidd); empty: systemd journal only |

   `printer-plug-off --check` tells what it would do now without changing anything; `journalctl -u printer-plug-off` shows what it did at the last shutdown.

   **Halt instead of power-off.** When the service has set the plug's timer, the shutdown hook ends the shutdown with a halt instead of powering the board off: the disks are already unmounted or read-only by then, so this is just as clean, and the board stays powered until the plug cuts power. This matters on printers with a power-loss supercapacitor, such as the Elegoo Neptune 4: a board that powered itself off draws next to nothing, keeps the capacitor charged after the cut, and then does not boot when power returns until the capacitor has drained, which can take many minutes. A halted board keeps drawing and drains it, as when you switch a running printer off by hand. On a Neptune 4 Pro, with the hook the printer booted normally when switched on 10, 30 or 60 seconds after the cut; without it, it did not boot 31 s, 60 s or 2.5 min after the cut and needed about 25 minutes without power. Without a plug, on reboot or when the plug is left alone nothing changes.

   **Power range.** The service cuts the power only if the plug's draw looks like the printer, so that it never switches off something else plugged in by mistake. The default 2–4000 W only skips an empty plug (4000 W is above what any Shelly plug can carry), so it works out of the box. To fit it to your printer, run `printer-plug-off --check` with the printer idle and again while the bed heats: it prints the draw now, e.g. `the plug is on, 14 W (the printer: 2-4000 W)`. Then set `MIN_W` a little below the idle draw and `MAX_W` above the heating draw, either with `sudo sh install.sh --min-w 8 --max-w 600` or by editing `/etc/default/printer-plug-off` (no restart needed: the service reads it at shutdown). An inverted range (MIN_W above MAX_W) falls back to the default.

Requirements on the printer: systemd, Python 3.7+, Moonraker allowed to shut the system down (a standard Moonraker install sets this up), `[pause_resume]` or a `CANCEL_PRINT` macro (Mainsail and Fluidd configs have one).

## Network access and privacy

The plugin makes plain HTTP requests only to the two addresses in its settings, on your LAN: the plug's RPC API (`/rpc/Switch.GetStatus`, `/rpc/Switch.Set`) and Moonraker (printer state, G-code commands, `/machine/shutdown`). It stores no credentials, sends nothing anywhere else and ignores system proxies. OrcaSlicer asks for permission before the first request to each address.

## Limitations

- Shelly Gen2+ plugs only (RPC API, switch 0). Gen1 plugs and other brands are not supported.
- No authentication: the plug must have no password, and Moonraker must accept requests from your computer without an API key.
- The panel shows the boot timer only when the plugin saw the plug switch on (Shelly does not report when it was switched).
- An emergency stop of Klipper (MCU or heater error) is handled by Klipper itself; the macros do not run then. **Turn off** still works: it shuts the system down at once.

Tested with OrcaSlicer 2.5.3 and a Shelly Plug M Gen3 on an Elegoo Neptune 4 Pro running Klipper. Other printers should work but have not been tested: reports are welcome.

## Development

```sh
uv run pytest
```

The plugin is a single file; its logic is in pure functions and a worker class that the tests call without OrcaSlicer, against a fake plug and a fake Moonraker. The tests of the plug service are in `tests/test_printer_plug_off.py`. Code comments and test names in the plugin are in Russian.

## Support

Questions and bug reports: [GitHub Issues](https://github.com/vladimirgamalyan/orcaslicer-printer-power/issues) or the comments on the Plugin Hub page.

## License

[MIT](LICENSE)
