# shellcheck shell=bash
# User-authored scripts under management: discovered, adopted (by name, and
# by review), edited in the managed copy, deployed back to the live file, then
# removed. In its own container it is the user's first session with nothing
# built, so the first registry write provisions the state directory itself
# (3.5.0-B142).
# start: ready

live=~/.local/bin/e2e-tool
other=~/.local/bin/e2e-other
mkdir -p ~/.local/bin
printf '#!/bin/sh\necho e2e\n' | tee "$live" >"$other"
chmod +x "$live" "$other"

step "the unmanaged script is discovered"
output_has e2e-tool sysforge artifact list --unmanaged </dev/null \
    || fail "artifact list --unmanaged did not find e2e-tool"

step "adopt it"
sysforge artifact adopt "$live" --class script </dev/null
output_has e2e-tool sysforge artifact list </dev/null || fail "e2e-tool is not managed"

step "review adopts what is left"
sysforge artifact review --all </dev/null
output_has e2e-other sysforge artifact list </dev/null || fail "artifact review --all did not adopt e2e-other"

step "edit the managed copy, then deploy it"
editor=~/e2e/append-line.sh
mkdir -p ~/e2e
# shellcheck disable=SC2016  # $1 belongs to the script being written
printf '#!/bin/sh\necho "# edited" >>"$1"\n' >"$editor"
chmod +x "$editor"
EDITOR=$editor sysforge artifact edit e2e-tool </dev/null
if grep -q '# edited' "$live"; then
    fail "edit changed the live file before deploy"
fi
output_has '+# edited' sysforge artifact diff e2e-tool </dev/null \
    || fail "artifact diff did not show the pending edit"
sysforge artifact deploy e2e-tool </dev/null
grep -q '# edited' "$live" || fail "deploy did not write the edit to the live file"

step "a root-owned script is deployed and removed with sudo, and keeps its permissions"
rootscript=/usr/local/bin/e2e-root
printf '#!/bin/sh\necho root\n' | sudo tee "$rootscript" >/dev/null
sudo chmod 750 "$rootscript"
sudo chgrp "$(id -gn)" "$rootscript"
sysforge artifact adopt "$rootscript" --class script </dev/null
EDITOR=$editor sysforge artifact edit e2e-root </dev/null
sysforge artifact deploy e2e-root </dev/null
sudo grep -q '# edited' "$rootscript" || fail "deploy did not write the root-owned script"
[[ $(sudo stat -c %a "$rootscript") == 750 ]] || fail "deploy changed the script's permissions"

step "a new system with the same home offers the copies back (4.2.0-F13)"
rm "$live"
mv "$STATE_DIR/artifacts.toml" ~/e2e/artifacts.toml
output_has saved sysforge artifact list </dev/null || fail "the kept copy is not listed as saved"
# e2e-root is not readable by this user, so it can't be told apart from a
# different file: --all refuses it and exits 1.
sysforge artifact deploy --all </dev/null && fail "deploy --all did not refuse the unreadable script"
[[ ! -e $live ]] || fail "deploy --all wrote a saved file without asking"
sysforge artifact deploy e2e-tool </dev/null
grep -q '# edited' "$live" || fail "the saved copy was not put back"
[[ -x $live ]] || fail "the restored script is not executable"

step "remove it from the live system and from management"
sysforge artifact remove e2e-tool --purge </dev/null
[[ ! -e $live ]] || fail "artifact remove left the live file"
if output_has e2e-tool sysforge artifact list </dev/null; then
    fail "e2e-tool is still managed"
fi

step "stop managing a script, leaving the live file"
sysforge artifact unadopt e2e-other </dev/null
[[ -x $other ]] || fail "unadopt touched the live file"
output_has "$other" sysforge artifact list --unmanaged </dev/null \
    || fail "e2e-other is not listed as unmanaged"
output_has "No candidates to review" sysforge artifact review </dev/null \
    || fail "review offered back an unadopted script"
rm -f "$other"
sysforge artifact remove e2e-root --purge --force </dev/null
[[ ! -e $rootscript ]] || fail "artifact remove left the root-owned script"
assert_no_sentinel
