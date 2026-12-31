# SysForge Roadmap

Planned features and changes. This is the single tracked home for
forward-looking work; **`DESIGN.md` describes only implemented design** and
never carries roadmap IDs.

**Purposely-excluded and abandoned ideas live in
[`docs/ROADMAP-ABANDONED.md`](docs/ROADMAP-ABANDONED.md)**, together with their
rationale and reopen conditions. That file is history rather than backlog, but
its IDs remain part of this file's ID namespace — see `## ID scheme`.

**Shipped work is not recorded here** — it lives in `docs/release-notes/` and git
history (the commit that lands an item is its record).

## ID scheme

IDs are `<version>-<TYPE><n>`, e.g. `1.2.0-F1` (feature), `1.2.0-B1` (bug),
`1.2.0-Q1` (open question), `1.2.0-STD1` (standards), `1.2.0-DOC1` (user-facing
documentation), `1.2.0-DEV1` (contributor-only work). The version prefix is the
current `pyproject.toml` version. The per-type counter **resets to 1 only on a
major or minor version bump** (`X.Y.Z` → `(X+1).0.0` / `X.(Y+1).0`), never on a
patch bump — i.e. the counter is scoped to the minor-release cycle and stays
monotonic across patch releases within it. The version prefix keeps IDs globally
unique and records the cycle an item originated in. An item still open at release
time keeps its existing ID
(it records the cycle the item originated in, not its target). IDs appear only here,
in `docs/ROADMAP-ABANDONED.md`, and in release notes.

**Those three files are one ID namespace.** An abandoned ID stays spent — it is
never reissued — so `make next-id` reads all three, and `make check-standards`
rejects an ID listed both here and in `docs/ROADMAP-ABANDONED.md`.

**Never hand-pick an ID — derive it.** The open items above keep their origin-cycle
prefixes, so eyeballing a neighbour gives the wrong cycle (and the wrong counter)
right after a release. Run `make next-id TYPE=F` (or `B`/`DEV`/`DOC`/`Q`/`STD`) — it reads the
current `pyproject.toml` version, scopes to that cycle's counter, and prints the next
free ID (e.g. `2.4.0-F1`). `make check-standards` also flags collisions and
active-cycle sequence gaps.

Within each subsection, entries are kept in **ascending ID order** (by type
counter, then version) — sort on every add so the list stays scannable. Every
entry opens `- **`<ID>` — <title sentence>.**` and is separated from its
neighbour by a `---` rule, so a single item is readable on its own rather than
running into the next one. `docs/release-notes/` entries use the same two rules.

**`DOC` covers user-facing documentation only** — guides under `docs/guides/`, concept
pages under `docs/concepts/`, `README.md`, the man page, and the comments in shipped config files
(`etc/sysforge/*.toml`) — so doc work stays visible in release notes without
being forced into `F` or `B`. A `DOC` entry always lands under `## Changed`: the
section drives the derived SemVer bump, and documentation changes no API (a
`DOC` under `## Added` would demand a minor release). `make check-standards`
enforces this. Internal docs (`docs/design/`, `CLAUDE.md`, this file) get no ID,
and wrong `--help`/man output is a `B`, since it is CLI behaviour.

**`DEV` covers contributor-only work** — a fix or feature that touches only
`tests/`, `tools/`, the `Makefile`, `.claude/` or dev-only docs (`tools/vm/README.md`
and the like). Anything under `sysforge/` or a shipped file stays `B`/`F` even when a
dev problem prompted it, and changing a *rule* (a standards row, a process
convention) stays `STD`. A `DEV` item files its release-note entry under
`## Changed` only, like `DOC`: it changes no API, and the section drives the derived
SemVer bump, so it may only ever imply a patch (`3.4.0-STD1`; until then `DEV` filed
no entry, and those items' squash-commit subjects remain their only record, which
`make next-id` and the gap check still read). `make check-standards` rejects a
`DEV`-filed entry under any other section.

**Open questions (`Q`) must be resolved before any implementation.** A `Q`
entry is undecided by definition; investigation/spikes to inform the decision
are fine, but before writing production code the question must first be either
**promoted** to a proper `F`/`B`/`STD`/`DOC`/`DEV` entry (which then follows the normal
landing flow) or moved to `docs/ROADMAP-ABANDONED.md` with a rationale. Never
implement straight off a `Q`.

## Priority, effort & bump tags

Every **Planned** entry ends with a machine-readable tag of the form
`*Priority: <level> · Effort: <size> · Bump: <kind>* — <rationale>`:

- **Priority** ∈ `low` / `med` / `high` — impact *within this backlog*. The backlog
  is polish by construction (anything correctness-bearing is implemented, not parked),
  so judge relatively: `low` = cosmetic/churn/latent; `med` = observability, or a gap
  that is *currently active* on a real system; `high` = user-visible friction now.
