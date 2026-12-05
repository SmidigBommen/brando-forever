# addon-manager

A personal addon manager for the WoW Forever client. It lists the addons in the
`_forever_/Interface/AddOns` folder, shows the newest Forever file each one has on
CurseForge, and updates them.

## Running it

```
wow-addons            # open the TUI
wow-addons status     # print the same list as text
wow-addons --help
```

`wow-addons` is a symlink in `~/.local/bin/` to `addon_manager.py` in this folder, so it
works from any folder.

It needs `uv`; the first run downloads the one dependency (Textual).

## TUI keys

| Key | Action |
|---|---|
| `r` | Check CurseForge again |
| `u` | Update the selected addon to the newest Forever release |
| `U` | Update every addon that has an update |
| `l` | Link the selected addon to CurseForge (paste its URL or project ID) |
| `a` | Install a new addon (paste its CurseForge URL or project ID) |
| `d` | Remove the selected addon (its folders are moved to `backups/`) |
| `o` | Open the addon's CurseForge page in the browser |
| `q` | Quit |

The table has one row per addon: installed version, newest Forever release on
CurseForge, and whether it is up to date.

After an update, type `/reload` in-game. Restart the game instead if the addon was
newly installed or its `.toc` changed.

## Commands

```
wow-addons update NAME [NAME ...]   # or --all
wow-addons link NAME REF      # REF: project ID, CurseForge addon URL or slug
wow-addons install REF
wow-addons remove NAME
```

## How it works

- **Addons and folders.** A folder that depends on another folder and whose name starts
  with that folder's name is counted as part of it (the 23 `EllesmereUI*` folders are one
  addon). A folder with its own CurseForge project ID is always its own addon. After the
  tool installs an addon, the folder list comes from the zip.
- **Project ID.** Read from `## X-Curse-Project-ID` in the `.toc`. Addons without that
  line show as "not linked" until you link them with `l` or `link`. A URL or slug is turned
  into the ID through cfwidget.com, a public third-party mirror of CurseForge project
  data. If that lookup fails, use the "Project ID" from the Details box on the addon's
  CurseForge page.
- **Newest version.** The newest file tagged with the Forever flavor (CurseForge
  `gameVersionTypeId` 88568). Betas and alphas are skipped unless the addon has
  `channel = "beta"` or `"alpha"` in `addons.toml`.
- **Right game version.** Only CurseForge files tagged with the Forever flavor are
  considered. The client's own version is not checked.
- **Up to date or not.** If the tool installed the addon, it compares CurseForge file IDs.
  Otherwise it looks for the `.toc` version in the CurseForge file name.
- **Updating.** The zip is downloaded and unpacked next to the AddOns folder, the old
  folders are moved to `backups/<addon>/<time>_<version>/`, and the new ones are moved
  in. The three newest backups per addon are kept. Saved settings live in `WTF/` and are
  not touched.
- **Ignored folders.** `ignore` in `addons.toml`, default `["Spoken*"]`, because Spoken
  has its own updater.

## addons.toml

Written by the tool on first use; comments in it are not kept. It holds a local path, so it is
not in git, and neither is `backups/`.

```toml
addons_dir = ".../World of Warcraft/_forever_/Interface/AddOns"
ignore = ["Spoken*"]
flavor_type_id = 88568

[addons."Auctionator"]
project_id = 6124
```

## Limits

- It uses the JSON endpoint the CurseForge website itself calls
  (`www.curseforge.com/api/v1/mods/<id>/files`), which needs no API key. This is not a
  documented API and can change or be closed. The official API at `api.curseforge.com`
  needs a key from console.curseforge.com.
- Searching CurseForge by name is blocked for scripts (HTTP 403), so new addons are
  added by URL or project ID.
- Addons that are not on CurseForge stay "not linked" and are only listed.

## License

MIT. See [LICENSE](LICENSE).
