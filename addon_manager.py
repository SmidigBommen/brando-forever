#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=0.86"]
# ///
"""Personal addon manager for WoW Forever, with CurseForge as the source.

Run without a command to open the TUI. It lists the installed addons, their
version, and the newest Forever file on CurseForge, and can update them.

    addon_manager.py                 open the TUI
    addon_manager.py status          print the same list as text
    addon_manager.py update NAME     update one addon (or --all)
    addon_manager.py link NAME REF   set the CurseForge project of an addon
    addon_manager.py install REF     install a new addon from CurseForge
                                     (REF: project ID, addon URL or slug)
    addon_manager.py remove NAME     move an addon's folders to backups/

Settings and links live in addons.toml next to this script. The file is
rewritten by the tool, so comments in it are lost.
"""
from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import re
import shutil
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "addons.toml"
BACKUPS = HERE / "backups"
KEEP_BACKUPS = 3
USER_AGENT = "wow-forever-addon-manager/0.1 (personal use)"
CF = "https://www.curseforge.com/api/v1/mods"
FOREVER_TYPE_ID = 88568  # CurseForge gameVersionTypeId of the Forever flavor
CHANNELS = {"release": 1, "beta": 2, "alpha": 3}
ADDONS_GLOB = (
    "~/.local/share/Steam/steamapps/compatdata/*/pfx/drive_c/"
    "Program Files (x86)/World of Warcraft/_forever_/Interface/AddOns"
)


class ManagerError(Exception):
    pass


# ---------------------------------------------------------------- config

def find_addons_dir() -> str:
    hits = sorted(glob.glob(str(Path(ADDONS_GLOB).expanduser())))
    return hits[0] if hits else ""


def load_config(path: Path) -> dict:
    cfg = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("addons_dir", find_addons_dir())
    cfg.setdefault("ignore", ["Spoken*"])
    cfg.setdefault("flavor_type_id", FOREVER_TYPE_ID)
    cfg.setdefault("addons", {})
    cfg["_path"] = path
    return cfg


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def save_config(cfg: dict) -> None:
    lines = [
        "# Written by addon_manager.py. Comments are not kept.",
        f"addons_dir = {_toml(cfg['addons_dir'])}",
        f"ignore = {_toml(cfg['ignore'])}",
        f"flavor_type_id = {_toml(cfg['flavor_type_id'])}",
    ]
    for name in sorted(cfg["addons"], key=str.lower):
        lines += ["", f"[addons.{json.dumps(name)}]"]
        lines += [f"{k} = {_toml(v)}" for k, v in cfg["addons"][name].items()]
    cfg["_path"].write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------- scan

@dataclass
class Addon:
    name: str  # root folder name
    folders: list[str]
    version: str = ""
    title: str = ""
    project_id: int | None = None
    channel: str = "release"
    file_id: int | None = None  # CurseForge file installed by this tool
    files: list[dict] = field(default_factory=list)  # Forever files, newest first
    error: str = ""
    @property
    def latest(self) -> dict | None:
        limit = CHANNELS.get(self.channel, 1)
        return next((f for f in self.files if f["releaseType"] <= limit), None)

    @property
    def status(self) -> str:
        if self.project_id is None:
            return "not linked"
        if self.error:
            return "error"
        latest = self.latest
        if latest is None:
            return "no Forever file" if self.files is not None else "?"
        return "up to date" if is_installed(self, latest) else "update"


def parse_toc(folder: Path) -> dict[str, str]:
    """Read the ## fields of the folder's .toc file, keys lowercased."""
    tocs = sorted(folder.glob("*.toc"))
    if not tocs:
        return {}
    by_name = {t.name.lower(): t for t in tocs}
    toc = by_name.get(folder.name.lower() + ".toc") or tocs[0]
    fields = {}
    for line in toc.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"##\s*([^:]+?)\s*:\s*(.*)", line.strip())
        if m:
            fields.setdefault(m.group(1).lower(), m.group(2).strip())
    return fields


def clean_title(title: str) -> str:
    return re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", title)