- **Effort** ∈ `small` / `medium` / `large` — implementation cost, independent of
  priority. On a uniformly-low-impact backlog this is often the deciding axis
  (cheapest-to-land first). Effort is stable; it does not decay the way a per-host
  "is this live right now" flag would, which is why urgency folds into *priority*
  rather than a separate tag.
- **Bump** ∈ `patch` / `minor` / `major` — the SemVer impact the entry will carry
  when it lands (standards row 3). `major` means it changes or removes an
  existing contract and can therefore only ship in an `X.0.0` release; `minor`
  is purely additive; `patch` is a fix or an internal change with no surface
  effect. This is **planning-time** advice: an item is removed from ROADMAP by
  the commit that lands it, so by release time the authoritative record is the
  release-notes accumulator, from which `make next-bump` derives the required
  bump.

`docs/ROADMAP-ABANDONED.md` entries carry no tag — the tag is planning advice,
and an abandoned item has no landing to plan. The summary table below is **generated** from these
tags — run `make roadmap-table` after any add/remove/retag; `make check-roadmap-table`
(wired into `pre-release`) fails if the committed table has drifted.

The committed table is always in triage order (priority, then effort, then ID).
To read the backlog along another axis without touching the file, use `make
roadmap-view SORT=<triage|id|item|priority|effort|bump>` (add `REVERSE=1` to
flip it) — e.g. `SORT=effort` for cheapest-to-land first. That view is
read-only by construction, so it can never be committed in place of the
canonical ordering.

---

## Planned

<!-- BEGIN roadmap-table (generated by tools/gen_roadmap_table.py — do not edit by hand; run `make roadmap-table`) -->
| ID | Item | Priority | Effort | Bump |
|----|------|----------|--------|------|
| `4.2.0-F17` | [mirror] age in bootstrap.toml is gone; latest is the only name | high | small | major |
| `4.2.0-B29` | the pipeline preview announces a PGO toolchain build that no longer exists | med | small | patch |
| `4.2.0-F9` | doctor system --hardware reports a Bluetooth adapter that has a driver but no controller | med | small | minor |
| `4.2.0-F13` | adopted artifacts can be restored after a reinstall | med | medium | minor |
| `4.2.0-F14` | artifact manages systemd drop-ins and files that share a name | med | medium | minor |
| `4.2.0-B28` | an update leaves git file watchers running when the user's git config turns on core.fsmonitor | low | small | patch |
| `4.2.0-B30` | code and text of the removed PGO and BOLT build remain | low | small | patch |
| `4.2.0-F18` | mesa_pgo.py is named for what it does: package_pgo.py | low | small | patch |
| `4.2.0-DEV10` | a gate lists functions that only tests call | low | medium | patch |
| `4.2.0-F19` | the update modules are one package | low | medium | patch |
<!-- END roadmap-table -->

### Features

- **`4.2.0-F9` — `doctor system --hardware` reports a Bluetooth adapter that has a driver but no controller.** After a
  resume the USB controller can reset the adapter, and `btusb` then fails to set it up (`Reading Intel version command
  failed (-110)`). Nothing shows it: the driver stays bound, so `device_probe.check_unsupported_devices` is satisfied,
  `bluetooth.service` stays active, and `runtime_probe._check_boot_errors` doesn't match the message. Test the outcome:
  an adapter with a driver bound and `bluetooth.service` running, but no controller listed by BlueZ, is a warning that
  gives the command to reload the driver (`sudo modprobe -r btusb && sudo modprobe btusb`). Skip it when there is no
  adapter, the service isn't running or `bluetoothctl` is missing, and don't report one that is only blocked or
  powered off. Setup takes 5 to 10 seconds, so the message says to check again if the machine has just woken. It reads
  only: no resume service, and no driver is reloaded for the user. First capture what `/sys/class/bluetooth` and `bluetoothctl list` show while an adapter is dead, since
  that decides the test.
  *Priority: med · Effort: small · Bump: minor* — the failure recurs on a real system and no check sees it.

- **`4.2.0-F13` — adopted artifacts can be restored after a reinstall.** The managed copies are in
  `~/.local/share/sysforge/artifacts`, but where each one belongs, its class and its permissions are recorded only in
  `<state_dir>/artifacts.toml`, by default under `/var/lib/sysforge`. A reinstall that keeps `/home` leaves copies
  that nothing can deploy, and adopting a live file of the same name then overwrites one. Decide between keeping that
  record beside the copies and an explicit export and import; what an existing registry does on upgrade; and what
  `deploy --all` shows before it writes units and hooks to a new system.
  *Priority: med · Effort: medium · Bump: minor* — the copies matter most on the day the registry is gone.

