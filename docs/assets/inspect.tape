# inspect.tape -- the everyday-commands guide's recording: what a package was
# built with, whether update would rebuild it, and how to stop maintaining it.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/inspect.gif
Require podman

Set Shell "bash"
Set FontFamily "Fira Code"
Set FontSize 15
Set Width 1200
Set Height 540
Set Padding 24
Set Theme "GitHub Dark"
Set TypingSpeed 35ms
Set Framerate 20
Set WaitTimeout 3m

# Off camera: build a package to look at.
Hide
Type "podman exec -it -u demo -w /home/demo $DEMO_CONTAINER bash" Enter
Sleep 1s
Type "sysforge build cbonsai -si" Enter
Wait+Screen /\[a\]ccept/
Type "a"
Wait+Line /\$ ?$/
Type "PS1='$ '; clear" Enter
Sleep 1s
Show

Sleep 500ms
Type "sysforge resolve cbonsai --show-flags   # which profile, and why" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
Type "clear" Enter
Type "sysforge update --dry-run   # would it be rebuilt?" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 3500ms
Type "clear" Enter
Type "sysforge state forget cbonsai   # keep the build, stop maintaining it" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 3s
Type "sysforge state list" Sleep 300ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
