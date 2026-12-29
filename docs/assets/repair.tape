# repair.tape -- the README's first recording: an upgrade removes a library that
# a package from the AUR needs, the hook names it, and `sysforge repair` fixes it.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/repair.gif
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
Set WaitTimeout 60s

Hide
Type "podman exec -it -u demo -w /home/demo $DEMO_CONTAINER bash" Enter
Sleep 1s
Type ". ~/stage.sh repair" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
Show

Sleep 500ms
Type "sudo pacman -Syu" Sleep 300ms Enter
Wait+Screen /Proceed with installation/
Sleep 800ms
Enter
Wait+Line /^\$ ?$/
Sleep 5s
Type "demo-player" Sleep 300ms Enter
Sleep 3s
Ctrl+L
Type "sysforge repair" Sleep 400ms Enter
Wait+Screen /\[[yY]\/[nN]\]/
Sleep 2500ms
Type "y" Enter
Wait+Line /^\$ ?$/
Sleep 2s
Type "demo-player" Sleep 300ms Enter
Sleep 4s
