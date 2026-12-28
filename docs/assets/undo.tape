# undo.tape -- the recording in "What SysForge touches": a repo package goes back to
# the repo's build, an AUR build stops being maintained, and then it's removed.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/undo.gif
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
Type ". ~/stage.sh undo" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
Show

Sleep 500ms
Type "sysforge revert-to-stock tree" Sleep 400ms Enter
Wait+Screen /\[[yY]\/[nN]\]/
Sleep 2s
Type "y" Enter
Wait+Line /^\$ ?$/
Sleep 3s
Ctrl+L
Type "sysforge state forget cbonsai" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
Ctrl+L
Type "sysforge uninstall cbonsai" Sleep 400ms Enter
Wait+Screen /\[[yY]\/[nN]\]/
Sleep 2s
Type "y" Enter
Wait+Line /^\$ ?$/
Sleep 3s
