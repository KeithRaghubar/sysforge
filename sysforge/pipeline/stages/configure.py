# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
stages/configure.py — stage 3: sysforge-specific tuning

System identity (hostname, locale, timezone, keymap, bootloader, services,
sshd, user creation) is largely archinstall's job, applied by the earlier
``install`` stage. This stage runs after ``install`` and layers
sysforge-specific tuning on top of the already-identified system: makepkg.conf
tweaks, pacman ParallelDownloads, a reflector mirrorlist refresh, a pacman db
sync, shell dotfiles, and the sysforge desktop-group / self-install machinery.

Two identity steps are intentionally re-asserted here as a defensive
belt-and-suspenders: the root password (``chpasswd``) and the login shell
(``chsh``). archinstall already sets both from the same bootstrap.toml values,
so these are normally idempotent no-ops; keeping them means a future change to
archinstall's password/shell handling (or an unset field) can't silently leave
the system without a root password or on the wrong shell. All operations run
inside arch-chroot so the target filesystem is modified correctly.

Reads /etc/sysforge/bootstrap.toml for configuration. Stage fails with a
clear error if bootstrap.toml is absent or missing required fields.

bootstrap.toml required fields:
  target              string  mount point of the installed system (e.g. "/mnt")
  [system] hostname   string  hostname to set
  [system] locale     string  locale string (e.g. "en_US.UTF-8")
  [system] timezone   string  timezone (e.g. "UTC", "America/New_York")

bootstrap.toml optional fields:
  [system] keymap              string  vconsole keymap (default: "us")
  [system] parallel_downloads  int     pacman ParallelDownloads (default: 5)
  [system] shell               string  default login shell: "bash" (default) or "zsh"
  [system] root_password       string  root password set via chpasswd (prompted if absent)
  [mirror] countries           list    reflector --country values
  [mirror] protocol            string  reflector --protocol (default: "https")
  [mirror] latest              int     reflector --latest N (default: 12)
  [desktop] environment        string  desktop package group to install (gnome | kde
                                       | xfce | mate | cinnamon | lxqt | budgie | cosmic);
                                       interactive prompt when unset on a TTY
  [makepkg] packager           string  PACKAGER written to target /etc/makepkg.conf
  [makepkg] makeflags          string  MAKEFLAGS written to target /etc/makepkg.conf

