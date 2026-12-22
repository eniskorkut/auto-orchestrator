# Set up Obsidian for the project notes, with your AI agent

This file is for the AI agent. The user gave you this file so you set up Obsidian for their
project. Do the setup with the commands below. The user does not open Obsidian folders by hand.

Talk to the user in the user's language. Keep commands, flags and file names in English.

## Placeholders

- `<AO_ROOT>`: absolute path of the Auto-Orchestrator folder (the folder with `tools/`).
- `<PROJECT>`: absolute path of the user's project folder.
- `<FOLDER>`: the projects vault folder (question 1 below). One folder for all projects.
- `<NAME>`: the link name of this project inside `<FOLDER>`. Default: the project folder name.
- `<ID>`: the vault id printed by `register-obsidian`.
- `<CONFIG>`: the Obsidian settings folder printed by `register-obsidian` (it holds `obsidian.json`).
- `python`: the Python command that passed the preflight (`python3` on macOS and Linux,
  `py -3.11` or `python` on Windows).

Always quote paths with `"..."`.

## 1. What you build

- Every project has its own `.vault` folder (the project notes).
- One separate Obsidian vault, the projects vault, is a plain folder in which each project appears
  as a link to its `.vault`. This is `<FOLDER>`.
- Obsidian is registered once. A later project only adds one link. The user never opens anything by hand.

## 2. Rules

1. Ask one question at a time. Give the recommended option first. Wait for the answer.
2. Never read, link into, move or change the user's personal Obsidian vaults. The
   `register-obsidian` command refuses a folder inside or around a registered vault. Keep it that way.
3. Never close Obsidian and never kill it. Ask the user to quit it, and wait for the answer.
4. Never edit `obsidian.json` by hand. Use `register-obsidian`.
5. Dry run first, summarize it, then ask for a yes. Run the real command only after the yes.
6. Stop on any error. Show the exact error text and the step. Do not try other fixes.
7. Do not install anything, except Obsidian, and only after a yes (section 4).
8. Public repository: `.vault` is not ignored by git by default (`tools/install.py`, `IGNORE_LINES`,
   has no `.vault` entry). If the project repository is public, tell the user and ask whether to add
   `/.vault/` to `.gitignore`. Add it only after a yes.

## 3. Preflight (read only)

Is Obsidian installed?

macOS, Linux or Git Bash:

```
test -d "/Applications/Obsidian.app" && echo "Obsidian found (macOS)"
command -v obsidian >/dev/null && echo "obsidian command found"
flatpak info md.obsidian.Obsidian >/dev/null 2>&1 && echo "Obsidian Flatpak found"
```

Windows PowerShell (the usual per-user folder; not tested by us):

```
if (Test-Path "$env:LOCALAPPDATA\Programs\Obsidian\Obsidian.exe") { "Obsidian found" } else { "Obsidian not in the usual folder" }
```

Is there already a projects vault? Read `~/.auto-orchestrator/vaults.json` (on Windows:
`%USERPROFILE%\.auto-orchestrator\vaults.json`). Each entry has a `link` path. The parent folder of a
`link` is the projects vault. If one exists, reuse that folder as `<FOLDER>` and skip question 1.
If the file does not exist, there is no projects vault yet.

## 4. Install Obsidian (only after a yes)

Official download page for every OS: https://obsidian.md/download

- macOS: `brew install --cask obsidian` (if Homebrew is installed), or the download page.
- Linux: `flatpak install flathub md.obsidian.Obsidian`, or the download page.
- Windows: `winget install --id Obsidian.Obsidian -e` (not tested by us).

After a new install, ask the user to open Obsidian once and quit it again. This creates the settings
folder that `register-obsidian` needs. Settings folders:

- macOS: `~/Library/Application Support/obsidian`
- Windows: `%APPDATA%\obsidian`
- Linux: `$XDG_CONFIG_HOME/obsidian` or `~/.config/obsidian`
- Linux Flatpak: `~/.var/app/md.obsidian.Obsidian/config/obsidian` (not in the official docs)

## 5. Questions (one at a time)

1. **Projects vault folder.** Recommended: `~/Documents/Projects`. It must be a new or empty folder.
   It must not be the user's personal vault and must not sit inside a synced folder such as iCloud
   Drive or Dropbox. Skip this question if section 3 found a projects vault.
2. **Link name.** Only if two projects have the same folder name: suggest a unique name (for example
   `myapp-2`) and ask for a yes. See section 7.

## 6. Steps

Run the steps in order. Each step has an expected result. Stop if a result differs.

### A. Create the folder (macOS, Linux)

```
mkdir -p "<FOLDER>"
```

Windows PowerShell: `New-Item -ItemType Directory -Force "<FOLDER>"`

Expected: no error. Skip this step if the folder exists.

### B. Dry run (writes nothing; works while Obsidian runs)

```
python "<AO_ROOT>/tools/vault.py" register-obsidian "<FOLDER>" --dry-run
```