def scan(cfg: dict) -> list[Addon]:
    """Group the folders in the AddOns directory into addons."""
    root = Path(cfg["addons_dir"])
    if not root.is_dir():
        raise ManagerError(f"AddOns folder not found: {root or '(not set)'}")
    dirs = sorted(
        d.name for d in root.iterdir()
        if d.is_dir() and not d.name.startswith(".")
        and not any(fnmatch.fnmatch(d.name, pat) for pat in cfg["ignore"])
    )
    tocs = {d: parse_toc(root / d) for d in dirs}
    owner: dict[str, str] = {}
    # Folders recorded in the config (from an earlier install) keep their owner.
    for name, entry in cfg["addons"].items():
        for folder in entry.get("folders", []):
            if folder in tocs:
                owner[folder] = name
    for d in dirs:
        if d in owner:
            continue
        deps = tocs[d].get("dependencies") or tocs[d].get("requireddeps") or ""
        parents = [p.strip() for p in deps.split(",") if p.strip()]
        parent = next((p for p in parents if p in tocs and p != d and d.startswith(p)), None)
        own_id = tocs[d].get("x-curse-project-id") or d in cfg["addons"]
        owner[d] = owner.get(parent, parent) if parent and not own_id else d
    addons = []
    for name in sorted(set(owner.values()), key=str.lower):
        toc = tocs.get(name, {})
        entry = cfg["addons"].get(name, {})
        project_id = entry.get("project_id") or toc.get("x-curse-project-id")
        addons.append(Addon(
            name=name,
            folders=sorted(f for f, o in owner.items() if o == name),
            version=toc.get("version", ""),
            title=clean_title(toc.get("title", name)),
            project_id=int(project_id) if project_id else None,
            channel=entry.get("channel", "release"),
            file_id=entry.get("file_id"),
        ))
    return addons


# ---------------------------------------------------------------- CurseForge

def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise ManagerError(f"HTTP {e.code} from {url.split("/")[2]}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise ManagerError(f"request to {url.split("/")[2]} failed: {e}") from e


def resolve_project(ref: str) -> int:
    """Project ID from a number, a CurseForge addon URL or its slug.

    CurseForge blocks scripts from its own pages, so a slug is looked up at
    cfwidget.com, a public third-party mirror of CurseForge project data.
    """
    ref = str(ref).strip()
    if ref.isdigit():
        return int(ref)
    m = re.search(r"/wow/addons/([a-z0-9-]+)", ref) or re.fullmatch(r"([a-z0-9-]+)", ref)
    if not m:
        raise ManagerError(f"not a project ID, CurseForge addon URL or slug: {ref}")
    try:
        data = _get_json(f"https://api.cfwidget.com/wow/addons/{m.group(1)}")
    except ManagerError as e:
        raise ManagerError(f"could not look up '{m.group(1)}' at cfwidget.com ({e}); "
                           "use the numeric Project ID instead") from e
    if not isinstance(data.get("id"), int):
        raise ManagerError(f"cfwidget.com has no project ID for '{m.group(1)}'")
    return data["id"]


def fetch_files(project_id: int, flavor_type_id: int = FOREVER_TYPE_ID,
                want: int = 20, max_pages: int = 4) -> list[dict]:
    """Newest-first list of the project's files for the Forever flavor."""
    found: list[dict] = []
    for page in range(max_pages):
        data = _get_json(
            f"{CF}/{project_id}/files?pageIndex={page}&pageSize=50"
            "&sort=dateCreated&sortDescending=true"
        )
        rows = data.get("data", [])
        found += [f for f in rows if flavor_type_id in f.get("gameVersionTypeIds", [])]
        total = data.get("pagination", {}).get("totalCount", 0)
        if len(found) >= want or (page + 1) * 50 >= total or not rows:
            break
    return found[:want]


def refresh(cfg: dict, addons: list[Addon]) -> None:
    """Fill in .files (or .error) for every linked addon."""
    def one(addon: Addon) -> None:
        addon.error = ""
        try:
            addon.files = fetch_files(addon.project_id, cfg["flavor_type_id"])
        except ManagerError as e:
            addon.files, addon.error = [], str(e)
    linked = [a for a in addons if a.project_id]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one, linked))


def _norm(version: str) -> str:
    return version.strip().lower().removeprefix("v")


def is_installed(addon: Addon, f: dict) -> bool:
    """True if CurseForge file f is the version currently installed."""
    if addon.file_id:
        return addon.file_id == f["id"]
    mine = _norm(addon.version)
    if not mine:
        return False
    if mine == _norm(f["displayName"]):
        return True
    pattern = rf"(?<![\d.]){re.escape(mine)}(?!\.?\d)"
    return bool(re.search(pattern, f["displayName"].lower())
                or re.search(pattern, f["fileName"].lower()))


