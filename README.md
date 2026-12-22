# DCS-ATC plugin for DCSServerBot

Discord commands for DCS-ATC on a DCSServerBot server (role DCS Admin):

| Command | What it does |
|---|---|
| `/dcsatc status` | Installed version, newest release (betas included), on/off, running |
| `/dcsatc on` / `off` | Off writes `Scripts\DcsAtc\DcsAtcOff.txt` (the hook then doesn't start DCS-ATC) and stops it; on removes the file |
| `/dcsatc update [version]` | Downloads the release from Iceman1991/DCS-ATC-Release (small update if possible, like the app's own updater) and runs its setup silently |
| `/dcsatc install [version]` | Same for a new install (server task, this server's Saved Games) |
| `/dcsatc uninstall` | Runs DCS-ATC's uninstaller silently |
| `/dcsatc config [setting]` | Shows DCS-ATC's config.jsonc (API keys masked), or one setting with an English explanation, its allowed values and its default if config.jsonc doesn't list it |
| `/dcsatc set setting value [restart]` | Changes one setting in config.jsonc, comments kept, backup `config.jsonc.dcssb-bak`; restarts DCS-ATC so it uses it. Knows all 89 settings of 0.94, adds one the file doesn't list yet (e.g. `SynthWorkers`, `LlmFallback`), and checks type, range and allowed values. API keys can't be set from Discord. |
| `/dcsatc download file` | Posts the server's `charts.jsonc` or `frequencies.jsonc` so you can edit it. |
| `/dcsatc logs [hours]` | Posts atc-log.txt, atc-debug.txt, crash-log.txt and logbook.json as a zip, plus the debrief recordings of the last `hours` (default 6, 0 = none) that fit under Discord's 10 MB limit. |
| `/dcsatc modules` | Lists DCS Theatre Control's 15 modules (ATC, Range, AWACS, Tanker, Carrier, AI radio, Ground crew, JTAC, Center, GCI, CSAR, Checkride, Wingman, Mission scripts, OCS) and which are on. |
| `/dcsatc module module on [restart]` | Switches one module on or off: writes modules.txt (backup `modules.txt.dcssb-bak`) and the mission script's DcsTheatreControlModules.txt like the settings window, then restarts DCS Theatre Control. The F10 menu changes with the next mission load. |
| `/dcsatc restart` | Restarts DCS-ATC in the running mission |

**SkyEye** (DCSServerBot's own SkyEye extension, set up in nodes.yaml):

| Command | What it does |
|---|---|
| `/skyeye status` | Installed and newest version, on/off, running, callsign and frequencies |
| `/skyeye restart` | Restarts SkyEye only, DCS keeps running; also stops a SkyEye the bot isn't managing |
| `/skyeye on` / `off` | Same as `/extension enable` / `disable SkyEye`: starts or stops it now and keeps that setting |
| `/skyeye callsign` | Changes SkyEye's callsign (saved in nodes.yaml) and restarts SkyEye if it's running |
| `/skyeye frequency` | SkyEye's frequency for each map (saved in config/skyeye_frequencies.json). When a mission loads on a map with another frequency, SkyEye is switched to it and restarted, and the admin channel gets a note |
| `/skyeye update` | Downloads the newest SkyEye and restarts it if it was running |

**Weather:** `/realweather airport [time] [coalition] [wind clouds fog dust temperature pressure] [use_orig]` replaces DCSServerBot's own /realweather (remove `realweather` from opt_plugins): every part on by default, date never changed, time = mission / real / HH:MM; asks Yes / Later / No when people fly (Later = reload when empty); honours `mission_rewrite: false`. In game: `-realweather <icao|airport> [real|HH:MM]` (DCS Admin).

`config.jsonc`, `charts.jsonc` and `frequencies.jsonc` are copied to `Saved Games\DCS-ATC-DCSServerBot-backup` before every
install, update and uninstall and put back afterwards.

Install (on the server, as the user that runs the bot): `irm https://raw.githubusercontent.com/rmac7664/DCS-ATC-Cloud-Recognition/dcsserverbot/install.ps1 | iex`, then `/node restart`. By hand: copy `plugins\dcsatc` into DCSServerBot's `plugins` folder and add `dcsatc` to `opt_plugins` in `config\main.yaml`.

### Dropping charts.jsonc or frequencies.jsonc into Discord

Drop `charts.jsonc` or `frequencies.jsonc` (also `.json`, or a browser copy like `charts (1).jsonc`) into the server's
admin channel, as someone with the DCS Admin role, and the bot puts it into DCS Theatre Control:

- It checks the file first: it has to parse, and every airfield in charts.jsonc has to be a `{ ... }` entry. A broken
  file changes nothing and the reply says where the error is.
- It keeps the old file next to it as `charts.jsonc.<date-time>.dcssb-bak`.
- It replies with what changed (new, changed and removed airfields) and with what DCS Theatre Control logs about the
  file after loading it.
- charts.jsonc: DCS Theatre Control restarts so it uses the new charts. frequencies.jsonc: it applies them by itself.
- A file that would remove more than 3 airfields or entries is refused, so a file with only one airfield in it doesn't
  wipe the rest. Put the word `replace` in the message to do it anyway.

config.jsonc is not taken this way (it holds API keys and PC-only settings): use `/dcsatc set`.
