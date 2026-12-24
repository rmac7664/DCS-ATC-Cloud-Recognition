"""DCS Theatre Control (formerly DCS-ATC) for DCSServerBot: status, on/off, install, update and uninstall from Discord.
Also /skyeye, /realweather and /missionscripting (see and change what DCS's MissionScripting.lua sanitizes).

DCS Theatre Control (https://github.com/Iceman1991/DCS-ATC-Release) is installed by its own Inno setup. On a dedicated
server the DCS hook in Saved Games starts DcsTheatreControl.exe --auto with every mission, unless
Scripts\\DcsTheatreControl\\DcsTheatreControlOff.txt exists (before 0.93.0: DcsAtc.exe, Scripts\\DcsAtc\\DcsAtcOff.txt).
This plugin uses exactly those mechanisms: the switch file, the setup from the release, and Inno's uninstaller.
"""
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import time
import zipfile

import aiohttp
import certifi
import discord
import psutil
import ssl

from core import Plugin, Group, utils, Server, Status, command, MizFile, Coalition
from discord import app_commands
from discord.ext import commands
from services.bot import DCSServerBot

from . import jsonc
from .settings_help import HELP, SECRET, DEFAULTS, RANGES, CHOICES

# English names the settings window shows for German values
CHOICE_ALIASES = {"AiFlightComms": {"full": "voll", "tactical": "taktisch", "off": "aus"}}
from .listener import DCSATCEventListener

# Renamed to DCS Theatre Control in 0.93.0 (Dec 2026): new names first, the DCS Theatre Control ones still work.
REPO_APIS = ["https://api.github.com/repos/Iceman1991/DCS-Theatre-Control-Release/releases",
             "https://api.github.com/repos/Iceman1991/DCS-ATC-Release/releases"]
ASSET_PREFIXES = ("https://github.com/Iceman1991/DCS-Theatre-Control-Release/releases/download/",
                  "https://github.com/Iceman1991/DCS-ATC-Release/releases/download/")
FULL_ZIPS = ("DCS-Theatre-Control.zip", "DCS-ATC.zip")
SMALL_ZIPS = ("DCS-Theatre-Control-Update.zip", "DCS-ATC-Update.zip")
MANIFEST = "manifest.json"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{6B7E2C1A-4D2F-4E8B-9A11-DC5A7C0A7C01}_is1"
APP_KEYS = (r"Software\DCS Theatre Control", r"Software\DCS Theatre Control")
EXES = ("DcsTheatreControl.exe", "DcsAtc.exe")   # an install updated from DCS-ATC has both (same program)
# Your own files in the app folder: kept over every install, update and uninstall (charts\ stays the release's).
KEEP = ["config.jsonc", "charts.jsonc", "frequencies.jsonc", "flightplans.jsonc", "modules.txt"]
SETUP_TIMEOUT = 20 * 60
# DCS theatre name -> name in the /skyeye frequency list
SKYEYE_MAPS = {"default": "All other maps (default)", "Afghanistan": "Afghanistan", "Caucasus": "Caucasus",
               "Falklands": "South Atlantic", "GermanyCW": "Cold War Germany", "Iraq": "Iraq", "Kola": "Kola",
               "MarianaIslands": "Marianas", "MarianaIslandsWWII": "Marianas WWII", "Nevada": "Nevada",
               "Normandy": "Normandy", "PersianGulf": "Persian Gulf", "SinaiMap": "Sinai", "Syria": "Syria",
               "TheChannel": "The Channel"}


def _reg(key: str, name: str) -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return None


def _reg_set(key: str, name: str, value: str):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _num(version: str) -> tuple:
    import re
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", version or "")
    return tuple(int(x) for x in m.groups()) if m else ()


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


_EXE_NAMES = {e.lower() for e in EXES}


def _exe(app: str) -> str | None:
    return next((os.path.join(app, e) for e in EXES if os.path.exists(os.path.join(app, e))), None)


def _kill_app() -> int:
    n = 0
    for p in psutil.process_iter(['name']):
        if (p.info['name'] or '').lower() in _EXE_NAMES:
            try:
                p.kill()
                p.wait(10)
                n += 1
            except psutil.Error:
                pass
    return n


def _app_running() -> bool:
    return any((p.info['name'] or '').lower() in _EXE_NAMES for p in psutil.process_iter(['name']))


def _start_app(app: str) -> None:
    """Start the app with --auto the way the DCS hook does (start "DCS Theatre Control" /min ...): own console,
    minimized."""
    exe = _exe(app)
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 7   # SW_SHOWMINNOACTIVE
    flags = subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([exe, '--auto'], cwd=app, startupinfo=si, close_fds=True,
                         creationflags=flags | 0x01000000)   # CREATE_BREAKAWAY_FROM_JOB: survives a bot restart
    except OSError:
        subprocess.Popen([exe, '--auto'], cwd=app, startupinfo=si, close_fds=True, creationflags=flags)


def _setting_paths(data: dict) -> list[str]:
    paths = []
    for k, v in data.items():
        paths.append(k)
        if isinstance(v, dict):
            paths += [f"{k}.{c}" for c, cv in v.items() if not isinstance(cv, (dict, list))]
    return paths


def _show(value, key: str) -> str:
    if key.split('.')[0] in SECRET:
        return '"(set)"' if value else '""'
    return json.dumps(value, ensure_ascii=False)


async def setting_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    try:
        app = DCSATC.app_dir()
        with open(os.path.join(app, 'config.jsonc'), encoding='utf-8-sig') as f:
            data = jsonc.loads(f.read())
        cur = (current or '').lower()
        paths = _setting_paths(data) + [k for k in HELP if k not in data]
        hits = [p for p in paths if cur in p.lower() or cur in HELP.get(p.split('.')[0], '').lower()]
        return [app_commands.Choice(name=p[:100], value=p) for p in hits[:25]]
    except Exception:
        return []