# ---------------------------------------------------------------- install

def _download(project_id: int, f: dict, dest: Path) -> None:
    url = f"{CF}/{project_id}/files/{f['id']}/download"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, dest.open("wb") as out:
            shutil.copyfileobj(resp, out)
    except (urllib.error.URLError, TimeoutError) as e:
        raise ManagerError(f"download failed: {e}") from e
    if dest.stat().st_size != f["fileLength"]:
        raise ManagerError(
            f"download is {dest.stat().st_size} bytes, expected {f['fileLength']}")


def _zip_members(zf: zipfile.ZipFile) -> tuple[list[tuple[zipfile.ZipInfo, PurePosixPath]], list[str]]:
    """Validated (member, relative path) pairs and the top-level folder names."""
    members, tops = [], set()
    for info in zf.infolist():
        raw = info.filename.replace("\\", "/")
        path = PurePosixPath(raw)
        if raw.startswith("/") or ".." in path.parts or ":" in raw:
            raise ManagerError(f"unsafe path in zip: {info.filename}")
        if len(path.parts) < 2:
            continue  # the folder entry itself, or a loose file at the zip root
        tops.add(path.parts[0])
        if not raw.endswith("/"):
            members.append((info, path))
    if not tops:
        raise ManagerError("zip contains no addon folders")
    return members, sorted(tops)


def _backup(addons_dir: Path, name: str, version: str, folders: list[str]) -> Path | None:
    present = [f for f in folders if (addons_dir / f).is_dir()]
    if not present:
        return None
    label = re.sub(r"[^\w.-]", "_", version or "unknown")
    dest = BACKUPS / name / f"{time.strftime('%Y%m%d-%H%M%S')}_{label}"
    dest.mkdir(parents=True)
    for folder in present:
        shutil.move(str(addons_dir / folder), str(dest / folder))
    old = sorted(p for p in (BACKUPS / name).iterdir() if p.is_dir())
    for stale in old[:-KEEP_BACKUPS]:
        shutil.rmtree(stale)
    return dest


def install_file(cfg: dict, project_id: int, f: dict, addon: Addon | None = None,
                 log=print) -> str:
    """Download CurseForge file f and put its folders in the AddOns directory.

    With addon given, its current folders are moved to backups/ first.
    Returns the addon name.
    """
    addons_dir = Path(cfg["addons_dir"])
    existing = scan(cfg)
    with tempfile.TemporaryDirectory(dir=addons_dir.parent, prefix=".addon-manager-") as tmp:
        tmp = Path(tmp)
        zip_path = tmp / "addon.zip"
        log(f"downloading {f['fileName']} ({fmt_size(f['fileLength'])})")
        _download(project_id, f, zip_path)
        try:
            zf = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile as e:
            raise ManagerError("download is not a zip file") from e
        with zf:
            members, tops = _zip_members(zf)
            stage = tmp / "stage"
            for info, rel in members:
                target = stage.joinpath(*rel.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
        if not any(list((stage / t).glob("*.toc")) for t in tops):
            raise ManagerError("zip has no .toc file in its folders; not an addon")

        if addon is None:
            ids = {t: parse_toc(stage / t).get("x-curse-project-id") for t in tops}
            name = next((t for t in tops if ids[t] == str(project_id)), min(tops, key=len))
            old_folders, old_version = [], ""
        else:
            name, old_folders, old_version = addon.name, addon.folders, addon.version
        for other in existing:
            clash = set(other.folders) & set(tops)
            if clash and other.name != name:
                raise ManagerError(
                    f"zip contains {sorted(clash)}, which belong to {other.name}")

        log("replacing folders")
        backup = _backup(addons_dir, name, old_version, sorted(set(old_folders) | set(tops)))
        for top in tops:
            shutil.move(str(stage / top), str(addons_dir / top))
    entry = cfg["addons"].setdefault(name, {})
    entry.update(project_id=project_id, folders=tops, file_id=f["id"])
    save_config(cfg)
    log(f"{name}: installed {f['displayName']}" + (f", old version in {backup}" if backup else ""))
    return name


def remove_addon(cfg: dict, addon: Addon) -> Path | None:
    backup = _backup(Path(cfg["addons_dir"]), addon.name, addon.version, addon.folders)
    if cfg["addons"].pop(addon.name, None) is not None:
        save_config(cfg)
    return backup


def link_addon(cfg: dict, name: str, project_id: int) -> int:
    """Store the project ID after checking it has files. Returns the Forever file count."""
    files = fetch_files(project_id, cfg["flavor_type_id"])
    if not files:
        raise ManagerError(f"project {project_id} has no Forever files; check the ID")
    entry = cfg["addons"].setdefault(name, {})
    entry["project_id"] = project_id
    entry.pop("file_id", None)
    save_config(cfg)
    return len(files)


# ---------------------------------------------------------------- formatting

def fmt_size(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} KB"


def addon_row(a: Addon) -> list[str]:
    latest = a.latest
    return [
        a.name,
        a.version or "-",
        latest["displayName"] if latest else "-",
        latest["dateCreated"][:10] if latest else "-",
        fmt_size(latest["fileLength"]) if latest else "-",
        str(len(a.folders)),
        a.error or a.status,
    ]


ADDON_COLUMNS = ["Addon", "Installed", "Newest on CurseForge", "Uploaded", "Size",
                 "Folders", "Status"]


def print_table(columns: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(c), *(len(r[i]) for r in rows)) if rows else len(c)
              for i, c in enumerate(columns)]
    for row in [columns, *rows]:
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())


