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
Set WaitTimeout 90s

Hide
Type "podman exec -it -u demo -w /home/demo $DEMO_CONTAINER bash" Enter
Sleep 1s
Type ". ~/stage.sh symbols" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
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
Ctrl+L
Type "sysforge repair demo-plugin" Sleep 400ms Enter
Wait+Screen /\[[yY]\/[nN]\]/
Sleep 2s
Type "y" Enter
Wait+Line /^\$ ?$/
Sleep 1500ms
Type "demo-app" Sleep 300ms Enter
Wait+Screen /window opened/
Sleep 4s
