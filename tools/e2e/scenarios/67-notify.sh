# shellcheck shell=bash
# The desktop notification for a broken package, and its repair built in the
# background (4.2.0-F4, F5). The container has no user session, so the units
# are verified and what they run is run by hand, with a `busctl` that logs the
# notification it is asked to send.
# start: ready

git_e2e() { git -c user.name=e2e -c user.email=e2e@localhost "$@"; }

install_lib() {
    local dir
    dir=$(stage_pkg e2e-sflib)
    sed -i "s/^_so=.*/_so=$1/; s/^pkgver=.*/pkgver=$1.0/" "$dir/PKGBUILD"
    (cd "$dir" && makepkg -f --noconfirm </dev/null)
    sudo pacman -U --noconfirm "$dir"/e2e-sflib-"$1".0-1-*.pkg.tar.* >/dev/null 2>&1
}

mkdir -p ~/fake
printf '#!/bin/sh\nprintf "%%s\\n" "$@" >>~/fake/log\n' >~/fake/busctl
chmod +x ~/fake/busctl
notify() {
    : >~/fake/log
    PATH=~/fake:$PATH /usr/lib/sysforge/notify-helper.sh notify "$@"
    cat ~/fake/log
}

step "the units are valid and enabled for every user"
units=/usr/lib/systemd/user
XDG_RUNTIME_DIR=$(mktemp -d) systemd-analyze verify --user --man=no "$units"/sysforge-*
for unit in sysforge-notify.path sysforge-notify-login.service; do
    [[ -e $units/default.target.wants/$unit ]] || fail "$unit is not enabled"
done

step "nothing is broken: no notification"
app=$(stage_pkg e2e-sfapp)
(cd "$app" && git init -q && git_e2e add -A && git_e2e commit -qm init)
install_lib 1
answer 'a\]ccept' 'a' -- sysforge build "$app" -si
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run"
[[ -z $(notify; notify --login) ]] || fail "a notification with nothing broken"

step "a broken package is named with its repair, and only once per event"
install_lib 2
out=$(notify)
grep -q 'broke e2e-sfapp' <<<"$out" || fail "the notification did not name e2e-sfapp: $out"
grep -q 'sysforge repair' <<<"$out" || fail "the notification gave no repair"
[[ -n $(notify --login) ]] || fail "no notification at login while it is still broken"

step "the repair is built without installing anything"
before=$(stat -c %Y /usr/bin/e2e-sfapp)
/usr/lib/sysforge/notify-helper.sh prepare </dev/null
[[ $(stat -c %Y /usr/bin/e2e-sfapp) == "$before" ]] || fail "--prepare installed the package"
notify --prepared | grep -q 'repair of e2e-sfapp is ready' || fail "the finished repair was not announced"

step "repair installs that build, without compiling"
out=$(sysforge repair --yes </dev/null 2>&1) || fail "repair failed: $out"
echo "$out"
grep -q 'already built in the background' <<<"$out" || fail "repair did not use the prepared build"
[[ $(e2e-sfapp) == 42 ]] || fail "the prepared repair does not run"
assert_recorded e2e-sfapp
[[ -z $(notify --login) ]] || fail "a notification after the repair"

step "a source that changed since its review is not prepared"
sed -i 's/^pkgdesc=.*/pkgdesc="changed"/' "$app/PKGBUILD"
(cd "$app" && git_e2e commit -qam change)
install_lib 3
expect_exit 1 sysforge repair --prepare </dev/null
sudo sed -i 's/^notify = .*/notify = "prepare"/' /etc/sysforge/sysforge.toml
notify --login | grep -q 'changed since you last reviewed' || fail "the reason was not given"

step "notify = \"off\" silences it"
sudo sed -i 's/^notify = .*/notify = "off"/' /etc/sysforge/sysforge.toml
[[ -z $(notify --login) ]] || fail "a notification with notify = \"off\""
assert_no_sentinel
