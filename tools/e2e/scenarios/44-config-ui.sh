# shellcheck shell=bash
# The progress bar comes back once a full-screen config UI closes (4.0.1-F6).
# A stand-in for the kernel's nconfig runs in an interactive build on a real
# terminal; script(1) keeps the raw stream, since what is checked is where on
# the screen the bar is drawn.
# start: ready

ui=$(stage_pkg e2e-ui)
raw=~/e2e/config-ui.raw

step "an interactive build opens a full-screen UI, then compiles"
# pacman's question comes after the UI: a later prompt still reaches the user.
answer 'press s to save' 's' 'Proceed with installation\?' 'y\n' -- \
    env -u CI -u NO_COLOR TERM=xterm-256color \
    script -qefc "sysforge build $ui --interactive" "$raw"
assert_installed e2e-ui
assert_no_sentinel

step "the UI had the whole screen, and the compile one row less"
python3 - "$raw" <<'PY' || fail "the progress bar did not come back after the UI closed"
import re
import sys

raw = open(sys.argv[1], "rb").read()
opened, closed = raw.index(b"\x1b[?1049h"), raw.rindex(b"\x1b[?1049l")
before = int(re.search(rb"rows before: (\d+)", raw).group(1))
after = int(re.search(rb"rows after: (\d+)", raw).group(1))
assert after == before - 1, f"rows went {before} -> {after}"

# The prefix may be coloured, so allow colour codes around its two parts.
sgr = rb"(?:\x1b\[[0-9;]*m)*"
bar = re.compile(rb"\x1b\[%d;1H\x1b\[2K" % before
                 + sgr + rb"\[SYSFORGE\]" + sgr + rb"\[PROGRESS\]")
assert not bar.search(raw[opened:closed]), "the bar was drawn over the UI"
rest = raw[closed:raw.index(b"compile step 3")]
assert b"\x1b[1;%dr" % after in rest, "the bottom row was not reserved"
assert bar.search(rest), "the bar was not drawn on the bottom row"
PY

step "leave nothing for the scenarios sharing this system"
# In CI they run on one system: left installed, the next profile change would
# rebuild e2e-ui, and its UI would wait for a key nobody presses.
sysforge uninstall --yes e2e-ui </dev/null
assert_not_installed e2e-ui
[[ -z $(state_get e2e-ui build_mode) ]] || fail "uninstall left e2e-ui's record"