def _confirm_folder_dialogs(pid: int):
    """The setup asks for the server's Saved Games folder even when silent (Inno calls NextButtonClick then too).
    The registry holds the right folder, preselected in that dialog: press OK in any dialog box of the setup."""
    import win32con
    import win32gui
    import win32process
    try:
        own = {pid} | {c.pid for c in psutil.Process(pid).children(recursive=True)}
    except psutil.Error:
        return

    def visit(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.GetClassName(hwnd) != '#32770':
            return True
        if win32process.GetWindowThreadProcessId(hwnd)[1] in own:
            win32gui.PostMessage(hwnd, win32con.WM_COMMAND, win32con.IDOK, 0)
        return True

    win32gui.EnumWindows(visit, None)


def _run(args: list[str], timeout: int = SETUP_TIMEOUT) -> int:
    proc = subprocess.Popen(args)
    end = time.time() + timeout
    while proc.poll() is None:
        if time.time() > end:
            proc.kill()
            raise TimeoutError(f"{os.path.basename(args[0])} did not finish in {timeout // 60} minutes")
        _confirm_folder_dialogs(proc.pid)
        time.sleep(0.5)
    return proc.returncode


TIME_CHOICES = ["mission", "real", "05:30", "06:30", "08:00", "10:00", "12:00", "14:00", "16:00", "18:00", "19:30", "22:00"]


def _parse_time(value: str) -> int | None:
    """'HH:MM' -> seconds after midnight; None if it isn't a time."""
    import re
    m = re.fullmatch(r"\s*(\d{1,2})[:.h]?(\d{2})\s*", value or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60


async def time_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    labels = {"mission": "Keep the mission's time", "real": "Real time now at that airport"}
    return [app_commands.Choice(name=labels.get(x, x), value=x) for x in TIME_CHOICES
            if not current or current.lower() in x or current.lower() in labels.get(x, '').lower()][:25]


# Files of DCS Theatre Control that can be dropped into the admin channel (config.jsonc goes through /dcsatc set).
# name in the DCS Theatre Control folder -> (what it is, DCS Theatre Control reads it again by itself)
UPLOADS = {
    'charts.jsonc': (("airfield", "airfields"), False),   # read when DCS Theatre Control starts / the mission loads
    'frequencies.jsonc': (("entry", "entries"), True),    # DCS Theatre Control applies it a few seconds after it changes
    'flightplans.jsonc': (("flight plan", "flight plans"), None),   # read again at the next clearance request (0.96)
}
FLIGHTPLAN_KEYS = ('callsigns', 'flightplans')


def _entries(name: str, data: dict) -> dict:
    """The entries of a dropped file that the diff and the removal check count: airfields, or the flight plans."""
    if name == 'flightplans.jsonc':
        plans = next((v for k, v in data.items() if k.lower() == 'flightplans'), {})
        return plans if isinstance(plans, dict) else {}
    return data


def _check_flightplans(data: dict) -> str | None:
    """What DCS Theatre Control would ignore in a flightplans.jsonc (FlightPlans.Load); None = fine."""
    unknown = [k for k in data if k.lower() not in FLIGHTPLAN_KEYS]
    if unknown:
        return f"unknown key {_names(unknown)} (only callsigns and flightplans)"
    plans = _entries('flightplans.jsonc', data)
    if not plans:
        return "no \"flightplans\": { ... } with at least one flight plan"
    for k, v in plans.items():
        if not isinstance(v, dict) or not str(v.get('route', '')).strip():
            return f"flight plan \"{k}\" has no \"route\""
        if str(v.get('rules', '')).upper() not in ('', 'IFR', 'VFR'):
            return f"flight plan \"{k}\": rules must be IFR or VFR"
    cs = next((v for k, v in data.items() if k.lower() == 'callsigns'), {})
    if not isinstance(cs, dict):
        return "\"callsigns\" must be { \"CALLSIGN\": \"PLAN NAME\", ... }"
    names = {n.lower() for n in plans}
    missing = [f"{k} -> {v}" for k, v in cs.items() if not isinstance(v, str) or v.lower() not in names]
    if missing:
        return f"callsigns point at flight plans that aren't in the file: {_names(missing)}"
    return None


def _upload_name(filename: str) -> str | None:
    """charts.jsonc / charts.json / Charts (1).jsonc ... -> the file name in the DCS Theatre Control folder."""
    base = os.path.basename(filename).lower()
    stem, ext = os.path.splitext(base)
    if ext not in ('.jsonc', '.json'):
        return None
    stem = stem.split(' (')[0].strip()   # "charts (1)" from a browser download
    name = stem + '.jsonc'
    return name if name in UPLOADS else None


def _diff(old: dict, new: dict) -> tuple[list[str], list[str], list[str]]:
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    changed = [k for k in new if k in old and new[k] != old[k]]
    return added, removed, changed


def _names(items: list[str], limit: int = 8) -> str:
    return ', '.join(items[:limit]) + (f" and {len(items) - limit} more" if len(items) > limit else "")

# ---- MissionScripting.lua ----------------------------------------------------------------------------------------------
# DCS's Scripts\MissionScripting.lua locks the mission scripting environment down ("sanitizes" it). Each part can be
# opened ("desanitized", the line commented out) or locked again. Stock DCS has, inside one do ... end block:
#   sanitizeModule('os')  sanitizeModule('io')  sanitizeModule('lfs')  _G['require'] = nil  _G['loadlib'] = nil
#   _G['package'] = nil
# DCSServerBot opens io, lfs, require and package itself; DCS Retribution also needs os.
SANITIZE_PARTS = {
    'os': ("os library (time, date, environment)", [r"sanitizeModule\(\s*['\"]os['\"]\s*\)"]),
    'io': ("io library (read and write files)", [r"sanitizeModule\(\s*['\"]io['\"]\s*\)"]),
    'lfs': ("lfs library (folders, file times)", [r"sanitizeModule\(\s*['\"]lfs['\"]\s*\)"]),
    'require': ("require and package (load Lua modules)",
                [r"_G\s*\[\s*['\"]require['\"]\s*\]\s*=\s*nil", r"_G\s*\[\s*['\"]package['\"]\s*\]\s*=\s*nil",
                 r"^\s*require\s*=\s*nil"]),
    'loadlib': ("loadlib (load DLLs)", [r"_G\s*\[\s*['\"]loadlib['\"]\s*\]\s*=\s*nil"]),
}
# DCSServerBot itself needs these open and opens them again whenever it starts DCS (core/utils/dcs.py desanitize).
BOT_NEEDS = ('io', 'lfs', 'require')


def _ms_parts(text: str) -> dict[str, str]:
    """Each part: 'locked' (an active line), 'open' (only commented lines) or 'missing' (no line at all)."""
    import re
    state = {}
    for part, (_, pats) in SANITIZE_PARTS.items():
        active = commented = False
        for line in text.splitlines():
            body = line.strip()
            is_comment = body.startswith('--')
            body = body.lstrip('-').strip() if is_comment else body
            if any(re.search(p, body) for p in pats):
                if is_comment:
                    commented = True
                else:
                    active = True
        state[part] = 'locked' if active else 'open' if commented else 'missing'
    return state


def _ms_switch(text: str, part: str, lock: bool) -> tuple[str, int]:
    """Comment out (open) or uncomment (lock) the lines of one part. Returns the new text and how many lines changed."""
    import re
    pats = SANITIZE_PARTS[part][1]
    lines = text.splitlines(keepends=True)
    changed = 0
    for i, line in enumerate(lines):
        m = re.match(r'^(\s*)(--+\s*)?(.*?)(\r?\n)?$', line, re.S)
        indent, dashes, body, nl = m.group(1), m.group(2), m.group(3), m.group(4) or ''
        if not any(re.search(p, body) for p in pats):
            continue
        if lock and dashes:
            lines[i] = f"{indent}{body}{nl}"
            changed += 1
        elif not lock and not dashes:
            lines[i] = f"{indent}--{body}{nl}"
            changed += 1
    return ''.join(lines), changed


def _ms_extra(text: str) -> list[str]:
    """Active lines that aren't stock DCS: dofile/loadfile/require lines other tools added (Theatre Control, LotAtc, ...)."""
    import re
    out = []
    for line in text.splitlines():
        body = line.strip()
        if body.startswith('--'):
            continue
        if re.search(r'\b(dofile|loadfile|require)\s*\(|\bpcall\s*\(\s*dofile', body) and 'sanitizeModule' not in body \
                and 'ScriptingSystem.lua' not in body:
            out.append(body[:140])
    return out



def _log_lines_since(path: str, offset: int, words: tuple[str, ...]) -> list[str]:
    """Lines DCS Theatre Control wrote to atc-log.txt after *offset* that mention one of *words*."""
    try:
        with open(path, 'rb') as f:
            if os.path.getsize(path) < offset:
                offset = 0   # log was rotated
            f.seek(offset)
            text = f.read().decode('utf-8', errors='replace')
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if any(w in line for w in words)]


# DCS Theatre Control's modules (Program.Modules, 0.95): id -> label. modules.txt next to the exe lists the ones that
# are on ("atc,awacs,...,m2,m3,m4,m5"), the mission script reads the same list from
# Scripts\\DcsTheatreControl\\DcsTheatreControlModules.txt for the F10 menu. No file = everything on.
MODULES = {
    'atc': "Air traffic control", 'range': "Range", 'awacs': "AWACS", 'tanker': "Tanker", 'carrier': "Carrier",
    'ai': "AI radio", 'crew': "Ground crew", 'jtac': "JTAC / FAC(A)", 'center': "Center (en-route control)",
    'gci': "GCI / ground radar", 'csar': "CSAR (rescue)", 'checkride': "Checkride / instructor",
    'wingman': "Wingman voice orders", 'mission': "Mission scripts", 'ocs': "Tasking (OCS)",
}
MODULE_MARKERS = ('m2', 'm3', 'm4', 'm5')     # written by the installer and the settings window, see LoadModules


def _modules_on(text: str | None) -> set[str]:
    """Modules that are on for the content of modules.txt (None = file missing = all on), as DCS Theatre Control reads it."""
    if text is None:
        return set(MODULES)
    mods = {m for m in text.lower().replace('\r', ' ').replace('\n', ' ').replace(',', ' ').split()}
    if 'm4' not in mods:
        mods |= {'gci', 'csar', 'checkride', 'wingman', 'mission'}
    if 'm5' not in mods:
        mods.add('ocs')
    return mods & set(MODULES)


class DCSATC(Plugin[DCSATCEventListener]):
    """/dcsatc for DCS Theatre Control, /skyeye for DCSServerBot's SkyEye extension."""

    dcsatc = Group(name="dcsatc", description="Manage DCS Theatre Control on the server")

    def __init__(self, bot: DCSServerBot, eventlistener=None):
        super().__init__(bot, eventlistener)
        self.busy = asyncio.Lock()

    # ---- where things are -------------------------------------------------------------------------------------------

    @staticmethod
    def app_dir() -> str | None:
        d = _reg(UNINSTALL_KEY, 'Inno Setup: App Path') or _reg(UNINSTALL_KEY, 'InstallLocation')
        return d.rstrip('\\') if d and _exe(d) else None

    @staticmethod
    def installed_version() -> str | None:
        return _reg(UNINSTALL_KEY, 'DisplayVersion') if DCSATC.app_dir() else None

    @staticmethod
    def off_files(server: Server) -> list[str]:
        """The hook's off switch: new name since 0.93.0, old one for an older hook. The one in use comes first."""
        scripts = os.path.join(server.instance.home, 'Scripts')
        new = os.path.join(scripts, 'DcsTheatreControl', 'DcsTheatreControlOff.txt')
        old = os.path.join(scripts, 'DcsAtc', 'DcsAtcOff.txt')
        if os.path.exists(os.path.join(scripts, 'Hooks', 'DcsAtcHook.lua')) and \
                not os.path.exists(os.path.join(scripts, 'Hooks', 'DcsTheatreControlHook.lua')):
            return [old, new]
        return [new, old]

    def is_off(self, server: Server) -> bool:
        return any(os.path.exists(f) for f in self.off_files(server))

    @staticmethod
    def backup_dir(_app: str | None = None) -> str:
        # one fixed place, so a reinstall finds it even if the setup picks another app folder
        return os.path.join(os.path.expanduser('~'), 'Saved Games', 'DCS-ATC-DCSServerBot-backup')

    # ---- GitHub -----------------------------------------------------------------------------------------------------

    async def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
            headers={"User-Agent": "DCSServerBot-DCS-ATC"})

    async def latest_release(self, version: str | None = None) -> dict:
        """Newest release (betas included), or the one with that version."""
        releases = None
        async with await self._session() as s:
            for api in REPO_APIS:   # the repo is renamed some time after 0.93.0: new name first, old one on 404
                async with s.get(api, params={"per_page": 20}, proxy=self.node.proxy,
                                 proxy_auth=self.node.proxy_auth) as r:
                    if r.status == 404:
                        continue
                    r.raise_for_status()
                    releases = [x for x in await r.json() if not x.get('draft')]
                    break
        if releases is None:
            raise ValueError("The release repository was not found on GitHub.")
        if version:
            releases = [x for x in releases if x['tag_name'].lstrip('v') == version.lstrip('v')]
            if not releases:
                raise ValueError(f"There is no release {version}.")
        if not releases:
            raise ValueError("No release found.")
        return max(releases, key=lambda x: _num(x['tag_name']))

    @staticmethod
    def _asset(release: dict, *names: str) -> dict | None:
        """The first of these names the release has (new name before the old one)."""
        for name in names:
            for a in release.get('assets', []):
                if a['name'] == name and a['browser_download_url'].startswith(ASSET_PREFIXES):
                    return a
        return None

    async def _download(self, asset: dict, target: str):
        async with await self._session() as s:
            async with s.get(asset['browser_download_url'], raise_for_status=True, proxy=self.node.proxy,
                             proxy_auth=self.node.proxy_auth, timeout=aiohttp.ClientTimeout(total=3600)) as r:
                h = hashlib.sha256()
                with open(target, 'wb') as f:
                    async for chunk in r.content.iter_chunked(1 << 20):
                        f.write(chunk)
                        h.update(chunk)
        if os.path.getsize(target) != asset['size']:
            raise IOError(f"{asset['name']}: download incomplete")
        digest = (asset.get('digest') or '').lower()
        if digest.startswith('sha256:') and h.hexdigest() != digest[7:]:
            raise IOError(f"{asset['name']}: checksum does not match")

    async def _small_is_enough(self, release: dict, app: str | None) -> bool:
        """Like DCS Theatre Control's own updater: the small update only if every big file of this release is already here."""
        manifest = self._asset(release, MANIFEST)
        if not app or not manifest or not self._asset(release, *SMALL_ZIPS):
            return False
        try:
            async with await self._session() as s:
                async with s.get(manifest['browser_download_url'], raise_for_status=True, proxy=self.node.proxy,
                                 proxy_auth=self.node.proxy_auth) as r:
                    data = json.loads((await r.read()).decode('utf-8-sig'))
            if data.get('version') != release['tag_name'].lstrip('v') or not data.get('files'):
                return False

            def have_all() -> bool:
                for f in data['files']:
                    p = os.path.join(app, f['path'])
                    if not os.path.exists(p) or os.path.getsize(p) != f['size'] or _sha256(p) != f['sha256'].lower():
                        return False
                return True

            return await asyncio.to_thread(have_all)
        except Exception as ex:
            self.log.warning(f"DCS Theatre Control: manifest not usable, taking the full setup: {ex}")
            return False

    # ---- your own files ---------------------------------------------------------------------------------------------

    def save_own_files(self, app: str) -> str:
        bak = self.backup_dir(app)
        os.makedirs(bak, exist_ok=True)
        for name in KEEP:
            src = os.path.join(app, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(bak, name), dirs_exist_ok=True)
            elif os.path.isfile(src):
                shutil.copy2(src, os.path.join(bak, name))
        return bak

    def restore_own_files(self, app: str):
        bak = self.backup_dir(app)
        if not os.path.isdir(bak):
            return
        for name in KEEP:
            src = os.path.join(bak, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(app, name), dirs_exist_ok=True)
            elif os.path.isfile(src):
                shutil.copy2(src, os.path.join(app, name))

    # ---- install / update / uninstall -------------------------------------------------------------------------------

    async def _install(self, server: Server, release: dict, status) -> str:
        app = self.app_dir()
        if app:
            self.save_own_files(app)
        # the setup preselects these in its folder dialogs (we press OK there): this server's Saved Games and DCS
        for key in APP_KEYS:   # the setup reads the new key, the old one before 0.93.0
            _reg_set(key, 'ServerSavedGames', server.instance.home)
            _reg_set(key, 'ServerDcs', self.node.installation)
        small = await self._small_is_enough(release, app)
        asset = self._asset(release, *(SMALL_ZIPS if small else FULL_ZIPS))
        if not asset:
            raise ValueError(f"Release {release['tag_name']} has no {FULL_ZIPS[0]}.")
        tmp = os.path.join(os.environ.get('TEMP', os.path.expanduser('~')), 'DcsAtc-DCSServerBot')
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        zip_path = os.path.join(tmp, asset['name'])
        await status(f"Downloading {asset['name']} ({asset['size'] // (1 << 20)} MB) ...")
        await self._download(asset, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            setups = [n for n in z.namelist() if n.lower().endswith('-setup.exe') and '/' not in n]
            if not setups:
                raise ValueError(f"{asset['name']} has no setup in it.")
            want = asset['name'][:-4] + '-Setup.exe'
            setup_name = want if want in setups else setups[0]
            z.extract(setup_name, tmp)
        os.remove(zip_path)
        await status(f"Installing DCS Theatre Control {release['tag_name'].lstrip('v')} ...")
        await asyncio.to_thread(_kill_app)
        args = [os.path.join(tmp, setup_name), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/LANG=en',
                '/LOG=' + os.path.join(tmp, 'setup.log')]
        if not app:
            args.append('/TASKS=server')
        code = await asyncio.to_thread(_run, args)
        if code != 0:
            raise RuntimeError(f"The setup ended with code {code}, see {os.path.join(tmp, 'setup.log')}")
        app = self.app_dir()
        if not app:
            raise RuntimeError(f"The setup finished, but DCS Theatre Control is not there. See {os.path.join(tmp, 'setup.log')}")
        self.restore_own_files(app)
        shutil.rmtree(tmp, ignore_errors=True)
        return release['tag_name'].lstrip('v')

    async def _uninstall(self) -> None:
        app = self.app_dir()
        uninstaller = (_reg(UNINSTALL_KEY, 'UninstallString') or '').strip('"')
        if not app or not os.path.exists(uninstaller):
            raise ValueError("DCS Theatre Control is not installed.")
        self.save_own_files(app)
        await asyncio.to_thread(_kill_app)
        code = await asyncio.to_thread(_run, [uninstaller, '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'])
        if code != 0:
            raise RuntimeError(f"The uninstaller ended with code {code}.")

    # ---- commands ---------------------------------------------------------------------------------------------------

    async def _work(self, interaction: discord.Interaction, start: str, job) -> None:
        ephemeral = utils.get_ephemeral(interaction)
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(start, ephemeral=ephemeral)
        msg = await interaction.original_response()
        if self.busy.locked():
            await msg.edit(content="DCS Theatre Control: another install, update or uninstall is still running.")
            return

        async def status(text: str):
            await msg.edit(content=text)

        async with self.busy:
            try:
                await msg.edit(content=await job(status))
            except Exception as ex:
                self.log.exception("DCS Theatre Control")
                await msg.edit(content=f"DCS Theatre Control: {ex}")

    @dcsatc.command(name="status", description="DCS Theatre Control version, newest release and whether it is on")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def status_cmd(self, interaction: discord.Interaction,
                     server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)
        version = self.installed_version()
        try:
            latest = (await self.latest_release())['tag_name'].lstrip('v')
        except Exception as ex:
            latest = f"unknown ({ex})"
        embed = discord.Embed(title=f"DCS Theatre Control on {server.name}", color=discord.Color.blue())
        embed.add_field(name="Installed", value=version or "not installed")
        embed.add_field(name="Newest release", value=latest)
        if version:
            embed.add_field(name="Switched", value="off" if self.is_off(server) else "on")
            embed.add_field(name="Running now", value="yes" if _app_running() else "no")
            embed.add_field(name="Folder", value=self.app_dir(), inline=False)
            if _num(latest) and _num(latest) > _num(version):
                embed.set_footer(text="Update with /dcsatc update")
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @dcsatc.command(name="on", description="Start DCS Theatre Control with every mission again")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def switch_on(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        if not self.installed_version():
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message("DCS Theatre Control is not installed, use /dcsatc install.", ephemeral=ephemeral)
            return
        for off in self.off_files(server):
            if os.path.exists(off):
                os.remove(off)
        text = "DCS Theatre Control is on. It starts with every mission."
        if server.status in [Status.RUNNING, Status.PAUSED] and not _app_running():
            await asyncio.to_thread(_start_app, self.app_dir())
            await asyncio.sleep(10)
            text += " Started it in the current mission." if _app_running() \
                else " It didn't start in the current mission: /mission restart starts it."
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(text, ephemeral=ephemeral)

    @dcsatc.command(name="off", description="Stop DCS Theatre Control now and don't start it with missions")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def switch_off(self, interaction: discord.Interaction,
                         server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        if not self.installed_version():
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message("DCS Theatre Control is not installed.", ephemeral=ephemeral)
            return
        off = self.off_files(server)[0]
        os.makedirs(os.path.dirname(off), exist_ok=True)
        with open(off, 'w', encoding='utf-8') as f:
            f.write('off (DCSServerBot)\n')
        stopped = await asyncio.to_thread(_kill_app)
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            "DCS Theatre Control is off" + (" and stopped." if stopped else ".") + " /dcsatc on switches it back on.",
            ephemeral=ephemeral)

    def _config_path(self) -> str:
        app = self.app_dir()
        if not app:
            raise ValueError("DCS Theatre Control is not installed.")
        return os.path.join(app, 'config.jsonc')

    async def _restart_app(self, server: Server) -> str:
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            return "It loads the change with the next mission."
        if self.is_off(server):
            return "DCS Theatre Control is switched off; the change applies when you switch it on."
        await asyncio.to_thread(_kill_app)
        await asyncio.to_thread(_start_app, self.app_dir())
        await asyncio.sleep(10)
        return "DCS Theatre Control restarted with it." if _app_running() \
            else "DCS Theatre Control didn't start again: /mission restart starts it."

    @dcsatc.command(name="config", description="Show DCS Theatre Control's settings (or one of them)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(setting=setting_autocomplete)
    async def settings_cmd(self, interaction: discord.Interaction,
                           server: app_commands.Transform[Server, utils.ServerTransformer],
                           setting: str | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        try:
            with open(self._config_path(), encoding='utf-8-sig') as f:
                data = jsonc.loads(f.read())
        except Exception as ex:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(f"DCS Theatre Control settings: {ex}", ephemeral=ephemeral)
            return
        if setting:
            top, _, sub = setting.partition('.')
            if not sub and top not in data and top in HELP:
                # not in config.jsonc: DCS Theatre Control uses its default
                value = DEFAULTS.get(top)
                shown = f"`{_show(value, setting)}` (default, not in config.jsonc)" if value is not None \
                    else "not set (default)"
                extra = ""
            elif top not in data or (sub and (not isinstance(data[top], dict) or sub not in data[top])):
                # noinspection PyUnresolvedReferences
                await interaction.response.send_message(f"There is no setting {setting}.", ephemeral=ephemeral)
                return
            else:
                value = data[top][sub] if sub else data[top]
                shown = f"`{_show(value, setting)}`"
                extra = ""
            if not sub and top in CHOICES:
                extra += f"\nValues: {', '.join(CHOICES[top])}"
            if not sub and top in RANGES:
                extra += f"\nRange: {RANGES[top][0]} to {RANGES[top][1]}"
            text = f"**{setting}** = {shown}\n{HELP.get(top, '')}{extra}\nChange it with /dcsatc set."
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(text[:1990], ephemeral=ephemeral)
            return
        lines = [f"{k} = {_show(v, k)}" for k, v in data.items()]
        chunks, cur = [], ""
        for line in lines:
            line = line if len(line) < 300 else line[:297] + "..."
            if len(cur) + len(line) > 1850:
                chunks.append(cur)
                cur = ""
            cur += line + "\n"
        chunks.append(cur)
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(f"**DCS Theatre Control settings on {server.name}** (details: /dcsatc config "
                                                f"setting:<name>)\n```\n{chunks[0]}```", ephemeral=ephemeral)
        for chunk in chunks[1:]:
            await interaction.followup.send(f"```\n{chunk}```", ephemeral=ephemeral)

    @dcsatc.command(name="set", description="Change a DCS Theatre Control setting (DCS Theatre Control restarts to load it)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.autocomplete(setting=setting_autocomplete)
    @app_commands.describe(value="New value: true/false, a number, text, or JSON like [300, 2700]",
                           restart="Restart DCS Theatre Control now so it uses the change (default yes)")
    async def set_cmd(self, interaction: discord.Interaction,
                      server: app_commands.Transform[Server, utils.ServerTransformer],
                      setting: str, value: str, restart: bool = True):
        async def job(status) -> str:
            top, _, sub = setting.partition('.')
            if top in SECRET:
                return f"{top} is a secret: set it on the server, not in Discord."
            path = self._config_path()
            with open(path, encoding='utf-8-sig') as f:
                text = f.read()
            data = jsonc.loads(text)
            missing = not sub and top not in data
            if missing and top not in HELP:
                return f"There is no setting {setting}. Pick one from the list."
            if sub and (top not in data or not isinstance(data[top], dict) or sub not in data[top]):
                return f"There is no setting {setting}. Pick one from the list."
            # the file's value, or DCS Theatre Control's default for a setting the file doesn't list yet
            old = DEFAULTS.get(top) if missing else (data[top][sub] if sub else data[top])
            try:
                new = json.loads(value)
            except ValueError:
                new = value
            if old is None:
                pass   # list/dict setting the file doesn't have: taken as given
            elif isinstance(old, str) and not isinstance(new, str):
                new = value
            elif isinstance(old, bool) and not isinstance(new, bool):
                return f"{setting} is true or false, not {value}."
            elif isinstance(old, (int, float)) and not isinstance(old, bool) and \
                    (isinstance(new, bool) or not isinstance(new, (int, float))):
                return f"{setting} is a number, not {value}."
            elif isinstance(old, (dict, list)) and type(new) is not type(old):
                return f"{setting} needs JSON like {json.dumps(old)[:80]}."
            if isinstance(old, int) and not isinstance(old, bool) and isinstance(new, float):
                if not new.is_integer():
                    return f"{setting} is a whole number, not {value}."
                new = int(new)
            if not sub and top in CHOICES and isinstance(new, str):
                new = CHOICE_ALIASES.get(top, {}).get(new.lower(), new)
                match = next((c for c in CHOICES[top] if c.lower() == new.lower()), None)
                if match is None:
                    names = {v: k for k, v in CHOICE_ALIASES.get(top, {}).items()}
                    return f"{setting} is one of: {', '.join(c + (f' ({names[c]})' if c in names else '') for c in CHOICES[top])}."
                new = match
            if not sub and top in RANGES and isinstance(new, (int, float)) and not isinstance(new, bool):
                lo, hi = RANGES[top]
                if not lo <= new <= hi:
                    return f"{setting} goes from {lo} to {hi}."
            if missing:
                shutil.copy2(path, path + '.dcssb-bak')
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(jsonc.add_value(text, top, new))
                msg = f"{setting} added: {_show(new, setting)} (was the default {_show(old, setting)})." \
                    if old is not None else f"{setting} added: {_show(new, setting)}."
                return msg + " " + (await self._restart_app(server) if restart else
                                    "DCS Theatre Control uses it after its next start (/dcsatc restart).")
            if new == old:
                return f"{setting} is already {_show(old, setting)}."
            path_key = (top, sub) if sub else (top,)
            new_text = jsonc.set_value(text, path_key, new)
            shutil.copy2(path, path + '.dcssb-bak')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(new_text)
            msg = f"{setting}: {_show(old, setting)} -> {_show(new, setting)}."
            if restart:
                msg += " " + await self._restart_app(server)
            else:
                msg += " DCS Theatre Control uses it after its next start (/dcsatc restart)."
            return msg
        await self._work(interaction, f"Changing {setting} ...", job)

    @dcsatc.command(name="restart", description="Restart DCS Theatre Control in the running mission")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def restart_cmd(self, interaction: discord.Interaction,
                          server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            if not self.installed_version():
                return "DCS Theatre Control is not installed."
            if server.status not in [Status.RUNNING, Status.PAUSED]:
                return "No mission is running; DCS Theatre Control starts with the next one."
            return await self._restart_app(server)
        await self._work(interaction, "Restarting DCS Theatre Control ...", job)

    @dcsatc.command(name="update", description="Update DCS Theatre Control to the newest release (or the version you give)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def update_cmd(self, interaction: discord.Interaction,
                     server: app_commands.Transform[Server, utils.ServerTransformer], version: str | None = None):
        async def job(status) -> str:
            installed = self.installed_version()
            if not installed:
                return "DCS Theatre Control is not installed, use /dcsatc install."
            release = await self.latest_release(version)
            if release['tag_name'].lstrip('v') == installed:
                return f"DCS Theatre Control {installed} is already installed."
            new = await self._install(server, release, status)
            return (f"DCS Theatre Control updated from {installed} to {new}. Your config, charts, frequencies and flight plans were kept. "
                    f"Restart the server (/server restart) to load the new version.")
        await self._work(interaction, "Checking for a DCS Theatre Control update ...", job)

    @dcsatc.command(name="install", description="Install DCS Theatre Control (newest release, or the version you give)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def install_cmd(self, interaction: discord.Interaction,
                      server: app_commands.Transform[Server, utils.ServerTransformer], version: str | None = None):
        async def job(status) -> str:
            if self.installed_version():
                return f"DCS Theatre Control {self.installed_version()} is already installed. Use /dcsatc update."
            new = await self._install(server, await self.latest_release(version), status)
            kept = " Your saved config, charts, frequencies and flight plans were put back." \
                if os.path.isdir(self.backup_dir()) else ""
            return f"DCS Theatre Control {new} installed.{kept} Restart the server (/server restart) to start it with missions."
        await self._work(interaction, "Installing DCS Theatre Control ...", job)

    @dcsatc.command(name="uninstall", description="Uninstall DCS Theatre Control (your config, charts and frequencies are kept for a reinstall)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def uninstall_cmd(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            app = self.app_dir()
            await self._uninstall()
            return (f"DCS Theatre Control uninstalled. Your config, charts and frequencies are saved in "
                    f"{self.backup_dir(app)} and come back with /dcsatc install. "
                    f"Restart the server (/server restart) so DCS drops the hook.")
        await self._work(interaction, "Uninstalling DCS Theatre Control ...", job)

    @staticmethod
    def _twin(path: str) -> str:
        """The other copy DCSServerBot keeps of a mission: Missions\\x.miz <-> Missions\\.dcssb\\x.miz."""
        folder, name = os.path.split(path)
        if name.endswith('.orig'):
            name = name[:-5]
        if os.path.basename(folder).lower() == '.dcssb':
            return os.path.join(os.path.dirname(folder), name)
        return os.path.join(folder, '.dcssb', name)

    async def _apply_realweather(self, server: Server, filename: str, override: dict, use_orig: bool) -> str:
        """Run DCS Real Weather on the mission with OUR settings, airport included. The extension's own
        apply_realweather only runs when config.toml (or the file name) names an airport, and an airport in
        config.toml would also rewrite every mission on every load."""
        import tempfile
        try:
            import tomllib as toml
        except ImportError:
            import tomli as toml
        ext = server.extensions.get('RealWeather')
        if not ext:
            raise ValueError("RealWeather extension not loaded")
        src = utils.get_orig_file(filename) if use_orig else filename
        if not src or not os.path.exists(src):
            src = filename
        with open(ext.config_path, mode='rb') as f:
            cfg = toml.load(f)
        cfg = utils.deep_merge(cfg, override)
        cfg['options']['weather'].pop('icao-list', None)
        fd, tmpname = tempfile.mkstemp()
        os.close(fd)
        mission = cfg.setdefault('realweather', {}).setdefault('mission', {})
        mission['input'] = src
        mission['output'] = tmpname
        ext.locals = cfg
        # DCS has the running mission file open, so the result goes to its twin (Missions\\x.miz <->
        # Missions\\.dcssb\\x.miz), which DCS then loads.
        target = self._twin(filename)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        new_filename, _ = await ext.run_realweather(target, tmpname)
        return new_filename

    # ---- Real weather (replaces DCSServerBot's /realweather and -realweather) ----------------------------------------

    async def change_weather(self, server: Server, icao: str, parts: dict[str, bool], time: str,
                             use_orig: bool) -> tuple[str, str, str]:
        """Real weather from icao into the copy of the mission DCS isn't running. Returns (old file, new file, text)."""
        seconds = None if time in ("mission", "real") else _parse_time(time)
        config = {"options": {
            "weather": {"enable": True, "icao": icao, **{k: {"enable": v} for k, v in parts.items()}},
            "time": {"enable": time == "real"},
            "date": {"enable": False}
        }}
        filename = await server.get_current_mission_file()
        new_filename = await self._apply_realweather(server, filename, config, use_orig)
        if seconds is not None:
            def set_time():
                miz = MizFile(new_filename)
                miz.start_time = seconds
                miz.save()
            await asyncio.to_thread(set_time)
        if new_filename != filename:
            await server.replaceMission(int(server.settings['listStartIndex']), new_filename)
        off = [k for k, v in parts.items() if not v]
        text = f"Weather from {icao}" + (f" (not {', '.join(off)})" if off else "")
        text += {"mission": ", mission time kept", "real": ", real time now"}.get(time, f", time {time}")
        return filename, new_filename, text + ", date kept."

    async def reload_with(self, server: Server, new_filename: str, was: Status) -> None:
        if was in [Status.RUNNING, Status.PAUSED]:
            await server.loadMission(new_filename, modify_mission=False, use_orig=False)
            if server.status == Status.STOPPED:
                await server.start()

    @command(name="realweather", description="Real weather from an airport; pick the parts and the time (date stays)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.rename(idx="airport")
    @app_commands.describe(idx="Airport whose current weather to use",
                           time="mission = keep, real = real time now, or a time like 06:30 (local)",
                           coalition="Only list this side's airports",
                           use_orig="Start from your original mission (recommended)",
                           wind="Change wind (default yes)", clouds="Change clouds (default yes)",
                           fog="Change fog (default yes)", dust="Change dust (default yes)",
                           temperature="Change temperature (default yes)", pressure="Change pressure (default yes)")
    @app_commands.autocomplete(idx=utils.airbase_autocomplete, time=time_autocomplete)
    async def weather(self, interaction: discord.Interaction,
                      server: app_commands.Transform[Server, utils.ServerTransformer(
                          status=[Status.RUNNING, Status.PAUSED, Status.STOPPED])],
                      idx: int, time: str = "mission", coalition: Coalition | None = None,
                      wind: bool = True, clouds: bool = True, fog: bool = True, dust: bool = True,
                      temperature: bool = True, pressure: bool = True, use_orig: bool = True):
        ephemeral = utils.get_ephemeral(interaction)
        if time not in ("mission", "real") and _parse_time(time) is None:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(
                f"\"{time}\" isn't a time. Use mission, real, or a time like 06:30.", ephemeral=ephemeral)
            return
        if not server.current_mission or idx >= len(server.current_mission.airbases):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message("Pick the airport from the list.", ephemeral=ephemeral)
            return
        airbase = server.current_mission.airbases[idx]
        if not airbase.get('code'):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(f"{airbase.get('name')} has no ICAO code, pick another airport.",
                                                    ephemeral=ephemeral)
            return
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)
        status = server.status
        later = False
        if status in [Status.RUNNING, Status.PAUSED] and server.is_populated():
            answer = await utils.populated_question(
                interaction, "Changing the weather reloads the mission.", ephemeral=ephemeral)
            if answer not in ('yes', 'later'):
                await interaction.followup.send("Weather not changed.", ephemeral=ephemeral)
                return
            later = answer == 'later'
        msg = await interaction.followup.send("Changing the weather ...", ephemeral=ephemeral, wait=True)
        stopped = False
        try:
            if not later and status in [Status.RUNNING, Status.PAUSED] and \
                    not server.locals.get('mission_rewrite', True):
                await server.stop()
                stopped = True
            parts = dict(wind=wind, clouds=clouds, fog=fog, dust=dust, temperature=temperature, pressure=pressure)
            _, new_filename, text = await self.change_weather(server, airbase['code'], parts, time, use_orig)
            text = text.replace(f"from {airbase['code']}", f"from {airbase['name']} ({airbase['code']})", 1)
            if later:
                server.on_empty = {"method": "load", "mission_file": new_filename, "user": interaction.user}
                text += " The mission reloads with it when the server is empty."
            elif status in [Status.RUNNING, Status.PAUSED]:
                await self.reload_with(server, new_filename, status)
                text += " Mission reloaded."
            await self.bot.audit("changed weather", server=server, user=interaction.user)
            await msg.edit(content=text)
        except ValueError:
            await msg.edit(content="The RealWeather extension isn't loaded on this server.")
        except Exception as ex:
            self.log.exception("realweather")
            await msg.edit(content=f"Couldn't change the weather: {ex}")
        finally:
            if stopped and server.status == Status.STOPPED:
                await server.start()

    # ---- SkyEye (DCSServerBot's own SkyEye extension) ---------------------------------------------------------------

    skyeye = Group(name="skyeye", description="Manage SkyEye on the server")

    @staticmethod
    def _skyeye_configured(server: Server) -> bool:
        return 'SkyEye' in (server.instance.locals.get('extensions') or {})

    async def _skyeye(self, interaction: discord.Interaction, server: Server, start: str, job) -> None:
        if not self._skyeye_configured(server):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(f"SkyEye is not set up for {server.name} in nodes.yaml.",
                                                    ephemeral=utils.get_ephemeral(interaction))
            return
        await self._work(interaction, start, job)

    @skyeye.command(name="status", description="SkyEye version, newest release, on/off and running")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def skyeye_status(self, interaction: discord.Interaction,
                            server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            ext = server.extensions.get('SkyEye')
            enabled = (server.instance.locals['extensions']['SkyEye'] or {}).get('enabled', True)
            if not ext:
                return f"SkyEye is switched {'on' if enabled else 'off'} but not loaded (the server isn't running)."
            version = ext.version
            latest = await server.run_on_extension('SkyEye', 'get_latest_version')
            running = await server.run_on_extension('SkyEye', 'is_running')
            lines = [f"**SkyEye on {server.name}**",
                     f"Installed: {version or 'unknown'}  |  Newest: {latest or 'unknown'}",
                     f"Switched: {'on' if enabled else 'off'}  |  Running now: {'yes' if running else 'no'}"]
            for cfg in getattr(ext, 'configs', []):
                lines.append(f"{cfg.get('coalition', 'blue')}: {cfg.get('callsign', '?')} on "
                             f"{cfg.get('srs-frequencies', '?')}")
            if latest and version and _num(latest) > _num(version):
                lines.append("Update with /skyeye update")
            return "\n".join(lines)
        await self._skyeye(interaction, server, "Checking SkyEye ...", job)

    @staticmethod
    def _skyeye_exe(server: Server) -> str | None:
        ext = server.extensions.get('SkyEye')
        cfg = (ext.config if ext else None) or ((server.node.locals.get('extensions') or {}).get('SkyEye') or {})
        inst = cfg.get('installation')
        return os.path.normcase(os.path.join(os.path.expandvars(inst), 'skyeye.exe')) if inst else None

    def _skyeye_strays(self, server: Server) -> list[psutil.Process]:
        """skyeye.exe processes from this install that the extension does not own (started by hand, or left
        over after the extension was unloaded). They lock skyeye.exe, so an install/update fails with
        'Access is denied', and the extension never starts its own copy."""
        exe = self._skyeye_exe(server)
        if not exe:
            return []
        ext = server.extensions.get('SkyEye')
        owned = {p.pid for p in getattr(ext, 'processes', [])} if ext else set()
        strays = []
        for proc in psutil.process_iter(['pid', 'exe']):
            try:
                if proc.info['exe'] and os.path.normcase(proc.info['exe']) == exe and proc.pid not in owned:
                    strays.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return strays

    async def _skyeye_start(self, server: Server, status, reload: bool = False) -> str:
        """Stop any SkyEye on this install, then start it through DCSServerBot's extension (with the
        extension's own config, Saved Games\\<instance>\\Config\\SkyEye.yaml). No download: the extension's
        enable() reinstalls every time, which fails while any skyeye.exe is running."""
        for proc in self._skyeye_strays(server):
            await status("Stopping a SkyEye the bot wasn't managing ...")
            with _Quiet():
                proc.terminate()
                await asyncio.to_thread(proc.wait, 10)
        ext = server.extensions.get('SkyEye')
        if ext and reload:
            # settings changed in nodes.yaml: the extension builds its SkyEye configs once, so start from a new one
            if ext.is_running():
                await asyncio.to_thread(ext.shutdown)
                await asyncio.sleep(2)
            server.extensions.pop('SkyEye', None)
            ext = None
        if not ext:
            load = getattr(server, 'load_extension', None)
            if not load:
                return "SkyEye isn't loaded and this node can't load it from here. Use /skyeye on on the server's node."
            ext = load('SkyEye')
            server.extensions['SkyEye'] = ext
        if not ext.config.get('enabled', True):
            ext.config['enabled'] = True
            await server.config_extension('SkyEye', {"Instance": {"enabled": True}})
        if ext.is_running():
            await asyncio.to_thread(ext.shutdown)
            await asyncio.sleep(2)
        await status("Starting SkyEye ...")
        await ext.prepare()
        ok = await ext.startup()
        for _ in range(15):
            if ok and ext.is_running() and getattr(ext, 'processes', None):
                break
            await asyncio.sleep(1)
        if ok and getattr(ext, 'processes', None) and ext.is_running():
            return "SkyEye is running."
        srs = next((c.get('srs-server-address') for c in getattr(ext, 'configs', [])), None)
        return ("SkyEye did not start. " +
                (f"Is SRS up? SkyEye waits 10 s for SRS on {srs} and gives up. " if srs else "") +
                "Check the DCSServerBot log.")

    @skyeye.command(name="restart", description="Restart SkyEye only (DCS keeps running)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def skyeye_restart(self, interaction: discord.Interaction,
                             server: app_commands.Transform[Server, utils.ServerTransformer(
                                 status=[Status.RUNNING, Status.PAUSED])]):
        async def job(status) -> str:
            return await self._skyeye_start(server, status)
        await self._skyeye(interaction, server, "Restarting SkyEye ...", job)

    @skyeye.command(name="on", description="Switch SkyEye on (starts now if the server is running)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def skyeye_on(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            if server.status in [Status.RUNNING, Status.PAUSED]:
                return await self._skyeye_start(server, status)
            await server.config_extension('SkyEye', {"Instance": {"enabled": True}})
            return "SkyEye is on. It starts with the server."
        await self._skyeye(interaction, server, "Switching SkyEye on ...", job)

    @skyeye.command(name="callsign", description="Change SkyEye's callsign (restarts SkyEye if it's running)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.describe(callsign="New callsign, e.g. Ranger, Magic, Darkstar")
    async def skyeye_callsign(self, interaction: discord.Interaction,
                              server: app_commands.Transform[Server, utils.ServerTransformer],
                              callsign: app_commands.Range[str, 2, 20]):
        async def job(status) -> str:
            name = " ".join(callsign.split())
            if not all(c.isalpha() or c in " -" for c in name):
                return "Use letters only (spaces and hyphens are fine), e.g. Ranger or Dark Star."
            name = name.title()
            ext = server.extensions.get('SkyEye')
            old = next((c.get('callsign') for c in getattr(ext, 'configs', [])), None) if ext else None
            # nodes.yaml (instance) wins over SkyEye.yaml, and the extension writes it into SkyEye.yaml on start
            await server.config_extension('SkyEye', {"Instance": {"callsign": name}})
            if server.status not in [Status.RUNNING, Status.PAUSED]:
                return f"SkyEye's callsign is now {name}" + (f" (was {old})" if old else "") + \
                    ". It takes effect when the server starts."
            await status(f"Callsign set to {name}, restarting SkyEye ...")
            result = await self._skyeye_start(server, status, reload=True)
            return f"SkyEye's callsign is now {name}" + (f" (was {old})" if old else "") + ". " + result
        await self._skyeye(interaction, server, "Changing SkyEye's callsign ...", job)

    # One frequency per map: skyeye_frequencies.json next to nodes.yaml, {"default": "269.0AM,133.0AM", "MarianaIslands": "281.4AM,133.0AM"}
    # (not in nodes.yaml: the extension copies every key from there into SkyEye.yaml).
    # shortcut: one list for the whole node, split it by instance when a second DCS server runs SkyEye.

    @staticmethod
    def _skyeye_freq(mhz: float, default: str) -> str:
        """281.4 -> "281.4AM" (as SkyEye writes it), then the default's other frequencies (VHF, FM): only the UHF moves."""
        text = f"{mhz:.3f}".rstrip('0')
        return ",".join([(text + '0' if text.endswith('.') else text) + 'AM', *default.split(',')[1:]])

    @staticmethod
    def _skyeye_freqs_file(server: Server) -> str:
        return os.path.join(server.node.config_dir, 'skyeye_frequencies.json')

    def _skyeye_freqs(self, server: Server) -> dict:
        file = self._skyeye_freqs_file(server)
        if os.path.exists(file):
            with open(file, encoding='utf-8') as f:
                return json.load(f)
        # first use: what SkyEye is set to now is the default, every map not listed stays on it
        default = self._skyeye_now(server) or "251.0AM"
        return {"default": default, "MarianaIslands": self._skyeye_freq(281.4, default)}

    def _skyeye_save_freqs(self, server: Server, freqs: dict) -> None:
        file = self._skyeye_freqs_file(server)
        with open(file + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(freqs, f, indent=2)
        os.replace(file + '.tmp', file)

    @staticmethod
    def _skyeye_now(server: Server) -> str | None:
        ext = server.extensions.get('SkyEye')
        cfg = next(iter(getattr(ext, 'configs', [])), None) or \
            (server.instance.locals.get('extensions') or {}).get('SkyEye') or {}
        now = cfg.get('srs-frequencies')
        return ",".join(map(str, now)) if isinstance(now, list) else now

    async def _skyeye_apply(self, server: Server, theatre: str) -> str | None:
        """Put SkyEye on the frequency of this map. None = it already is. Call with self.busy held."""
        freqs = self._skyeye_freqs(server)
        if not os.path.exists(self._skyeye_freqs_file(server)):
            self._skyeye_save_freqs(server, freqs)
        want, now = freqs.get(theatre, freqs['default']), self._skyeye_now(server)
        if "".join((now or "").split()).upper() == "".join(want.split()).upper():
            return None
        ext = server.extensions.get('SkyEye')
        enabled = ((server.instance.locals.get('extensions') or {}).get('SkyEye') or {}).get('enabled', True)
        if ext and enabled:
            # at server start the extension is still starting SkyEye (it waits for SRS): replacing it then would leave two
            for _ in range(60):
                if ext.is_running():
                    break
                await asyncio.sleep(1)
        await server.config_extension('SkyEye', {"Instance": {"srs-frequencies": want}})
        if not (ext and enabled):
            return f"SkyEye is off. It will use {want} for {theatre} when it is switched on."

        async def quiet(_text: str):
            pass
        result = await self._skyeye_start(server, quiet, reload=True)
        new = server.extensions.get('SkyEye')
        if new and self._skyeye_now(server) != want:
            return f"SkyEye did not take {want} for {theatre}: its own settings in nodes.yaml or SkyEye.yaml win. {result}"
        return f"SkyEye is on {want} for {theatre} (was {now}). {result}"

    async def skyeye_map_loaded(self, server: Server, theatre: str | None) -> None:
        """Listener: a mission has loaded, or the bot found a running server."""
        if not theatre or not self._skyeye_configured(server):
            return
        try:
            async with self.busy:
                text = await self._skyeye_apply(server, theatre)
        except Exception as ex:
            self.log.exception("SkyEye frequency")
            text = f"SkyEye's frequency for {theatre} could not be set: {ex}"
        if text:
            self.log.info(f"  => {text}")
            channel = self.bot.get_admin_channel(server)
            if channel:
                await channel.send(text)

    async def _skyeye_map_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=label, value=value) for value, label in SKYEYE_MAPS.items()
                if current.casefold() in label.casefold()][:25]

    @skyeye.command(name="frequency", description="SkyEye's frequency for each map: show the list, or set one")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.rename(theatre="map")
    @app_commands.describe(theatre="Map to change (leave empty to show the list)",
                           mhz="UHF frequency, e.g. 281.4. 0 puts the map back on the default")
    @app_commands.autocomplete(theatre=_skyeye_map_choices)
    async def skyeye_frequency(self, interaction: discord.Interaction,
                               server: app_commands.Transform[Server, utils.ServerTransformer],
                               theatre: str | None = None, mhz: float | None = None):
        async def job(status) -> str:
            freqs = self._skyeye_freqs(server)
            lines = []
            if mhz is not None:
                if theatre not in SKYEYE_MAPS:
                    return "Pick a map from the list."
                if mhz == 0 and theatre != 'default':
                    freqs.pop(theatre, None)
                elif not 225 <= mhz <= 399.975 or abs(mhz * 40 - round(mhz * 40)) > 1e-6:
                    return "Use a UHF frequency from 225 to 399.975 in steps of 0.025, so the F-4 can tune it."
                else:
                    freqs[theatre] = self._skyeye_freq(mhz, freqs['default'])
                self._skyeye_save_freqs(server, freqs)
                lines.append("Saved.")
                loaded = getattr(server.current_mission, 'map', None)
                if loaded and server.status in [Status.RUNNING, Status.PAUSED]:
                    await status("Saved, checking SkyEye ...")
                    if text := await self._skyeye_apply(server, loaded):
                        lines.append(text)
            lines.append(f"**SkyEye frequencies** (now: {self._skyeye_now(server) or 'unknown'})")
            lines += [f"{SKYEYE_MAPS.get(k, k)}: {v}" for k, v in freqs.items()]
            return "\n".join(lines)
        await self._skyeye(interaction, server, "Checking SkyEye's frequencies ...", job)

    @skyeye.command(name="off", description="Stop SkyEye and keep it off (files stay installed)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def skyeye_off(self, interaction: discord.Interaction,
                         server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            ok = await server.disable_extension('SkyEye')
            return "SkyEye is off. /skyeye on switches it back on." if ok \
                else "SkyEye could not be switched off, check the DCSServerBot log."
        await self._skyeye(interaction, server, "Switching SkyEye off ...", job)

    @skyeye.command(name="update", description="Update SkyEye to the newest release (restarts SkyEye)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def skyeye_update(self, interaction: discord.Interaction,
                            server: app_commands.Transform[Server, utils.ServerTransformer]):
        async def job(status) -> str:
            if 'SkyEye' not in server.extensions:
                return "SkyEye isn't loaded. Switch it on first (/skyeye on)."
            old = server.extensions['SkyEye'].version
            latest = await server.run_on_extension('SkyEye', 'get_latest_version')
            if not latest:
                return "Couldn't reach GitHub for the newest SkyEye."
            if old and _num(latest) <= _num(old):
                return f"SkyEye {old} is already the newest."
            was_running = await server.run_on_extension('SkyEye', 'is_running')
            if was_running:
                await status("Stopping SkyEye ...")
                await server.run_on_extension('SkyEye', 'shutdown')
                await asyncio.sleep(2)
            for proc in self._skyeye_strays(server):
                with _Quiet():
                    proc.terminate()
                    await asyncio.to_thread(proc.wait, 10)
            await status(f"Downloading SkyEye {latest} ...")
            if not await server.run_on_extension('SkyEye', 'update', version=latest):
                return "The SkyEye update failed, check the DCSServerBot log."
            server.extensions['SkyEye']._version = None
            if was_running:
                return f"SkyEye updated from {old} to {latest}. " + await self._skyeye_start(server, status)
            return f"SkyEye updated from {old} to {latest}."
        await self._skyeye(interaction, server, "Checking for a SkyEye update ...", job)




    # ---- MissionScripting.lua ---------------------------------------------------------------------------------------

    missionscripting = Group(name="missionscripting",
                             description="See and change what DCS's MissionScripting.lua locks (sanitizes)")

    @staticmethod
    def _ms_file(server: Server) -> str:
        return os.path.join(server.node.installation, 'Scripts', 'MissionScripting.lua')

    @missionscripting.command(name="status", description="Which parts of MissionScripting.lua are locked (sanitized)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def ms_status(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        path = self._ms_file(server)
        try:
            with open(path, encoding='utf-8-sig') as f:
                text = f.read()
        except OSError as ex:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(f"Can't read {path}: {ex}", ephemeral=ephemeral)
            return
        state = _ms_parts(text)
        icon = {'locked': '🔒 locked (sanitized)', 'open': '🔓 open (desanitized)', 'missing': '➖ no line'}
        lines = [f"`{p}` {icon[state[p]]}: {SANITIZE_PARTS[p][0]}" for p in SANITIZE_PARTS]
        extra = _ms_extra(text)
        msg = f"**MissionScripting.lua on {server.name}**\n" + "\n".join(lines)
        if extra:
            msg += "\nAdded by other tools:\n" + "\n".join(f"`{e}`" for e in extra[:8])
        bot_locked = [p for p in BOT_NEEDS if state[p] == 'locked']
        if bot_locked:
            msg += (f"\n⚠️ DCSServerBot needs {', '.join(bot_locked)} open, it opens them again the next time it "
                    f"starts DCS.")
        msg += "\nChange one with /missionscripting desanitize or /missionscripting sanitize."
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(msg, ephemeral=ephemeral)

    async def _ms_change(self, interaction: discord.Interaction, server: Server, part: str, lock: bool):
        ephemeral = utils.get_ephemeral(interaction)
        path = self._ms_file(server)
        parts = list(SANITIZE_PARTS) if part == 'all' else [part]
        async with self.busy:
            try:
                with open(path, 'rb') as f:
                    raw = f.read()
                bom = raw.startswith(b'\xef\xbb\xbf')
                text = raw.decode('utf-8-sig')
                new, changed, missing = text, [], []
                for p in parts:
                    if _ms_parts(new)[p] == 'missing':
                        missing.append(p)
                        continue
                    new, n = _ms_switch(new, p, lock)
                    if n:
                        changed.append(p)
                if not changed:
                    word = "locked" if lock else "open"
                    note = f" (no line for {', '.join(missing)} in the file)" if missing else ""
                    # noinspection PyUnresolvedReferences
                    await interaction.response.send_message(
                        f"Nothing to change, {', '.join(p for p in parts if p not in missing) or part} "
                        f"{'is' if len(parts) == 1 else 'are'} already {word}{note}.", ephemeral=ephemeral)
                    return
                import stat
                from contextlib import suppress
                with suppress(OSError):
                    os.chmod(path, stat.S_IWUSR | stat.S_IRUSR)
                backup = f"{path}.{time.strftime('%Y%m%d-%H%M%S')}.dcssb-bak"
                shutil.copyfile(path, backup)
                with open(path, 'wb') as f:
                    f.write((b'\xef\xbb\xbf' if bom else b'') + new.encode('utf-8'))
            except OSError as ex:
                # noinspection PyUnresolvedReferences
                await interaction.response.send_message(
                    f"Couldn't change {path}: {ex}. DCSServerBot needs write access to the DCS install's Scripts "
                    f"folder.", ephemeral=ephemeral)
                return
        verb = "Locked (sanitized)" if lock else "Opened (desanitized)"
        msg = (f"{verb} {', '.join(changed)} in MissionScripting.lua on {server.name}. Old file kept as "
               f"{os.path.basename(backup)}. It takes effect when the next mission loads (/mission restart).")
        if lock and any(p in BOT_NEEDS for p in changed):
            msg += (f"\n⚠️ DCSServerBot needs {', '.join(p for p in changed if p in BOT_NEEDS)} open for its own "
                    f"scripts and opens them again the next time it starts DCS.")
        if not lock and ('os' in changed or 'require' in changed):
            msg += "\nMissions can now use what you opened, so only run missions you trust."
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(msg, ephemeral=ephemeral)

    _MS_CHOICES = [app_commands.Choice(name=f"{p}: {d}", value=p) for p, (d, _) in SANITIZE_PARTS.items()] + \
                  [app_commands.Choice(name="all of them", value="all")]

    @missionscripting.command(name="desanitize",
                              description="Open part of MissionScripting.lua for missions (comments the line out)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.choices(part=_MS_CHOICES)
    @app_commands.describe(part="What to open, e.g. os for DCS Retribution")
    async def ms_desanitize(self, interaction: discord.Interaction,
                            server: app_commands.Transform[Server, utils.ServerTransformer],
                            part: app_commands.Choice[str]):
        await self._ms_change(interaction, server, part.value, lock=False)

    @missionscripting.command(name="sanitize",
                              description="Lock part of MissionScripting.lua again (puts the line back)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.choices(part=_MS_CHOICES)
    @app_commands.describe(part="What to lock again")
    async def ms_sanitize(self, interaction: discord.Interaction,
                          server: app_commands.Transform[Server, utils.ServerTransformer],
                          part: app_commands.Choice[str]):
        await self._ms_change(interaction, server, part.value, lock=True)


    # ---- modules ------------------------------------------------------------------------------------------------------

    def _module_files(self, server: Server) -> tuple[str, str]:
        app = self.app_dir()
        if not app:
            raise ValueError("DCS Theatre Control is not installed.")
        return (os.path.join(app, 'modules.txt'),
                os.path.join(server.instance.home, 'Scripts', 'DcsTheatreControl', 'DcsTheatreControlModules.txt'))

    def _read_modules(self, server: Server) -> set[str]:
        app_file, _ = self._module_files(server)
        if not os.path.exists(app_file):
            return set(MODULES)
        with open(app_file, encoding='utf-8-sig') as f:
            return _modules_on(f.read())

    @dcsatc.command(name="modules", description="Which DCS Theatre Control modules are on")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def modules_cmd(self, interaction: discord.Interaction,
                          server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        try:
            on = self._read_modules(server)
        except Exception as ex:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(str(ex), ephemeral=ephemeral)
            return
        lines = [f"{'🟢' if m in on else '⚪'} `{m}` {label}" for m, label in MODULES.items()]
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            f"**DCS Theatre Control modules on {server.name}** ({len(on)} of {len(MODULES)} on)\n" + "\n".join(lines) +
            "\nChange one with /dcsatc module.", ephemeral=ephemeral)

    @dcsatc.command(name="module", description="Switch a DCS Theatre Control module on or off (it restarts to load it)")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.choices(module=[app_commands.Choice(name=f"{m} ({label})", value=m) for m, label in MODULES.items()])
    @app_commands.describe(on="true = on, false = off",
                           restart="Restart DCS Theatre Control now so it uses the change (default yes)")
    async def module_cmd(self, interaction: discord.Interaction,
                         server: app_commands.Transform[Server, utils.ServerTransformer],
                         module: app_commands.Choice[str], on: bool, restart: bool = True):
        name = module.value

        async def job(status) -> str:
            app_file, mission_file = self._module_files(server)
            current = self._read_modules(server)
            if (name in current) == on:
                return f"{name} ({MODULES[name]}) is already {'on' if on else 'off'}."
            new = (current | {name}) if on else (current - {name})
            text = ",".join([m for m in MODULES if m in new] + list(MODULE_MARKERS))
            if os.path.exists(app_file):
                shutil.copy2(app_file, app_file + '.dcssb-bak')
            with open(app_file, 'w', encoding='utf-8') as f:
                f.write(text)
            f10 = ""
            if os.path.isdir(os.path.dirname(mission_file)):
                with open(mission_file, 'w', encoding='utf-8') as f:
                    f.write(text)
                f10 = " The F10 menu changes with the next mission load."
            msg = f"{name} ({MODULES[name]}) is now {'on' if on else 'off'}.{f10}"
            if not restart:
                return msg + " DCS Theatre Control uses it after its next start (/dcsatc restart)."
            return msg + " " + await self._restart_app(server)

        await self._work(interaction, f"Switching {name} {'on' if on else 'off'} ...", job)

    # ---- files dropped into Discord -----------------------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.attachments:
            return
        drops = [(a, _upload_name(a.filename)) for a in message.attachments]
        drops = [(a, n) for a, n in drops if n]
        if not drops:
            return
        if not isinstance(message.author, discord.Member):
            member = await self.bot.get_member(message.author.id)
            if not member:
                return
            message.author = member
        if not utils.check_roles(self.bot.roles['DCS Admin'], message.author):
            return
        server = self.bot.get_server(message, admin_only=True)
        if not server:
            return   # not the admin channel (or more than one server: use /dcsatc in the server's admin channel)
        app = self.app_dir()
        if not app:
            await message.channel.send("DCS Theatre Control is not installed on this server.")
            return
        async with self.busy:
            for attachment, name in drops:
                try:
                    reply = await self._take_file(server, app, attachment, name,
                                                   force='replace' in (message.content or '').lower())
                except Exception as ex:
                    self.log.exception("DCS Theatre Control upload")
                    reply = f"{name}: {ex}"
                await message.reply(reply[:1990], mention_author=False)

    async def _take_file(self, server: Server, app: str, attachment: discord.Attachment, name: str,
                         force: bool = False) -> str:
        what, live = UPLOADS[name]
        if attachment.size > 5 * 1024 * 1024:
            return f"{attachment.filename}: too big for {name} ({attachment.size // 1024} KB)."
        raw = await attachment.read()
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            return f"{attachment.filename} is not a UTF-8 text file. Nothing changed."
        try:
            new = jsonc.loads(text)
        except Exception as ex:
            return f"{attachment.filename} has a JSON error, nothing changed: {ex}"
        if not isinstance(new, dict):
            return f"{attachment.filename} must be one {{ ... }} object. Nothing changed."
        if name == 'charts.jsonc':
            bad = [k for k, v in new.items() if not isinstance(v, dict)]
            if bad:
                return f"charts.jsonc: every airfield must be a {{ ... }} entry, these aren't: {_names(bad)}. Nothing changed."
        if name == 'flightplans.jsonc' and (problem := _check_flightplans(new)):
            return f"flightplans.jsonc: {problem}. Nothing changed."
        path = os.path.join(app, name)
        old = {}
        if os.path.exists(path):
            try:
                with open(path, encoding='utf-8-sig') as f:
                    old = jsonc.loads(f.read())
            except Exception:
                old = {}
        old = _entries(name, old if isinstance(old, dict) else {})
        new_entries = _entries(name, new)
        added, removed, changed = _diff(old, new_entries)
        if len(removed) > 3 and not force:
            return (f"{attachment.filename} would remove {len(removed)} of the {len(old)} {what[1]} on the server "
                    f"({_names(removed)}). Nothing changed. If that's what you want, drop it again with the word "
                    f"`replace` in the message.")
        if os.path.exists(path):
            with open(path, 'rb') as f:
                if f.read() == raw:
                    return f"{name} on the server is already exactly this file. Nothing changed."
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup = f"{name}.{stamp}.dcssb-bak"
        n = 1
        while os.path.exists(os.path.join(app, backup)):
            n += 1
            backup = f"{name}.{stamp}-{n}.dcssb-bak"
        if os.path.exists(path):
            shutil.copy2(path, os.path.join(app, backup))
        log = os.path.join(app, 'atc-log.txt')
        offset = os.path.getsize(log) if os.path.exists(log) else 0
        tmp = path + '.dcssb-new'
        with open(tmp, 'wb') as f:
            f.write(raw)
        os.replace(tmp, path)

        parts = [f"**{name}** replaced: {len(new_entries)} {what[0] if len(new_entries) == 1 else what[1]}"]
        for label, items in (("new", added), ("changed", changed), ("removed", removed)):
            if items:
                parts.append(f"{label}: {_names(items)}")
        msg = parts[0] + (" (" + "; ".join(parts[1:]) + ")" if len(parts) > 1 else ", no entry changed (comments or layout only)") + "."
        if os.path.exists(os.path.join(app, backup)):
            msg += f" Old file kept as `{backup}`."
        if live is None:
            msg += " DCS Theatre Control reads it again at the next clearance request, no restart needed."
        elif live:
            if server.status in [Status.RUNNING, Status.PAUSED] and _app_running():
                await asyncio.sleep(8)
                msg += " DCS Theatre Control applies it right away."
        else:
            msg += " " + await self._restart_app(server)
        notes = _log_lines_since(log, offset, (name, '[Charts]', '[Karten]'))
        notes = [n for n in notes if 'übernommen' not in n]
        if notes:
            msg += "\nDCS Theatre Control says:\n```\n" + "\n".join(notes[-10:])[:1200] + "\n```"
        return msg

    @dcsatc.command(name="logs", description="Get DCS Theatre Control's logs (and recent recordings) as a zip")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.describe(hours="Recordings from the last this many hours (0 = logs only)")
    async def logs_cmd(self, interaction: discord.Interaction,
                       server: app_commands.Transform[Server, utils.ServerTransformer],
                       hours: app_commands.Range[int, 0, 72] = 6):
        ephemeral = utils.get_ephemeral(interaction)
        app = self.app_dir()
        if not app:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message("DCS Theatre Control is not installed on this server.",
                                                    ephemeral=ephemeral)
            return
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)

        def build() -> tuple[str, list[str], int]:
            limit = 9 * 1024 * 1024          # Discord's upload limit for bots is 10 MB
            out = os.path.join(app, 'tmp', f"dcsatc-logs-{time.strftime('%Y%m%d-%H%M%S')}.zip")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            names, skipped = [], 0
            with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
                for n in ('atc-log.txt', 'atc-debug.txt', 'crash-log.txt', 'logbook.json', 'airfields.txt'):
                    p = os.path.join(app, n)
                    if os.path.exists(p):
                        z.write(p, n)
                        names.append(n)
                if hours:
                    cut = time.time() - hours * 3600
                    rec = []
                    for root, _, files in os.walk(os.path.join(app, 'debrief')):
                        for f in files:
                            p = os.path.join(root, f)
                            try:
                                m = os.path.getmtime(p)
                            except OSError:
                                continue
                            if m >= cut:
                                rec.append((m, p))
                    taken = 0
                    for _, p in sorted(rec, reverse=True):      # newest first, while the zip stays under the limit
                        z.fp.flush()
                        if os.path.getsize(out) + os.path.getsize(p) > limit:
                            skipped += 1
                            continue
                        z.write(p, os.path.relpath(p, app))
                        taken += 1
                    if rec:
                        names.append(f"debrief: {taken} files from the last {hours} h"
                                     + (f" ({skipped} older ones left out, too big for Discord)" if skipped else ""))
            return out, names, skipped

        out, names, skipped = await asyncio.to_thread(build)
        size = os.path.getsize(out)
        if size > 9.5 * 1024 * 1024:
            os.remove(out)
            await interaction.followup.send("The logs are too big for Discord even without recordings.",
                                            ephemeral=ephemeral)
            return
        try:
            await interaction.followup.send(
                f"DCS Theatre Control logs from {server.name}: {', '.join(names)} ({size // 1024} KB).",
                file=discord.File(out, filename=os.path.basename(out)), ephemeral=ephemeral)
        finally:
            try:
                os.remove(out)
            except OSError:
                pass

    @dcsatc.command(name="download", description="Get the server's charts.jsonc, frequencies.jsonc or flightplans.jsonc to edit it")
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.choices(file=[app_commands.Choice(name=n, value=n) for n in UPLOADS])
    async def download_cmd(self, interaction: discord.Interaction,
                           server: app_commands.Transform[Server, utils.ServerTransformer],
                           file: app_commands.Choice[str]):
        ephemeral = utils.get_ephemeral(interaction)
        app = self.app_dir()
        path = os.path.join(app, file.value) if app else None
        if not path or not os.path.exists(path):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(f"There is no {file.value} on the server yet.", ephemeral=ephemeral)
            return
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(
            f"{file.value} from {server.name}. Edit it and drop it back into this channel to use it.",
            file=discord.File(path, filename=file.value), ephemeral=ephemeral)


class _Quiet:
    """Ignore a process that is gone or not ours to stop."""
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, (psutil.Error, TimeoutError))



async def setup(bot: DCSServerBot):
    await bot.add_cog(DCSATC(bot, DCSATCEventListener))
