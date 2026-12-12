"""
test_kbuild_progress.py — the kernel build's percentage on the progress bar.

Kbuild prints one `  CC      path` line per step but never a total, so the
total is the median of the step counts recorded by the last builds.
"""
import pytest

from sysforge.primitives import kbuild_progress
from sysforge.primitives import progress_hooks


@pytest.fixture
def details(monkeypatch):
    """Every heartbeat detail the counter sends, in order."""
    seen: list[str] = []

    class _Hooks:
        def heartbeat(self, detail):
            seen.append(detail)

    monkeypatch.setattr(progress_hooks, "hooks", lambda: _Hooks())
    return seen


@pytest.mark.parametrize("line", [
    "  CC      init/main.o",
    "  CC [M]  drivers/gpu/drm/amd/amdgpu/amdgpu_drv.o",
    "  LD [M]  fs/btrfs/btrfs.ko",
    "  AR      lib/lib.a",
    "  HOSTCC  scripts/basic/fixdep",
    "  OBJCOPY arch/x86/boot/setup.bin",
    "  MODPOST Module.symvers",
    "  RUSTC L rust/core.o",
])
def test_kbuild_quiet_lines_are_steps(line):
    assert kbuild_progress.is_step(line)


@pytest.mark.parametrize("line", [
    "",
    "==> Starting build()...",
    "  -> Applying patch 0001-foo.patch...",
    "make[1]: Entering directory '/home/u/builds/linux/src/linux'",
    "drivers/foo.c:12:3: warning: unused variable 'x' [-Wunused-variable]",
    "   12 |   int x;",
    "  CC",
    "  cc      init/main.o",
    "CC      init/main.o",
    "  Setting version...",
])
def test_other_build_output_is_not_a_step(line):
    assert not kbuild_progress.is_step(line)


def test_feed_is_a_no_op_until_counting(details):
    kbuild_progress.feed("  CC      init/main.o")
    assert details == []


def test_counts_steps_as_a_percentage_of_the_expected_total(details):
    with kbuild_progress.counting(200) as counter:
        for i in range(100):
            kbuild_progress.feed(f"  CC      obj{i}.o")
            kbuild_progress.feed("noise that is not a step")
    assert counter.count == 100
    assert details[-1] == "kbuild 50%"
    # One detail per whole percent (0% at the first step), not one per line.
    assert len(details) == len(set(details)) == 51


def test_a_build_past_its_estimate_holds_at_99(details):
    with kbuild_progress.counting(10):
        for i in range(25):
            kbuild_progress.feed(f"  CC      obj{i}.o")
    assert details[-1] == "kbuild 99%"


def test_with_no_history_it_counts_the_steps(details):
    with kbuild_progress.counting(None) as counter:
        for i in range(250):
            kbuild_progress.feed(f"  CC      obj{i}.o")
    assert counter.count == 250
    assert details == ["kbuild 100 steps", "kbuild 200 steps"]


def test_counting_stops_when_the_build_raises(details):
    with pytest.raises(RuntimeError), kbuild_progress.counting(10):
        raise RuntimeError("build failed")
    kbuild_progress.feed("  CC      init/main.o")
    assert details == []


def test_expected_is_the_median_of_the_last_five_counts(tmp_path):
    assert kbuild_progress.expected(tmp_path, "linux-custom") is None
    for n in (100, 30000, 31000, 32000, 33000, 34000):
        kbuild_progress.record(tmp_path, "linux-custom", n)
    # The oldest (100) fell out of the ring; one incremental build among five
    # does not move the median far.
    kbuild_progress.record(tmp_path, "linux-custom", 500)
    assert kbuild_progress.expected(tmp_path, "linux-custom") == 32000
    assert kbuild_progress.expected(tmp_path, "linux-other") is None


def test_a_build_with_no_steps_is_not_recorded(tmp_path):
    kbuild_progress.record(tmp_path, "linux-custom", 0)
    assert not (tmp_path / kbuild_progress.FILENAME).exists()


def test_record_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    kbuild_progress.record(blocker / "state", "linux-custom", 10)  # not a dir


def test_a_corrupt_file_is_no_history(tmp_path):
    (tmp_path / kbuild_progress.FILENAME).write_text("not = [toml")
    assert kbuild_progress.expected(tmp_path, "linux-custom") is None
