# symbols.tape -- the README and drift guide's recording of a dropped symbol:
# a library rebuilt at the same version and soname breaks a program, doctor
# names the symbol, and a rebuild fixes it.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/symbols.gif
Require podman

Set Shell "bash"
Set FontFamily "Fira Code"
Set FontSize 15
Set Width 1200
Set Height 640
Set Padding 24
Set Theme "GitHub Dark"
Set TypingSpeed 35ms
Set Framerate 20
Set WaitTimeout 3m

# Off camera: install the library, build the plugin against it, then rebuild
# the library so that it no longer exports its std::string copies.
Hide
Type "podman exec -it -u demo -w /home/demo $DEMO_CONTAINER bash" Enter
Sleep 1s
Type "cd ~/demo-pkgs/demo-render && makepkg -fi --noconfirm && cd .. && sysforge build ./demo-plugin -si && demo-app && PS1='built> '" Enter
Wait+Line /^built> ?$/
Type "cd demo-render && sed -i 's/^_std=1/_std=0/' PKGBUILD && makepkg -fi --noconfirm && cd .. && PS1='dropped> '" Enter
Wait+Line /^dropped> ?$/
Type "PS1='$ '; clear" Enter
Sleep 1s
Show

Sleep 500ms
Type "pacman -Q demo-render   # just rebuilt: same version, same soname" Sleep 300ms Enter
Sleep 2s
Type "demo-app" Sleep 300ms Enter
Wait+Screen /symbol lookup error/
Sleep 3s
Type "sysforge doctor pkg demo-plugin --abi --shallow" Sleep 400ms Enter
Wait+Screen /undefined versioned symbol/
Wait+Line /^\$ ?$/
Sleep 6s
Type "clear" Enter
Type "sysforge build ./demo-plugin --rebuild -si" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 1500ms
Type "demo-app" Sleep 300ms Enter
Wait+Screen /window opened/
Sleep 1500ms
Type "sysforge doctor pkg demo-plugin --abi --shallow" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