# ---------------------------------------------------------------- CLI

def find_addon(addons: list[Addon], name: str) -> Addon:
    for a in addons:
        if a.name.lower() == name.lower():
            return a
    raise ManagerError(f"no installed addon named {name!r}")


def cmd_status(cfg: dict, args) -> int:
    addons = scan(cfg)
    refresh(cfg, addons)
    print_table(ADDON_COLUMNS, [addon_row(a) for a in addons])
    return 0


def cmd_update(cfg: dict, args) -> int:
    addons = scan(cfg)
    targets = addons if args.all else [find_addon(addons, n) for n in args.names]
    if not targets:
        raise ManagerError("name an addon or pass --all")
    refresh(cfg, targets)
    failed = 0
    for a in targets:
        if a.status != "update":
            print(f"{a.name}: {a.error or a.status}")
            continue
        try:
            install_file(cfg, a.project_id, a.latest, a)
        except ManagerError as e:
            failed += 1
            print(f"{a.name}: FAILED: {e}")
    return 1 if failed else 0


def cmd_link(cfg: dict, args) -> int:
    name = find_addon(scan(cfg), args.name).name
    project_id = resolve_project(args.project)
    count = link_addon(cfg, name, project_id)
    print(f"{name}: linked to project {project_id}, {count} Forever files found")
    return 0


def cmd_install(cfg: dict, args) -> int:
    project_id = resolve_project(args.project)
    for a in scan(cfg):
        if a.project_id == project_id:
            raise ManagerError(f"project {project_id} is already installed as {a.name}")
    files = [f for f in fetch_files(project_id, cfg["flavor_type_id"])
             if f["releaseType"] == 1]
    if not files:
        raise ManagerError("that project has no release file for Forever")
    install_file(cfg, project_id, files[0])
    return 0


def cmd_remove(cfg: dict, args) -> int:
    addon = find_addon(scan(cfg), args.name)
    backup = remove_addon(cfg, addon)
    print(f"{addon.name}: moved {len(addon.folders)} folders to {backup}")
    return 0


# ---------------------------------------------------------------- TUI

