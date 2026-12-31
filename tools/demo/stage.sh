# shellcheck shell=bash
# stage.sh -- sourced off camera at the start of a recording (docs/assets/*.tape):
# prepares the scenario named by $1, then sets the prompt and clears the screen.
#
# The space after the prompt's `$` says how many commands have finished, by a
# background too close to the theme's to see. add_steps.py reads it from the
# frames to know which step to highlight, since a tape waits for real commands
# and has no fixed times. A tape clears the screen with Ctrl+L, which doesn't count.

demo=~/demo-pkgs

# with_makepkg PKG: build and install it the way another AUR helper does.
with_makepkg() { (cd "$demo/$1" && makepkg -fi --noconfirm); }

# from_the_aur: demo-player, installed that way, with its source where sysforge
# keeps AUR checkouts (a real AUR package would be cloned there).
from_the_aur() { with_makepkg demo-render && with_makepkg demo-player && mkdir -p ~/src && mv "$demo/demo-player" ~/src/; }

# offer_new_render: put demo-render 2.0, whose soname is new, in a local repo,
# so that a plain `pacman -Syu` upgrades it and removes the old library.
offer_new_render() {
    (cd "$demo/demo-render" && sed -i 's/^_so=.*/_so=2/; s/^pkgver=.*/pkgver=2.0/' PKGBUILD && makepkg -f)
    sudo install -Dm644 -t /srv/demo "$demo"/demo-render/demo-render-2.0-1-*.pkg.tar.zst
    sudo repo-add -q /srv/demo/demo.db.tar.gz /srv/demo/*.pkg.tar.zst
    printf '[demo]\nSigLevel = Never\nServer = file:///srv/demo\n' | sudo tee -a /etc/pacman.conf
}

case ${1:-} in
    repair)
        from_the_aur && offer_new_render ;;
    checks)
        from_the_aur && offer_new_render
        sudo pacman -Syu --noconfirm
        mv "$demo/demo-plugin" ~/src/
        sed -i 's/demo_render(/demo_rendr(/' ~/src/demo-plugin/plugin.cpp
        sysforge build demo-plugin </dev/null ;;
    update)
        # One release behind the AUR, from another tool.
        mkdir -p ~/src && git clone -q https://aur.archlinux.org/cbonsai.git ~/src/cbonsai
        git -C ~/src/cbonsai reset -q --hard HEAD~1
        (cd ~/src/cbonsai && makepkg -si --noconfirm) ;;
    symbols)
        # The plugin takes a std::string function from the library, which is
        # then rebuilt without its copies at the same version.
        with_makepkg demo-render && mkdir -p ~/src && mv "$demo/demo-plugin" ~/src/
        sysforge build demo-plugin -si </dev/null
        sed -i 's/^_std=1/_std=0/' "$demo/demo-render/PKGBUILD"
        with_makepkg demo-render ;;
    inspect)
        sysforge build cbonsai -si --no-review </dev/null ;;
    drift)
        # Built with the default profile, which then changes. The tape accepts
        # the review, so that the rebuild has nothing new to ask about.
        sysforge build cbonsai -si
        sudo sed -i 's/^profile = "standard"/profile = "optimized"/' /etc/sysforge/profiles.toml ;;
    own-files)
        mkdir -p ~/.local/bin
        printf '#!/bin/sh\n# Copy my documents to the backup disk.\nrsync -a ~/Documents/ /mnt/backup/\n' > ~/.local/bin/backup.sh
        chmod +x ~/.local/bin/backup.sh ;;
    undo)
        sysforge build tree -si --force </dev/null
        sysforge build cbonsai -si --no-review </dev/null ;;
esac

_steps=-1
_mark() {
    _steps=$((_steps + 1))
    PS1="\$\[\e[48;2;16;18;$((26 + 2 * _steps))m\] \[\e[0m\]"
}
PROMPT_COMMAND=_mark
cd ~ || return
clear
