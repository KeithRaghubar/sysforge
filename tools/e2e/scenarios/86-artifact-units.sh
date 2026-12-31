# shellcheck shell=bash
# An adopted systemd unit, removed and put back: systemd is told each time, and
# the user is told the unit is still disabled (4.2.0-B22, B23). A drop-in is
# managed beside it without touching the unit (4.2.0-F14), and both can be put
# back once the state directory is gone (4.2.0-F13).
# start: ready
# needs: systemd

step "a removed unit is unloaded, stays removed under deploy --all, and says it was enabled"
unit=/etc/systemd/system/e2e-unit.service
printf '[Service]\nExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n' \
    | sudo tee "$unit" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable e2e-unit.service
sysforge artifact adopt "$unit" </dev/null
sysforge artifact remove e2e-unit.service </dev/null
[[ $(systemctl show -P LoadState e2e-unit.service) == not-found ]] \
    || fail "systemd still has the removed unit loaded"
sysforge artifact deploy --all </dev/null
[[ ! -e $unit ]] || fail "deploy --all put back a removed unit"
output_has 'enable --now e2e-unit.service' sysforge artifact deploy e2e-unit.service </dev/null \
    || fail "deploy did not say the unit was enabled before"

step "a drop-in is found, and removing it leaves its unit enabled"
sudo systemctl enable e2e-unit.service
drop=$unit.d/override.conf
sudo mkdir "$unit.d"
printf '[Service]\nEnvironment=E2E=1\n' | sudo tee "$drop" >/dev/null
sudo systemctl daemon-reload
output_has "$drop" sysforge artifact list --unmanaged </dev/null \
    || fail "the drop-in was not discovered"
sysforge artifact adopt "$drop" </dev/null
sysforge artifact remove e2e-unit.service.d/override.conf </dev/null
[[ $(systemctl show -P Environment e2e-unit.service) == "" ]] \
    || fail "systemd still applies the removed drop-in"
[[ $(systemctl is-enabled e2e-unit.service) == enabled ]] \
    || fail "removing a drop-in disabled its unit"
sysforge artifact deploy e2e-unit.service.d/override.conf </dev/null
[[ $(systemctl show -P Environment e2e-unit.service) == E2E=1 ]] \
    || fail "systemd does not apply the deployed drop-in"

step "with the registry gone, the kept copies are offered back, and only on request"
sudo rm -r "$unit.d"
sudo rm "$STATE_DIR/artifacts.toml"
output_has saved sysforge artifact list </dev/null || fail "the kept drop-in is not listed as saved"
sysforge artifact deploy --all </dev/null
[[ ! -e $drop ]] || fail "deploy --all wrote a saved file without asking"
sysforge artifact deploy e2e-unit.service.d/override.conf </dev/null
[[ -e $drop ]] || fail "the saved drop-in was not put back"
sysforge artifact remove e2e-unit.service.d/override.conf --purge </dev/null
sysforge artifact deploy e2e-unit.service </dev/null
sysforge artifact remove e2e-unit.service --purge </dev/null
assert_no_sentinel