These steps are intentionally separated from reconfigure (stage 4) because
they are destructive on a live running system if re-applied carelessly.
Use --start-from reconfigure to skip bootstrap stages on an already-configured
system.
"""

import contextlib
import json
import os
import shutil
import subprocess
import re
from importlib.metadata import distribution, PackageNotFoundError
from pathlib import Path

from sysforge import log
_log = log.get_logger("CONFIGURE")
from sysforge.pipeline.stages.base import Stage
from sysforge.pipeline.stages._bootstrap import load_bootstrap, BootstrapConfig
from sysforge.primitives.fs_provision import SYSFORGE_DIR_MODE, SYSFORGE_GROUP
from sysforge.primitives.pkg_catalog import select_desktop, write_desktop_group
from sysforge.primitives.prompt import is_interactive
from sysforge.primitives.resource_guard import lift_for_child
from sysforge.primitives.run import run_or_raise


# ---------------------------------------------------------------------------
# arch-chroot helper
# ---------------------------------------------------------------------------

def _chroot(target: str, cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    """Run a command inside arch-chroot <target>."""
    full_cmd = ["arch-chroot", target] + cmd
    _log.info(f"chroot: {' '.join(cmd)}")
    return subprocess.run(full_cmd, check=check, preexec_fn=lift_for_child)  # noqa: TID251 — arch-chroot command streams to the TTY; caller picks check


# ---------------------------------------------------------------------------
# Configuration steps
# ---------------------------------------------------------------------------

def _set_makepkg_conf(cfg: BootstrapConfig) -> None:
    """Apply optional [makepkg] bootstrap keys to the target /etc/makepkg.conf.

    Unattended counterpart to the reconfigure makepkg step: stamps PACKAGER and
    MAKEFLAGS so a fresh install doesn't ship 'Unknown Packager' / single-thread
    builds. No-op when neither key is set. Runs as root against the mounted
    target, so a direct write (no sudo) is correct.
    """
    pending: dict[str, str] = {}
    if cfg.makepkg_packager:
        pending["PACKAGER"] = cfg.makepkg_packager
    if cfg.makepkg_makeflags:
        pending["MAKEFLAGS"] = cfg.makepkg_makeflags
    if not pending:
        return

    conf_path = Path(cfg.target) / "etc/makepkg.conf"
    if not conf_path.exists():
        _log.warn(f"{conf_path} not found: skipping [makepkg] settings")
        return

    from sysforge.primitives.config import set_makepkg_conf_keys
    set_makepkg_conf_keys(conf_path, pending)
    _log.info(f"makepkg.conf: set {', '.join(pending)}")


def _set_pacman_parallel_downloads(cfg: BootstrapConfig) -> None:
    n = cfg.parallel_downloads
    pacman_conf = Path(cfg.target) / "etc/pacman.conf"
    if not pacman_conf.exists():
        _log.warn(f"{pacman_conf} not found: skipping ParallelDownloads")
        return

    text = pacman_conf.read_text()
    # Replace existing ParallelDownloads = N (commented or not)
    new_text, count = re.subn(
        r"^#?\s*ParallelDownloads\s*=.*$",
        f"ParallelDownloads = {n}",
        text,
        flags=re.MULTILINE,
    )
    if not count:
        # Insert after [options] header
        new_text = re.sub(
            r"(\[options\][^\n]*\n)",
            f"\\1ParallelDownloads = {n}\n",
            text,
            count=1,
        )

    if new_text != text:
        pacman_conf.write_text(new_text)
        _log.info(f"ParallelDownloads: {n}")


def _run_reflector(cfg: BootstrapConfig) -> None:
    """Run reflector inside the chroot to generate an optimised mirrorlist."""
    # Check reflector is available in the chroot by testing the filesystem
    # (avoid using 'which' — it is not part of the Arch base install)
    if not (Path(cfg.target) / "usr/bin/reflector").exists():
        _log.warn(
            "reflector not found in chroot: skipping mirrorlist update. "
            "Install reflector and re-run, or update /etc/pacman.d/mirrorlist manually."
        )
        return

    cmd = ["reflector", "--protocol", cfg.mirror_protocol,
           "--latest", str(cfg.mirror_latest),
           "--sort", "rate",
           "--save", "/etc/pacman.d/mirrorlist"]

    if cfg.mirror_countries:
        for country in cfg.mirror_countries:
            cmd += ["--country", country]

    _log.info(f"Running reflector: {' '.join(cmd[1:])}")
    result = _chroot(cfg.target, cmd, check=False)
    if result.returncode != 0:
        _log.warn(f"reflector exited {result.returncode}: mirrorlist may be unchanged")
    else:
        _log.info("Mirrorlist updated.")


def _sync_pacman_dbs(cfg: BootstrapConfig) -> None:
    """Refresh pacman's package and files databases against the fresh mirrorlist.

    Runs ``pacman -Sy`` then ``pacman -Fy`` inside the chroot. Seeding the files
    db here means the reconfigure editor picker can map an editor binary to its
    package on first boot without a separate sync. Both are best-effort
    (``check=False``) — a transient mirror failure must not abort the configure
    stage; the editor picker self-heals with its own ``pacman -Fy`` later.
    """
    for label, flag in (("package", "-Sy"), ("files", "-Fy")):
        result = _chroot(cfg.target, ["pacman", flag], check=False)
        if result.returncode != 0:
            _log.warn(
                f"pacman {flag} exited {result.returncode}: "
                f"{label} db may be unsynced"
            )
        else:
            _log.info(f"pacman {label} db synced ({flag}).")


_BASHRC = (
    "[[ $- != *i* ]] && return\n"
    "\n"
    "alias ls='ls --color=auto'\n"
    "alias grep='grep --color=auto'\n"
    "\n"
)
_ZSHRC = (
    "autoload -Uz compinit && compinit\n"
    "\n"
    "alias ls='ls --color=auto'\n"
    "alias grep='grep --color=auto'\n"
    "\n"
    "setopt autocd\n"
    "\n"
)


_RESUME_REMINDER = (
    "# Written by sysforge bootstrap. Removed automatically when the pipeline resumes.\n"
    "[ -t 1 ] && printf '\\n  SysForge bootstrap complete. Resume the pipeline:\\n"
    "    sysforge run pipeline --resume\\n\\n'\n"
)

_RESUME_REMINDER_PATH = Path("etc/profile.d/sysforge-resume.sh")

# Path where iso-install.sh stashes the AUR-cloned sysforge source so the
# configure stage can copy it into the target. Wheel-only pacman installs
# don't preserve the source tree, so this cache is the primary handoff.
_ISO_INSTALL_SOURCE_CACHE = Path("/var/cache/sysforge/source")

# Upstream repo URL — used as a last-resort clone target inside the chroot
# when no local source tree can be found. Kept aligned with the AUR PKGBUILD.
_SYSFORGE_REPO_URL = "https://github.com/KeithRaghubar/sysforge.git"


def _find_sysforge_source() -> Path | None:
    """
    Return the sysforge source directory on the live ISO.

    Tries iso-install.sh's source cache first, then pip's direct_url.json
    (editable/path installs), then walks up from sysforge/__file__.
    Returns None if nothing usable is found — the caller should fall back
    to cloning from upstream inside the chroot.
    """
    # Strategy 0: iso-install.sh stash (covers the AUR install path)
    if (_ISO_INSTALL_SOURCE_CACHE / "pyproject.toml").is_file():
        return _ISO_INSTALL_SOURCE_CACHE

    # Strategy 1: pip metadata (direct_url.json from path/editable installs)
    try:
        dist = distribution("sysforge")
        raw = dist.read_text("direct_url.json")
        if raw:
            url = json.loads(raw).get("url", "")
            if url.startswith("file://"):
                p = Path(url[7:])
                if p.is_dir():
                    return p
    except PackageNotFoundError:
        pass

    # Strategy 2: walk up from sysforge/__init__.py to find the repo root
    try:
        import sysforge as _pkg
        pkg_dir = Path(_pkg.__file__).resolve().parent
        # Look for pyproject.toml to identify the repo root
        for candidate in (pkg_dir.parent, pkg_dir.parent.parent):
            if (candidate / "pyproject.toml").exists():
                return candidate
    except Exception:  # noqa: S110 — best-effort repo-root probe, failure falls through to None
        pass

    return None


_PKGVER_RE = re.compile(r"^pkgver\s*=\s*['\"]?([^'\"\s]+)['\"]?\s*$", re.MULTILINE)
_INSTALL_RE = re.compile(r"^install\s*=\s*['\"]?([^'\"\s]+)['\"]?\s*$", re.MULTILINE)


def _read_pkgver(pkgbuild: Path) -> str:
    """Extract pkgver from a PKGBUILD. Raise RuntimeError if not found."""
    text = pkgbuild.read_text(encoding="utf-8")
    match = _PKGVER_RE.search(text)
    if not match:
        raise RuntimeError(f"[CONFIGURE] could not parse pkgver from {pkgbuild}")
    return match.group(1)


_BOOTSTRAP_SUDOERS_DIR = "etc/sudoers.d"
_BOOTSTRAP_SUDOERS_NAME = "99-sysforge-bootstrap-build"
_BOOTSTRAP_SUDOERS_GLOB = "99-sysforge-bootstrap-*"


def _sweep_stale_bootstrap_sudoers(target: str) -> None:
    """Remove any leftover bootstrap sudoers drop before provisioning a new one.

    3.0.0-B3: the provisioning site's ``finally`` cannot run after SIGKILL, an
    OOM kill, or power loss, so a killed bootstrap leaves the drop behind in a
    file the user has no reason to look for. This runs on the path that would
    otherwise *re-create* it — a ``pre_check`` refusal would be the wrong shape,
    since the resume that needs the file is exactly the run that must clean up
    its predecessor.

    Best-effort by design: a bootstrap must not be blocked by an unreadable
    sudoers.d, and the drop is re-provisioned immediately afterwards anyway.
    """
    drop_dir = Path(target) / _BOOTSTRAP_SUDOERS_DIR
    try:
        stale = sorted(drop_dir.glob(_BOOTSTRAP_SUDOERS_GLOB))
    except OSError:
        return
    for path in stale:
        try:
            path.unlink()
        except OSError as e:
            _log.warn(f"could not remove stale sudoers drop {path}: {e}")
            continue
        _log.warn(
            f"removed a stale bootstrap sudoers drop left by a killed run: {path}"
        )


def _install_sysforge(cfg: BootstrapConfig) -> None:
    """Place sysforge source under <target>/root/sysforge and install it.

    Builds the source via makepkg in the chroot and installs the resulting
    package with `pacman -U --overwrite='/etc/sysforge/*'` so the install is
    pacman-tracked (queryable via `pacman -Q sysforge`, removable via
    `pacman -R sysforge`, and upgradable via the normal AUR flow). Build and
    install are split (makepkg -s, then explicit pacman -U) because makepkg
    -si gives no way to forward `--overwrite` to its internal pacman call,
    and the overwrite glob is needed when /etc/sysforge/* already exists
    from a prior `uv pip install`-based bootstrap (those files are unowned
    by pacman and would otherwise abort the install with file-conflict
    errors on a reinstall).

    Prefers a local source tree (iso-install cache, pip metadata, or repo
    walk-up). Falls back to cloning from upstream inside the chroot so the
    pipeline still completes when sysforge was installed by some other means.
    """
    target_src = Path(cfg.target) / "root/sysforge"
    src = _find_sysforge_source()

    if src is not None:
        if target_src.exists():
            shutil.rmtree(target_src)
        shutil.copytree(src, target_src)
        _log.info(f"sysforge source copied to target ({src} → /root/sysforge)")
    else:
        if target_src.exists():
            shutil.rmtree(target_src)
        _log.warn(
            "No local sysforge source tree found: cloning from "
            f"{_SYSFORGE_REPO_URL} inside the chroot."
        )
        _chroot(cfg.target, ["git", "clone", "--depth", "1", _SYSFORGE_REPO_URL, "/root/sysforge"])
        _log.info("sysforge source cloned into target (/root/sysforge)")

    pkgbuild = target_src / "PKGBUILD"
    if not pkgbuild.is_file():
        raise RuntimeError(
            f"[CONFIGURE] no PKGBUILD found in sysforge source at {pkgbuild}. "
            "Cannot build a pacman-tracked package."
        )
    pkgver = _read_pkgver(pkgbuild)

    # Build dir owned by the unprivileged user (makepkg refuses to run as root).
    rel_build = Path("home") / cfg.username / "sysforge-pkg"
    build_host = Path(cfg.target) / rel_build
    build_chroot = "/" + str(rel_build)
    if build_host.exists():
        shutil.rmtree(build_host)
    build_host.mkdir(parents=True)

    # Stage source as the tarball the upstream PKGBUILD's source=() expects
    # ("sysforge-$pkgver.tar.gz::$url/archive/v$pkgver.tar.gz"). When that
    # filename already exists in SRCDEST, makepkg uses it instead of fetching
    # — so we never need network or the right git tag inside the chroot.
    extract_root = build_host / f"sysforge-{pkgver}"
    shutil.copytree(target_src, extract_root)
    tarball = build_host / f"sysforge-{pkgver}.tar.gz"
    run_or_raise(
        ["tar", "-C", str(build_host), "-czf", str(tarball), f"sysforge-{pkgver}"],
        tag="CONFIGURE", operation="tar", capture=False,
    )
    shutil.rmtree(extract_root)
    shutil.copy(pkgbuild, build_host / "PKGBUILD")

    # The stable PKGBUILD's source=() lists a detached `.asc` signature served
    # from the GitHub *release* (alongside the archive tarball). makepkg
    # downloads every source entry even under --skipinteg — that flag only
    # skips *verification*, not fetching. For a local/unreleased build that
    # release asset doesn't exist (404), aborting the build. Stage an empty
    # placeholder next to the tarball so makepkg finds it locally and skips the
    # fetch; --skipinteg means the (bogus) signature is never verified.
    if ".tar.gz.asc" in pkgbuild.read_text(encoding="utf-8"):
        (build_host / f"{tarball.name}.asc").touch()

    # An `install=` scriptlet is resolved by makepkg from the build dir
    # ($startdir), not extracted from source=() — so it must be staged next to
    # the PKGBUILD or makepkg aborts with "install file ... does not exist".
    install_match = _INSTALL_RE.search(pkgbuild.read_text(encoding="utf-8"))
    if install_match:
        install_name = install_match.group(1)
        install_src = target_src / install_name
        if not install_src.is_file():
            raise RuntimeError(
                f"[CONFIGURE] PKGBUILD declares install={install_name} but "
                f"{install_src} is missing from the sysforge source tree."
            )
        shutil.copy(install_src, build_host / install_name)

    _chroot(cfg.target, ["chown", "-R", f"{cfg.username}:{cfg.username}", build_chroot])

    # makepkg -s calls `sudo pacman -S` to sync makedeps, which needs to run
    # non-interactively. Grant the build user passwordless sudo for the
    # duration of the build. Removed in the finally block below.
    #
    # 3.0.0-B3: scoped to pacman rather than ALL. The finally covers exceptions
    # and non-zero exits but not SIGKILL, an OOM kill, or power loss mid-build,
    # any of which would strand this file on a freshly installed system. Scoped
    # to the one binary makepkg actually needs, a leaked drop is no longer a
    # root-equivalent escalation primitive. Paired with the entry-time sweep
    # (_sweep_stale_bootstrap_sudoers) so a --resume after a kill also cleans
    # up its predecessor.
    _sweep_stale_bootstrap_sudoers(cfg.target)
    sudoers_drop = Path(cfg.target) / _BOOTSTRAP_SUDOERS_DIR / _BOOTSTRAP_SUDOERS_NAME
    sudoers_drop.parent.mkdir(parents=True, exist_ok=True)
    sudoers_drop.write_text(f"{cfg.username} ALL=(ALL) NOPASSWD: /usr/bin/pacman\n")
    sudoers_drop.chmod(0o440)

    try:
        # Step 1: build only (no -i) so we can pass --overwrite to pacman.
        result = _chroot(
            cfg.target,
            [
                "sudo", "-u", cfg.username,
                "bash", "-lc",
                f"cd {build_chroot} && "
                "makepkg -s --skipchecksums --skipinteg --noconfirm --needed",
            ],
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"[CONFIGURE] makepkg build of sysforge failed "
                f"(exit {result.returncode}). Source remains at /root/sysforge "
                f"and build artefacts at {build_chroot} for inspection."
            )

        # Step 2: locate built packages (host-side glob) and install via pacman
        # with --overwrite so reinstalls over a prior uv-based install don't
        # fail on unowned /etc/sysforge/* files.
        built_pkgs = sorted(build_host.glob("*.pkg.tar.zst"))
        if not built_pkgs:
            raise RuntimeError(
                f"[CONFIGURE] makepkg reported success but no .pkg.tar.zst "
                f"found in {build_host}."
            )
        pkg_paths_chroot = [
            f"{build_chroot}/{p.name}" for p in built_pkgs
        ]
        result = _chroot(
            cfg.target,
            [
                "pacman", "-U",
                "--overwrite=/etc/sysforge/*",
                "--noconfirm",
                *pkg_paths_chroot,
            ],
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"[CONFIGURE] pacman -U install of sysforge failed "
                f"(exit {result.returncode}). Built packages remain at "
                f"{build_chroot} for inspection."
            )
        # Into the target's sentinels, not the host's: that is the system
        # whose reconcile will read them (3.5.0-B64).
        from sysforge.primitives import pacman
        pacman.record_installed_artifacts(
            built_pkgs, sentinel_dir=Path(cfg.target) / "var/lib/sysforge/sentinels")
    finally:
        sudoers_drop.unlink(missing_ok=True)

    _log.info(f"sysforge {pkgver} installed via pacman (tracked).")


def _create_sysforge_group(cfg: BootstrapConfig) -> None:
    """Create the sysforge group and add the builder user to it.

    Mirrors the runtime model in primitives/fs_provision.py: the same group owns
    sysforge's writable runtime dirs on both VM-bootstrapped and package-installed
    systems.
    """
    _chroot(cfg.target, ["groupadd", "-f", SYSFORGE_GROUP])
    _chroot(cfg.target, ["usermod", "-aG", SYSFORGE_GROUP, cfg.username])
    _log.info(f"Group {SYSFORGE_GROUP} created, {cfg.username} added")


def _create_state_dir(cfg: BootstrapConfig) -> None:
    """Create /var/lib/sysforge owned by root:sysforge in the target.

    The bootstrap pipeline writes sysforge.log and pipeline_state.toml into
    this dir (as root) before the configure stage runs, so without a recursive
    pass those files stay root:root 0644 and block the post-reboot --resume
    when the primary user (in group sysforge) tries to append. Setgid on the
    dir means files written by stages after configure inherit the sysforge
    group automatically.
    """
    mode = f"0{SYSFORGE_DIR_MODE:o}"  # "02775" — shared with primitives/fs_provision
    state_dir = Path(cfg.target) / "var/lib/sysforge"
    state_dir.mkdir(parents=True, exist_ok=True)
    # Pre-create sentinels/ so the libalpm hooks (shipped by the sysforge
    # PKGBUILD) can drop reminder files even before tmpfiles-create runs.
    (state_dir / "sentinels").mkdir(exist_ok=True)
    _chroot(cfg.target, ["chown", "-R", f"root:{SYSFORGE_GROUP}", "/var/lib/sysforge"])
    _chroot(cfg.target, ["chmod", mode, "/var/lib/sysforge"])
    _chroot(cfg.target, ["sh", "-c",
        f"find /var/lib/sysforge -mindepth 1 -type d -exec chmod {mode} {{}} +; "
        "find /var/lib/sysforge -mindepth 1 -type f -exec chmod g+w {} +"])
    _log.info(f"State dir: /var/lib/sysforge (root:{SYSFORGE_GROUP}, mode {mode}, contents g+w)")


def _copy_config_files(cfg: BootstrapConfig) -> None:
    """Copy /etc/sysforge/ from the live ISO into the target system."""
    src = Path("/etc/sysforge")
    dst = Path(cfg.target) / "etc/sysforge"
    dst.mkdir(parents=True, exist_ok=True)
    # bootstrap.toml holds plaintext root/user passwords. copytree would keep
    # the source's mode (often 0644 from the ISO heredoc) until a chmod after
    # it, so it is left out of the copy and created 0600 from the start; the
    # ISO-side original is tightened too (3.5.0-B88).
    shutil.copytree(src, dst, dirs_exist_ok=True,
                    ignore=lambda d, names: ["bootstrap.toml"] if Path(d) == src else [])
    src_bootstrap = src / "bootstrap.toml"
    if src_bootstrap.is_file():
        with contextlib.suppress(OSError):
            src_bootstrap.chmod(0o600)
        bootstrap = dst / "bootstrap.toml"
        bootstrap.unlink(missing_ok=True)
        fd = os.open(bootstrap, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(src_bootstrap.read_bytes())
    _log.info("Config files copied to target /etc/sysforge/")


def _configure_desktop(cfg: BootstrapConfig) -> None:
    """Optionally select a desktop-environment package group.

    Resolution lives in :func:`pkg_catalog.select_desktop`: bootstrap.toml
    ``[desktop] environment`` wins non-interactively; otherwise a TTY run
    prompts; a non-TTY run with no preselection skips (so unattended installs
    never block). The chosen group is written into the *target's* packages.toml
    (already copied by :func:`_copy_config_files`) so the later packages stage
    installs it.
    """
    choice = select_desktop(interactive=is_interactive(), preselected=cfg.desktop)
    if not choice:
        _log.info("Desktop: none selected.")
        return
    pkgs_path = Path(cfg.target) / "etc/sysforge/packages.toml"
    write_desktop_group(pkgs_path, choice)
    _log.info(f"Desktop: wrote [group.{choice}] to {pkgs_path} (installs in the packages stage).")


def _write_resume_reminder(cfg: BootstrapConfig) -> None:
    """Write a login-shell reminder to resume the pipeline after reboot."""
    dest = Path(cfg.target) / _RESUME_REMINDER_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(_RESUME_REMINDER)
    dest.chmod(0o644)
    _log.info("Resume reminder written to /etc/profile.d/sysforge-resume.sh (mode 0644)")


def _configure_shell(cfg: BootstrapConfig) -> None:
    """Write shell dotfiles for root and the primary user."""
    # root: red prompt
    root_dir = Path(cfg.target) / "root"
    root_dir.mkdir(parents=True, exist_ok=True)
    (root_dir / ".bashrc").write_text(
        _BASHRC + r"PS1='\[\e[1;31m\][\u@\h \W]\$\[\e[0m\] '" + "\n"
    )
    (root_dir / ".zshrc").write_text(
        _ZSHRC + r"PROMPT='%B%F{red}[%n@%m %1~]%#%f%b '" + "\n"
    )

    # primary user: green prompt
    user_dir = Path(cfg.target) / "home" / cfg.username
    if user_dir.is_dir():
        (user_dir / ".bashrc").write_text(
            _BASHRC + r"PS1='\[\e[1;32m\][\u@\h \W]\$\[\e[0m\] '" + "\n"
        )
        (user_dir / ".zshrc").write_text(
            _ZSHRC + r"PROMPT='%B%F{green}[%n@%m %1~]%#%f%b '" + "\n"
        )

    _log.info(f"Shell: dotfiles written for root and {cfg.username}")


def _set_default_shell(cfg: BootstrapConfig) -> None:
    """Set the login shell for root and the primary user."""
    if cfg.shell == "bash":
        _log.info("Shell: bash (default, no chsh needed)")
        return

    shell_path = f"/usr/bin/{cfg.shell}"

    # Verify shell exists in the chroot
    if not (Path(cfg.target) / shell_path.lstrip("/")).exists():
        _log.warn(
            f"{cfg.shell} not found at {shell_path} in chroot: "
            f"install it first (e.g. add to pacstrap packages)"
        )
        return

    for user in ("root", cfg.username):
        _chroot(cfg.target, ["chsh", "-s", shell_path, user])

    _log.info(f"Default shell: {cfg.shell} (root + {cfg.username})")


def _set_root_password(cfg: BootstrapConfig) -> None:
    """Set the root password from bootstrap.toml, or warn if not configured."""
    if cfg.root_password:
        run_or_raise(
            ["arch-chroot", cfg.target, "chpasswd"],
            tag="CONFIGURE", operation="chpasswd",
            hint="root password not set",
            input=f"root:{cfg.root_password}\n",
        )
        _log.info("Root password set.")
    else:
        _log.warn(
            "No root_password in bootstrap.toml; set it manually after reboot:\n"
            f"  arch-chroot {cfg.target} passwd root"
        )


# ---------------------------------------------------------------------------
# Stage
# ---------------------------------------------------------------------------

class ConfigureStage(Stage):
    name = "configure"
    description = "Sysforge-specific tuning: makepkg.conf, mirrors, desktop group"
    depends_on = ["install", "hardware"]

    def run(self, config, state, options):  # noqa: ARG002
        cfg = load_bootstrap()

        _log.info(f"Configuring target: {cfg.target}")

        if options.dry_run:
            _log.ui(f"[dry-run] ParallelDownloads: {cfg.parallel_downloads}")
            if cfg.mirror_countries:
                _log.ui(f"[dry-run] reflector countries: {cfg.mirror_countries}")
            _log.ui("[dry-run] would sync pacman dbs: pacman -Sy, pacman -Fy")
            if cfg.root_password:
                _log.ui("[dry-run] would set root password from bootstrap.toml")
            else:
                _log.ui("[dry-run] no root_password: will warn at runtime")
            if cfg.shell != "bash":
                _log.ui(f"[dry-run] would set default shell: {cfg.shell}")
            _log.ui("[dry-run] would copy /etc/sysforge/ to target")
            _log.ui("[dry-run] would create /var/lib/sysforge (root:sysforge, mode 02775)")
            _log.ui("[dry-run] would write resume reminder to /etc/profile.d/sysforge-resume.sh")
            _log.ui(
                "[dry-run] would build sysforge in target via makepkg and install "
                "with pacman -U (tracked)"
            )
            # Desktop group is written *after* the sysforge install (whose
            # pacman -U --overwrite restores the shipped packages.toml).
            if cfg.desktop:
                _log.ui(
                    f"[dry-run] would select desktop: {cfg.desktop} "
                    f"(writes [group.{cfg.desktop}])"
                )
            else:
                _log.ui("[dry-run] would prompt for a desktop environment (interactive only)")
            return

        # Every step below writes or removes under the target: an unmounted
        # one would land on the live ISO's root (3.5.0-B72).
        if not os.path.ismount(cfg.target):
            raise RuntimeError(
                f"[CONFIGURE] target {cfg.target} is not a mount point: run the "
                "install stage first, or mount the new system there")

        _set_pacman_parallel_downloads(cfg)
        _set_makepkg_conf(cfg)
        _run_reflector(cfg)
        _sync_pacman_dbs(cfg)
        _create_sysforge_group(cfg)
        _configure_shell(cfg)
        _set_default_shell(cfg)
        _copy_config_files(cfg)
        _create_state_dir(cfg)
        # Write the resume reminder before the (potentially fragile) sysforge
        # install. If install fails, the user still has a login-time breadcrumb
        # pointing at `sysforge run pipeline --resume`.
        _write_resume_reminder(cfg)
        _install_sysforge(cfg)
        # MUST run after _install_sysforge: that step installs the sysforge
        # package with `pacman -U --overwrite='/etc/sysforge/*'`, which restores
        # the shipped (empty) packages.toml over the target's. Writing the
        # desktop [group.<de>] before the install would be silently wiped,
        # leaving the system without a desktop (boots to a TTY). Write it last.
        _configure_desktop(cfg)
        _set_root_password(cfg)

        _log.info("Configure stage complete.")
