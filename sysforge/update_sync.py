# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Phase 2 of ``update``: source synchronisation.

``_sync_sources`` ensures every in-scope package has an up-to-date local
PKGBUILD before the version check runs. It is a thin driver over
``SourceSyncScheduler`` — it builds the request list (skipping pacman-class
and non-``--devel`` VCS packages, deduplicating by directory), primes the
batched AUR RPC call, then dispatches sequential fetches and folds the
results into the ``{pkgbase: (status, error)}`` blocking map the version
check consumes.

All real sync work lives in ``primitives.source_sync`` (the scheduler);
``update_sync`` only owns the per-run policy of which packages to sync and
how to summarise the outcome. ``update.py`` re-exports ``_sync_sources`` so
existing call sites and tests are unchanged.
"""

from pathlib import Path

from sysforge import log
from sysforge.primitives.source_sync import (
    SyncRequest, SyncResult, STATUS_DIVERGED, get_scheduler,
)
from sysforge.primitives.config import load_sysforge_toml, resolve_repo_track
from sysforge.pipeline.state import resolve_state_dir
from sysforge.update_common import _SYNC_BLOCKING_STATUSES, _is_vcs

_log = log.get_logger("UPDATE")

# Seconds before a `git fetch` gives up when `[git] fetch_timeout` is unset.
_FETCH_TIMEOUT_DEFAULT = 30


def _resolve_fetch_timeout(git_cfg: dict) -> int:
    """Single read chokepoint for `[git] fetch_timeout`.

    Two modules need this value (`update_sync`, `pipeline/stages/toolchain`);
    routing both through one helper keeps the default in one place.

    The `pull_timeout` alias was removed in 3.0.0. A stale key is not honoured,
    but it is called out rather than ignored: it is the one removed surface
    whose silent fallback is *plausible* — a 600s timeout quietly becoming 30s
    reads as a flaky network, not as a config change. Warning is not a compat
    read path (the value is never used) so it carries no registry record.
    """
    if "fetch_timeout" in git_cfg:
        return git_cfg["fetch_timeout"]
    if "pull_timeout" in git_cfg:
        _log.warn("`[git] pull_timeout` was removed in 3.0.0 and is ignored: "
                  "rename it to `fetch_timeout` to keep your value "
                  f"(using the default {_FETCH_TIMEOUT_DEFAULT}s)")
    return _FETCH_TIMEOUT_DEFAULT


def _sync_sources(
    pkgbase_map: dict[str, list],
    pkgbase_entry: dict[str, dict],
    args,
) -> dict[str, tuple[str, str]]:
    """Ensure every package has an up-to-date local PKGBUILD.

    Delegates to ``SourceSyncScheduler``: one batched AUR RPC call, then
    sequential shallow fetches for pkgbases whose Version/LastModified/HEAD
    have drifted from ``source_meta.toml``. Returns
    ``{pkgbase: (status, error_message)}`` for packages that blocked on sync;
    the status is a ``STATUS_*`` constant from source_sync that determines
    the per-package action shown in the update summary.
    """
    offline = getattr(args, "offline", False)
    dry_run = getattr(args, "dry_run", False)
    cleansrc_force = getattr(args, "cleansrc_force", False) and not dry_run
    cleansrc = (cleansrc_force or getattr(args, "cleansrc", False)) and not dry_run
    force_devel = getattr(args, "devel", False)

    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    sysforge_toml = load_sysforge_toml()
    git_cfg = sysforge_toml.get("git", {})
    aur_cfg = sysforge_toml.get("aur", {})
    fetch_timeout = _resolve_fetch_timeout(git_cfg)
    clone_timeout = git_cfg.get("clone_timeout", 60)

    scheduler = get_scheduler(
        state_dir=state_dir,
        offline=offline,
        cleansrc=cleansrc,
        cleansrc_force=cleansrc_force,
        repo_track=resolve_repo_track(sysforge_toml.get("build", {})),
        min_fetch_interval_ms=aur_cfg.get("min_fetch_interval_ms", 500),
        rate_limit_abort_s=aur_cfg.get("rate_limit_abort_s", 120.0),
        fetch_timeout=fetch_timeout,
        clone_timeout=clone_timeout,
    )

    if offline and not cleansrc:
        return {}

    reqs: list[SyncRequest] = []
    seen_dirs: set[str] = set()
    for pkgbase in sorted(pkgbase_map):
        entry = pkgbase_entry[pkgbase]
        source = entry.get("source", "aur")
        # Pacman-class repo packages skip source sync entirely — their
        # upgrade detection runs through ``checkupdates_map`` in Phase 3
        # and the upgrade itself is dispatched as one ``sudo pacman -Syu``
        # after the source-build loop. Avoids hundreds of pkgctl/git
        # fetches for packages that ultimately follow the pacman path.
        if entry.get("repo_class") == "pacman":
            continue
        # VCS packages without ``--devel`` are skipped at the build step
        # (action ``DEVEL``), so source sync — including ``--cleansrc``
        # purge + re-clone — is wasted work. Filter them out here so the
        # progress tracker, status summary, and ``purge_src`` never touch
        # ``-git`` / ``-svn`` / ``-hg`` / ``-bzr`` trees unless the user
        # explicitly asked to rebuild them.
        if _is_vcs(pkgbase) and not force_devel:
            continue
        pkgbuild_dir = Path(entry["pkgbuild_dir"])
        resolved = str(pkgbuild_dir)
        if resolved in seen_dirs:
            continue
        seen_dirs.add(resolved)
        reqs.append(SyncRequest(
            pkgbase=pkgbase, pkgbuild_dir=pkgbuild_dir, source=source,
            # A coexist ``-sysforge`` rename tracks the renamed pkgbase but
            # pacman's sync-DB only knows the stock upstream base; pass it so
            # the repo pin queries the right name (2.1.0-B12).
            sync_db_name=entry.get("origin_pkgbase"),
            pkgnames=tuple(pkgbase_map[pkgbase]),
        ))

    # Prime the RPC batch once so every subsequent request() can hit the
    # short-circuit path. Without this the scheduler only runs _ensure_rpc
    # inside sync_many(), and the per-request loop below would fetch every
    # package on every run.
    aur = [r for r in reqs if r.source in ("aur", "git")]
    if aur:
        scheduler._ensure_rpc([r.pkgbase for r in aur],
                              members={r.pkgbase: r.pkgnames for r in aur})

    from sysforge.ui import progress as _ui_progress
    results: dict[str, SyncResult] = {}
    with _ui_progress.tracker(len(reqs), "source sync") as _tick:
        failed = 0
        for req in reqs:
            _tick(req.pkgbase)
            result = results[req.pkgbase] = scheduler.request(req)
            # A blocking status counts as failed on the bar's tally (4.0.0-F2).
            failed += result.status in _SYNC_BLOCKING_STATUSES
            _tick.tally(len(results) - failed, failed)

    # Summarise per-status counts once at INFO for operator visibility.
    by_status: dict[str, int] = {}
    for r in results.values():
        by_status[r.status] = by_status.get(r.status, 0) + 1
    if by_status:
        _log.info("source sync: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(by_status.items())))

    scheduler.close()

    sync_failures: dict[str, tuple[str, str]] = {}
    for pkgbase, result in results.items():
        if result.status in _SYNC_BLOCKING_STATUSES:
            sync_failures[pkgbase] = (result.status, result.error or result.status)
        elif result.status == STATUS_DIVERGED:
            # Divergence is not a hard failure: local PKGBUILD is kept; build
            # proceeds against it. Surface as a warning, not a blocker.
            _log.warn(
                f"{pkgbase}: {result.error or 'divergent upstream'}; "
                "build will use the local PKGBUILD; rerun with --cleansrc "
                "to discard local edits and re-clone"
            )
    return sync_failures
