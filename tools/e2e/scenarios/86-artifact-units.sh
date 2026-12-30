# shellcheck shell=bash
# An adopted systemd unit, removed and put back: systemd is told each time, and
# the user is told the unit is still disabled (4.2.0-B22, B23).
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
sysforge artifact remove e2e-unit.service --purge </dev/null
assert_no_sentinel
