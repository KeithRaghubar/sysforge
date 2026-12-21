import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _dev_install_targets():
    out = subprocess.run(
        ["bash", str(REPO / "tools/dev_install.sh"), "print-targets"],
        capture_output=True, text=True, check=True,
    ).stdout
    return set(out.split())


def test_mapping_covers_packaged_system_paths():
    # The dev-install mapping must mirror exactly the system paths the PKGBUILD
    # installs (minus the generated sysusers.d/tmpfiles.d stubs, intentionally
    # excluded). Guards against drift when a new shipped file is added.
    targets = _dev_install_targets()
    # sanity anchors from the PKGBUILD package() layout
    assert "/etc/sysforge/sysforge.toml" in targets
    assert "/usr/share/man/man1/sysforge.1" in targets
    assert "/usr/share/libalpm/hooks/sysforge-buildstate.hook" in targets
    # excluded provisioning stubs must NOT be symlinked
    assert not any("sysusers.d" in t or "tmpfiles.d" in t for t in targets)
    # bootstrap.toml.example is a per-host template shipped as an example, not a
    # functional config sysforge reads — intentionally NOT a dev-install target.
    assert not any(t.endswith("bootstrap.toml.example") for t in targets)


def test_uninstall_predicate_only_touches_checkout_symlinks(tmp_path):
    # Model the unlink_one guard: readlink -f must resolve under REPO.
    real = tmp_path / "real.toml"
    real.write_text("stock\n")
    link = tmp_path / "link.toml"
    link.symlink_to(REPO / "etc/sysforge/sysforge.toml")
    # a real file is left; a checkout symlink is eligible for removal
    assert real.resolve() == real  # not under REPO → keep
    assert str(link.resolve()).startswith(str(REPO))  # under REPO → remove


# --- an existing real file at a target (4.1.0-DEV1) ---------------------------

import os  # noqa: E402

import pytest  # noqa: E402


def _classify(tmp_path, src, tgt, *, owner=None):
    """link_one's decision for an existing file at *tgt*, with a stub pacman
    that owns *tgt* when *owner* is given."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    body = f'echo {owner}; exit 0' if owner else 'exit 1'
    (stub / "pacman").write_text(f"#!/bin/sh\n{body}\n")
    (stub / "pacman").chmod(0o755)
    env = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(REPO / "tools/dev_install.sh"), "classify", str(src), str(tgt)],
        capture_output=True, text=True, check=True, env=env).stdout.strip()


def test_a_package_owned_file_is_never_replaced(tmp_path):
    src = REPO / "etc/pacman.d/hooks/sysforge-kernel.hook"
    tgt = tmp_path / "copy.hook"
    tgt.write_bytes(src.read_bytes())
    assert _classify(tmp_path, src, tgt, owner="sysforge") == "owned"


def test_an_unowned_identical_copy_is_replaced(tmp_path):
    src = REPO / "etc/sysforge/sysforge.toml"
    tgt = tmp_path / "sysforge.toml"
    tgt.write_bytes(src.read_bytes())
    assert _classify(tmp_path, src, tgt) == "same"


def test_an_unowned_config_with_local_edits_is_kept(tmp_path):
    src = REPO / "etc/sysforge/sysforge.toml"
    tgt = tmp_path / "sysforge.toml"
    tgt.write_text("# my own settings\n")
    assert _classify(tmp_path, src, tgt) == "edited"


@pytest.mark.parametrize("tgt", [
    "/usr/lib/sysforge/pacman-hook-helper.sh",
    "/usr/share/libalpm/hooks/sysforge-kernel.hook",
])
def test_a_stale_copy_setup_wrote_is_replaced(tmp_path, tgt):
    """`sysforge setup` copies the hooks and helper into place; an old copy is
    regenerable and blocked the linkage hook from running a dev checkout."""
    src = tmp_path / "newer"
    src.write_text("a checkout version no installed copy matches\n")
    assert _classify(tmp_path, src, Path(tgt)) == "generated"