def build_app(cfg: dict):
    import webbrowser

    from rich.text import Text
    from textual import work
    from textual.app import App, ComposeResult
    from textual.containers import Vertical
    from textual.screen import ModalScreen
    from textual.widgets import DataTable, Footer, Header, Input, Label, Static

    STYLE = {"up to date": "green", "update": "bold yellow", "not linked": "dim",
             "error": "bold red", "no Forever file": "red"}

    class Ask(ModalScreen[str | None]):
        """One-line question. Returns the typed text, or None on Escape."""
        BINDINGS = [("escape", "cancel", "Cancel")]
        DEFAULT_CSS = """
        Ask { align: center middle; }
        Ask > Vertical { width: 70; height: auto; border: round $accent; padding: 1 2;
                         background: $surface; }
        """

        def __init__(self, question: str, confirm: bool = False) -> None:
            super().__init__()
            self.question, self.confirm = question, confirm

        def compose(self) -> ComposeResult:
            with Vertical():
                yield Label(self.question)
                yield Input(placeholder="type y and Enter to confirm" if self.confirm else "")

        def on_input_submitted(self, event: Input.Submitted) -> None:
            self.dismiss(event.value.strip())

        def action_cancel(self) -> None:
            self.dismiss(None)

    class Manager(App):
        TITLE = "WoW Forever addons"
        CSS = """
        #addons { height: 1fr; }
        #hint { padding: 0 1; background: $boost; text-style: bold; }
        #log { padding: 0 1; color: $text-muted; }
        """
        BINDINGS = [
            ("r", "refresh", "Refresh"),
            ("u", "update", "Update"),
            ("U", "update_all", "Update all"),
            ("l", "link", "Link to CurseForge"),
            ("a", "add", "Add addon"),
            ("d", "remove", "Remove"),
            ("o", "open", "Open page"),
            ("q", "quit", "Quit"),
        ]

        def __init__(self) -> None:
            super().__init__()
            self.addons: list[Addon] = []
            self.busy = False

        def compose(self) -> ComposeResult:
            yield Header()
            yield DataTable(id="addons", cursor_type="row", zebra_stripes=True)
            yield Static("", id="hint")
            yield Static("", id="log")
            yield Footer()

        def on_mount(self) -> None:
            self.sub_title = cfg["addons_dir"]
            self.query_one("#addons", DataTable).add_columns(*ADDON_COLUMNS)
            self.action_refresh()

        # ---- drawing

        def log_line(self, text: str) -> None:
            self.query_one("#log", Static).update(text)

        def selected(self) -> Addon | None:
            table = self.query_one("#addons", DataTable)
            if not self.addons or table.row_count == 0:
                return None
            return self.addons[min(table.cursor_row, len(self.addons) - 1)]

        def draw_addons(self) -> None:
            table = self.query_one("#addons", DataTable)
            row = table.cursor_row
            table.clear()
            for a in self.addons:
                cells = addon_row(a)
                cells[-1] = Text(cells[-1], style=STYLE.get(a.status, ""))
                if a.status == "update":
                    cells[2] = Text(cells[2], style="bold yellow")
                table.add_row(*cells, key=a.name)
            if self.addons:
                table.move_cursor(row=min(row, len(self.addons) - 1))
            self.draw_hint()

        def draw_hint(self) -> None:
            """One line about the selected addon, only when it needs attention."""
            a = self.selected()
            text = ""
            if a is not None and a.project_id is None:
                text = (f"{a.name}: not linked to CurseForge. Press l and paste the "
                        "addon's CurseForge URL or Project ID.")
            hint = self.query_one("#hint", Static)
            hint.update(text)
            hint.display = bool(text)

        def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
            self.draw_hint()

        # ---- background work

        def start(self, text: str) -> bool:
            if self.busy:
                self.notify("Still working on the previous action.")
                return False
            self.busy = True
            self.log_line(text)
            return True

        def finish(self, text: str, addons: list[Addon] | None = None) -> None:
            self.busy = False
            if addons is not None:
                self.addons = addons
                self.draw_addons()
            self.log_line(text)

        def threaded_log(self, text: str) -> None:
            self.call_from_thread(self.log_line, text)

        @work(thread=True)
        def reload(self, done_text: str = "") -> None:
            try:
                addons = scan(cfg)
                refresh(cfg, addons)
            except ManagerError as e:
                self.call_from_thread(self.finish, f"Error: {e}")
                return
            updates = sum(a.status == "update" for a in addons)
            text = done_text or (f"{len(addons)} addons, {updates} with an update. "
                                 f"Checked {time.strftime('%H:%M:%S')}.")
            self.call_from_thread(self.finish, text, addons)

        @work(thread=True)
        def install(self, jobs: list[tuple[Addon | None, dict]], project_id: int = 0) -> None:
            results = []
            for addon, f in jobs:
                label = addon.name if addon else f"project {project_id}"
                try:
                    name = install_file(cfg, addon.project_id if addon else project_id, f,
                                        addon, log=lambda t, n=label: self.threaded_log(f"{n}: {t}"))
                    results.append(f"{name} {f['displayName']}")
                except (ManagerError, OSError) as e:
                    self.call_from_thread(self.notify, f"{label}: {e}", severity="error",
                                          timeout=15)
            text = ("Installed " + ", ".join(results) + ". /reload or restart the game."
                    if results else "Nothing installed.")
            self.call_from_thread(self.reload, text)

        @work(thread=True)
        def add_project(self, ref: str) -> None:
            try:
                project_id = resolve_project(ref)
                if any(a.project_id == project_id for a in self.addons):
                    raise ManagerError("that project is already installed")
                files = [f for f in fetch_files(project_id, cfg["flavor_type_id"])
                         if f["releaseType"] == 1]
            except ManagerError as e:
                self.call_from_thread(self.finish, f"Error: {e}")
                return
            if not files:
                self.call_from_thread(
                    self.finish, f"Project {project_id} has no release file for Forever.")
                return
            self.call_from_thread(self.install, [(None, files[0])], project_id)

        @work(thread=True)
        def link(self, addon: Addon, ref: str) -> None:
            try:
                project_id = resolve_project(ref)
                count = link_addon(cfg, addon.name, project_id)
            except ManagerError as e:
                self.call_from_thread(self.finish, f"Error: {e}")
                return
            self.call_from_thread(
                self.reload, f"{addon.name} linked to project {project_id} "
                             f"({count} Forever files).")

        # ---- actions

        def action_refresh(self) -> None:
            if self.start("Checking CurseForge..."):
                self.reload()

        def action_update(self) -> None:
            a = self.selected()
            if a is None:
                return
            if a.status != "update":
                self.notify(f"{a.name}: {a.error or a.status}")
            elif self.start(f"Updating {a.name}..."):
                self.install([(a, a.latest)])

        def action_update_all(self) -> None:
            jobs = [(a, a.latest) for a in self.addons if a.status == "update"]
            if not jobs:
                self.notify("Nothing to update.")
            elif self.start(f"Updating {len(jobs)} addons..."):
                self.install(jobs)

        def action_link(self) -> None:
            a = self.selected()
            if a is None:
                return

            def done(answer: str | None) -> None:
                if answer and self.start(f"Looking up {answer}..."):
                    self.link(a, answer)
            self.push_screen(Ask(f"CurseForge project ID or addon URL for {a.name}:"), done)

        def action_add(self) -> None:
            def done(answer: str | None) -> None:
                if answer and self.start(f"Installing {answer}..."):
                    self.add_project(answer)
            self.push_screen(Ask("CurseForge project ID or addon URL to install:"), done)

        def action_remove(self) -> None:
            a = self.selected()
            if a is None:
                return

            def done(answer: str | None) -> None:
                if answer and answer.lower() == "y" and self.start(f"Removing {a.name}..."):
                    try:
                        backup = remove_addon(cfg, a)
                    except OSError as e:
                        self.finish(f"Error: {e}")
                        return
                    self.reload(f"{a.name} moved to {backup}.")
            self.push_screen(
                Ask(f"Remove {a.name} ({len(a.folders)} folders)? They are moved to backups/.",
                    confirm=True), done)

        def action_open(self) -> None:
            a = self.selected()
            if a and a.project_id:
                webbrowser.open(f"https://www.curseforge.com/projects/{a.project_id}")

    return Manager()


