# checks.tape -- the everyday-commands guide's recording: which check to run for a
# program that won't start and for a build that failed.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/checks.gif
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
Type ". ~/stage.sh checks" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
Show

Sleep 500ms
Type "sysforge doctor pkg demo-player --abi --shallow   # it won't start" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 5s
Ctrl+L
Type "sysforge state failed   # what did not build" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
Ctrl+L
Type "sysforge log demo-plugin | tail -15   # and why" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