- **`4.2.0-F14` — `artifact` manages systemd drop-ins and files that share a name.** `scan` looks only at files directly
  in a root, so `/etc/systemd/system/NAME.service.d/*.conf`, the usual way to change a packaged unit, is never found.
  Adopting one by path works once: entries are keyed by file name, and a second `override.conf` is refused. Needs a key
  that includes the unit (`bluetooth.service.d/override.conf`), a content path to match, and existing entries kept.
  Removing a drop-in must reload systemd without disabling the unit it belongs to.
  *Priority: med · Effort: medium · Bump: minor* — drop-ins are the most common systemd files a user writes.

---

- **`4.2.0-F17` — `[mirror] age` in `bootstrap.toml` is gone; `latest` is the only name.** `age` was renamed in 4.1.0 and
  is registered in `primitives/deprecations.py` for removal in 5.0.0, so the release gate refuses to tag 5.0.0 while
  `pipeline/stages/_bootstrap.py` still reads it. Remove the read and its registry record, and add a `RETIRED_KEYS` row so
  `config clean` handles an old file, keeping the user's value under the new name. Without that, a config that still
  says `age` falls back to the default count silently. The release note goes under `## Removed`.
  *Priority: high · Effort: small · Bump: major* — 5.0.0 cannot be tagged without it.

---

- **`4.2.0-F18` — `mesa_pgo.py` is named for what it does: `package_pgo.py`.** The module runs `build --pgo` for any
  package, but its name, its `MESAPGO` log tag and `MesaPgoError` still say mesa. Rename all three with their test file, and
  update the design pages that cite them and `tools/retired_names.toml`. No behaviour changes except the log tag. Land it
  after `4.0.1-F8`, whose diff it would otherwise make harder to review.
  *Priority: low · Effort: small · Bump: patch* — it misleads contributors only.

---

- **`4.2.0-F19` — the `update` modules are one package.** `update.py` and eight `update_*.py` files sit among the verbs at the
  top of `sysforge/`. Move them to `sysforge/update/`, laid out like the kernel and toolchain stage packages (one-way
  imports, module-qualified calls), and update the design citations and test patches. No behaviour changes. Land it after
  `4.0.1-F8`.
  *Priority: low · Effort: medium · Bump: patch* — it makes the top level easier to read, nothing more.

---

### Bugs

- **`4.2.0-B28` — an update leaves git file watchers running when the user's git config turns on `core.fsmonitor`.** With
  that setting, a git command that reads the working tree (`git status` in `git_ops.py` and `llvm_state.py`) starts a
  `git fsmonitor--daemon` for that source tree, and it stays after the command. It was started inside the run's own
  scope, so `systemctl --user` goes on listing a finished `sysforge update` as running, and each tree checked can add
  another daemon with its own file watches. Turn the setting off for the git commands sysforge runs, in one place and
  without touching the user's config; check whether the git that makepkg runs needs it too. A daemon the user already
  had must be left alone.
  *Priority: low · Effort: small · Bump: patch* — nothing breaks, but a finished run looks unfinished.

---

- **`4.2.0-B29` — the pipeline preview announces a PGO toolchain build that no longer exists.** `_step_preview` in
  `pipeline/stages/reconfigure.py` still reads the removed `pgo` key, so with an old `toolchain.toml` it prints
  `Toolchain: llvm + PGO (deprecated)`, and the stage then installs the repos' LLVM. Print the compiler only, and test
  it with a leftover key. It appears with `4.0.1-F8`, so fix it before that merges.
  *Priority: med · Effort: small · Bump: patch* — the preview is what the user approves before a long run.

---

- **`4.2.0-B30` — code and text of the removed PGO and BOLT build remain.** `4.0.1-F8` left five helpers that only tests
  call, or nothing does: `build_state.recorded_builddir`, `fs_provision.empty_dir_contents`,
  `fs_provision.ensure_private_dir`, `pacman.installed_soname_provides` and `pkgbuild_patcher.llvm_recipe_bootstraps`. Remove
  them with their tests. Text that still describes the build: `docs/design/22-privilege-seam.md` (the four-pass
  sequence), `stage_sentinel.py`, `makepkg_invoke.py` (`BuildAborted`), `build_throttle.py`, `makepkg_wrapper.py` (the
  `-sysforge` rename comment), the `mesa_pgo.py` docstring and `tests/test_env_vars.py`. Fix before `4.0.1-F8` merges.
  *Priority: low · Effort: small · Bump: patch* — nothing misbehaves, but it sends a reader after code that is gone.

### Documentation

### Developer tooling

- **`4.2.0-DEV10` — a gate lists functions that only tests call.** A helper whose last caller is removed keeps its own
  tests, so it looks used and counts as covered: `4.0.1-F8` left five (`4.2.0-B30`) and every gate passed. Add `make
  check-dead-code`, which reports module-level names in `sysforge/` that nothing in `sysforge/` or `tools/` uses, with an
  allowlist that gives a reason for each exception. A first scan found about 40 names, so sort those into removals and
  exceptions before the check joins `GATES`. Names reached through a string or a re-export must not be reported.
  *Priority: low · Effort: medium · Bump: patch* — large removals are when it pays off.

### Open questions
