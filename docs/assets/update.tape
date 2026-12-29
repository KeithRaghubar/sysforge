# update.tape -- the getting-started guide's recording: `sysforge update` finds a
# newer version, shows the change, asks once and rebuilds the package.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/update.gif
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
Type ". ~/stage.sh update" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
Show

Sleep 500ms
Type "pacman -Q cbonsai" Sleep 300ms Enter
Sleep 1500ms
Type "sysforge update" Sleep 400ms Enter
Wait+Screen /\[a\]ccept/
Sleep 1500ms
Type "v"
Sleep 3s
Type "q"
Wait+Screen /\[a\]ccept/
Sleep 1s
Type "a"
Wait+Screen /Proceed\?/
Sleep 3s
Type "y" Enter
Wait+Line /^\$ ?$/
Sleep 3s
Type "pacman -Q cbonsai" Sleep 300ms Enter
Sleep 3s