Expected: exit code 0 and the line `would-register: <FOLDER>`, then `DRY RUN: nothing was written`
and the list of registered vaults. Show that list to the user. Check that no listed vault is inside
`<FOLDER>` or contains it. Ask for a yes.

### C. Ask the user to quit Obsidian

Say: "Please quit Obsidian now (Cmd+Q on macOS, File > Quit on Windows and Linux) and reply yes
when it is closed." Wait for the yes. Never quit it yourself.

### D. Register the folder

```
python "<AO_ROOT>/tools/vault.py" register-obsidian "<FOLDER>"
```

Expected: exit code 0 and `registered: <FOLDER>`, then `id:`, `config:`, `backup:` and `uri:` lines.
Keep the `<ID>`, `<CONFIG>` and `backup` values for later. If the output says
`Obsidian is running`, ask the user to quit Obsidian and run the command again.

### E. Create the project vault and link it

```
python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" init
python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" memory
python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" link-central "<FOLDER>"
```

Expected: `vault ready -> <PROJECT>/.vault`, then `memory index -> <PROJECT>/.vault/MEMORY.md`, then
`linked <FOLDER>/<NAME> -> <PROJECT>/.vault (symlink)`. On Windows the method may be `junction`.
This is normal on Windows. `link-central` refuses to replace an existing path that points elsewhere.

### F. Open the projects vault

macOS:

```
open "obsidian://open?vault=<ID>"
```

Linux:

```
xdg-open "obsidian://open?vault=<ID>"
```

Windows PowerShell:

```
Start-Process "obsidian://open?vault=<ID>"
```

Expected: Obsidian opens and lists `<NAME>` in the projects vault. Ask the user whether they see it.
If not, ask the user to choose "Open folder as vault" in Obsidian and select `<FOLDER>`.

## 7. Later projects and name clashes

For a new project, run only the steps in E and F, with the same `<FOLDER>`. Do not register again.
`register-obsidian` would answer `existing` anyway.

Obsidian may stay open: on macOS a running Obsidian showed the new folder without a reopen. If it does
not show, ask the user to reopen the projects vault (Obsidian's vault switcher).

Two projects with the same folder name: give the second one a unique name with `--name`:

```
python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" link-central "<FOLDER>" --name "<NAME>"
```

`install.py --vault-central <FOLDER>` has no name option. For a name clash, use `link-central` instead.

## 8. Verification

```
python "<AO_ROOT>/tools/vault.py" register-obsidian "<FOLDER>" --dry-run
```

Expected: `existing: <FOLDER>` and the same `id` as in step D. No file is written.

```
python "<AO_ROOT>/tools/vault.py" --root "<PROJECT>" list
```

Expected: exit code 0. A new vault prints `no notes`.

macOS and Linux: `ls -l "<FOLDER>"` shows `<NAME> -> .../.vault`. Windows: `Get-ChildItem "<FOLDER>"` lists `<NAME>`.

```
head -3 "<FOLDER>/<NAME>/MEMORY.md"
```

Expected: a first line `# <NAME> - project memory`. On Windows use `Get-Content -TotalCount 3`.

Ask the user whether the `<NAME>` folder is visible in Obsidian.

## 9. What to tell the user

- Obsidian has one projects vault. Each project is one folder in it. Notes are the project's `.vault` files.
- The user's personal Obsidian vaults were not changed.
- Obsidian was quit once for the registration. Open the projects vault in Obsidian.
- Daily use needs no terminal.

## 10. Undo (only on a clear request)

Undo removes only the link. The project's `.vault` stays. Never delete the link target.

macOS and Linux (no trailing slash, no `-r`):

```
rm "<FOLDER>/<NAME>"
```

Windows (`rmdir` without `/s` removes only the link or junction):

```
cmd /c rmdir "<FOLDER>\<NAME>"
```

Check that the project vault still exists: `ls "<PROJECT>/.vault"` (Windows: `Get-ChildItem "<PROJECT>\.vault"`).

To remove the projects vault registration too, quit Obsidian, ask the user for a yes, then restore
the backup printed in step D (it is the list as it was before the change):

The backup does not contain vaults that were added later. Tell the user before you restore it.

macOS and Linux: `cp "<BACKUP>" "<CONFIG>/obsidian.json"`

Windows: `Copy-Item "<BACKUP>" "<CONFIG>\obsidian.json"`

The link record in `~/.auto-orchestrator/vaults.json` stays. It is harmless. Tell the user.

## Verified and not verified

- Verified on macOS with Obsidian 1.14.5: a vault entry added while Obsidian was closed, the vault opened
  by name and by id, notes read through the link, and a new project link picked up by a running Obsidian.
- Not run live: Windows and Linux. The Windows install command and the Windows settings folder are not
  tested by us.
- Obsidian's help [advises against symbolic links](https://obsidian.md/help/symlinks), mainly because of
  sync tools. That is why `<FOLDER>` must not be in a synced folder. The notes themselves stay in each project.
