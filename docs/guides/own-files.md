# Your Own Scripts, Units and Hooks with SysForge

How to keep track of the files you wrote yourself: scripts in `~/.local/bin`, systemd units in
`/etc/systemd/system`, pacman hooks in `/etc/pacman.d/hooks`. No package owns them, so pacman
can't tell you when one changes, and nothing puts one back when it's gone.

`sysforge artifact` keeps a managed copy of each file you choose in
`~/.local/share/sysforge/artifacts`, remembers where the live one belongs, and tells you when the
two no longer match. Use it if you want to notice an edit you forgot, undo one that went wrong, or
restore a file that was deleted. It is optional, and nothing else in SysForge depends on it.

![To have a file watched, adopt it, which keeps a managed copy. If the live file changed and you didn't want that, deploy NAME --force writes the copy back; if you did, deploy NAME --adopt-live updates the copy. If the file was deleted, or you reinstalled and kept your home directory, deploy NAME puts it back.](../assets/own-files.svg)

Here, something adds `--delete` to a backup script, and the managed copy undoes it:

![sysforge artifact adopt keeps a copy of backup.sh, a sed command then adds --delete to its rsync line, sysforge artifact diff shows the changed line, and sysforge artifact deploy backup.sh --force writes the managed copy back](../assets/own-files.gif)

For the internals see [DESIGN.md](../../DESIGN.md) (§Primitives Layer, `artifacts.py`). This guide
only describes how to use it.

---

## Start managing files

Let SysForge find them. It skips everything a package owns:

```bash
sysforge artifact review
```

For each file it asks whether to adopt, skip or ignore it. An ignored file isn't offered again
until it changes. `--all` adopts them all without asking.

Or name one, from any directory. Outside the scanned ones, say what it is:

```bash
sysforge artifact adopt /usr/local/bin/backup.sh --class script
```

Adopting only copies the file. The live one isn't touched.

The scanned directories are the `roots` under `[artifacts]` in `sysforge.toml`; add your own there.
Subdirectories aren't scanned, except for systemd drop-ins (`NAME.service.d/override.conf`).

You refer to a managed file by its file name. A drop-in's name includes its unit:
`bluetooth.service.d/override.conf`. If two files share a name, the second gets its directory too,
such as `bin/backup.sh`; `list` shows the names.

## See what you have

```bash
sysforge artifact list
```

It shows each file's status and full path, then the directories it scans. `--unmanaged` adds the
files it found that you haven't adopted.

| Status | Meaning | What to do |
|---|---|---|
| `ok` | the live file matches the managed copy | nothing |
| `pending` | you edited the managed copy | `deploy NAME` |
| `drifted` | the live file changed | `diff NAME`, then keep it or undo it |
| `conflict` | both changed | `diff NAME`, then pick one |
| `missing` | the live file was deleted | `deploy NAME` puts it back |
| `removed` | you took it away with `remove` | nothing, or `deploy NAME` puts it back |
| `saved` | a copy kept from before a reinstall; the file isn't on this system | `deploy NAME` puts it back |
| `lost` | the managed copy is gone | `deploy NAME --adopt-live` makes a new one |

With SysForge's pacman hooks installed, `sysforge update` also tells you when a managed file no
longer matches, or a new one could be adopted.

## Change a file

```bash
sysforge artifact edit backup.sh     # opens the managed copy
sysforge artifact diff backup.sh     # what deploying it would change
sysforge artifact deploy backup.sh   # write it to the live path
```

`deploy` asks for `sudo` only where the file needs it, keeps the file's permissions, and reloads
systemd after writing a unit. It doesn't restart the unit.

If you edited the live file instead, `deploy` won't overwrite it until you choose:

```bash
sysforge artifact deploy backup.sh --adopt-live   # keep the live edit
sysforge artifact deploy backup.sh --force        # undo it
```

## Stop managing a file, or remove it

| Command | Live file | Managed copy |
|---|---|---|
| `sysforge artifact unadopt NAME` | stays | deleted |
| `sysforge artifact remove NAME` | deleted | stays, so `deploy NAME` can put it back |
| `sysforge artifact remove NAME --purge` | deleted | deleted |

Removing an enabled unit stops and disables it first. Deploying it again doesn't enable it; the
command to do that is printed. Removing a drop-in leaves its unit running and enabled.

## After a reinstall

If you keep your home directory, the managed copies survive, along with a record of where each one
belongs. On the new system `sysforge artifact list` shows them as `saved`:

```bash
sysforge artifact diff backup.sh     # see what is in one
sysforge artifact deploy backup.sh   # put one back
sysforge artifact deploy --all       # list them all with their paths, then ask
```

Nothing is written until you say so. If the new system already has a different file there, the
status is `conflict` and you pick which to keep. Units come back disabled, and the command to enable
each one is printed.

If you adopted files with an older version, run `sysforge artifact list` once before you reinstall:
that writes the record for them.

## What it doesn't do

It isn't a backup. The managed copies are on the same disk as the live files. To keep them safe, or
move them to another machine, back up `~/.local/share/sysforge`: it holds the copies
(`artifacts/`) and the record of where they belong (`artifacts.toml`).