def run_tui(cfg: dict) -> int:
    build_app(cfg).run()
    return 0


# ---------------------------------------------------------------- main

def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="settings file (default: addons.toml next to the script)")
    parser.add_argument("--addons-dir", help="AddOns folder to use instead of the configured one")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="print installed and newest versions")
    p = sub.add_parser("update", help="update addons to the newest Forever release")
    p.add_argument("names", nargs="*", metavar="NAME")
    p.add_argument("--all", action="store_true", help="update every addon that has an update")
    p = sub.add_parser("link", help="set an addon's CurseForge project ID")
    p.add_argument("name")
    p.add_argument("project", help="project ID, CurseForge addon URL or slug")
    p = sub.add_parser("install", help="install a new addon from CurseForge")
    p.add_argument("project", help="project ID, CurseForge addon URL or slug")
    p = sub.add_parser("remove", help="move an addon's folders to backups/")
    p.add_argument("name")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.addons_dir:
        cfg["addons_dir"] = args.addons_dir
    commands = {"status": cmd_status, "update": cmd_update, "link": cmd_link,
                "install": cmd_install, "remove": cmd_remove}
    try:
        if args.command is None:
            scan(cfg)  # fail early with a readable message
            return run_tui(cfg)
        return commands[args.command](cfg, args)
    except ManagerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
