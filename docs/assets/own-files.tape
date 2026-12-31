# own-files.tape -- the recording in "Your own scripts, units and hooks": a script is
# adopted, something changes it, the change is shown, and the managed copy is put back.
# Render with `make demo-gif`, which starts the container this tape drives.

Output docs/assets/own-files.gif
Require podman

Set Shell "bash"
Set FontFamily "Fira Code"
Set FontSize 15
Set Width 1200
Set Height 480
Set Padding 24
Set Theme "GitHub Dark"
Set TypingSpeed 35ms
Set Framerate 20
Set WaitTimeout 60s

Hide
Type "podman exec -it -u demo -w /home/demo $DEMO_CONTAINER bash" Enter
Sleep 1s
Type ". ~/stage.sh own-files" Enter
Wait+Line /^\$ ?$/
Sleep 500ms
Show

Sleep 500ms
Type "sysforge artifact adopt ~/.local/bin/backup.sh" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 3s
Type "sed -i 's/rsync -a/rsync -a --delete/' ~/.local/bin/backup.sh" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 2s
Type "sysforge artifact diff backup.sh" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 5s
Type "sysforge artifact deploy backup.sh --force" Sleep 400ms Enter
Wait+Line /^\$ ?$/
Sleep 4s
