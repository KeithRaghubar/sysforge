#!/usr/bin/env bash
# compare-demo.sh -- play re-recorded terminal recordings beside the committed ones.
#
# Usage: compare-demo.sh [TAPE...]   (default: every recording that changed)
#        REF=<commit>                (what to compare with, default HEAD)
#
# Every `make demo-gif` run changes every file (dates, build times, package
# versions), so only a person can tell whether a recording's content moved. This
# writes one page with both versions under shared controls and opens it. A browser
# can't pause or seek a GIF, so the page plays MP4 copies; the GIFs are untouched.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
ref=${REF:-HEAD}
cd "$repo"

if ! command -v ffmpeg >/dev/null; then
    echo "compare-demo: ffmpeg is not installed (sudo pacman -S ffmpeg)" >&2
    exit 1
fi
if ! git rev-parse -q --verify "$ref^{commit}" >/dev/null; then
    echo "compare-demo: $ref is not a commit" >&2
    exit 1
fi

paths=()
for tape in "$@"; do
    paths+=("docs/assets/$(basename "$tape" .tape).gif")
done
[[ ${#paths[@]} -gt 0 ]] || paths=('docs/assets/*.gif')

mapfile -t gifs < <(git diff --name-only --diff-filter=M "$ref" -- "${paths[@]}")
if [[ ${#gifs[@]} -eq 0 ]]; then
    echo "compare-demo: no recording differs from $ref"
    exit 0
fi

# Left in place for the browser; /tmp is cleared at boot.
out=$(mktemp -d -t sysforge-demo-compare.XXXXXX)
mkdir "$out/old" "$out/new"

to_mp4() {
    ffmpeg -v error -nostdin -y -i "$1" -c:v libx264 -crf 12 -preset fast \
        -pix_fmt yuv420p -g 10 "$2"
}

names=()
for gif in "${gifs[@]}"; do
    name=$(basename "$gif" .gif)
    git show "$ref:$gif" > "$out/old.gif"
    to_mp4 "$out/old.gif" "$out/old/$name.mp4"
    to_mp4 "$gif" "$out/new/$name.mp4"
    names+=("$name")
done
rm -f "$out/old.gif"

page=$out/index.html
{
    cat <<'HTML'
<!doctype html>
<meta charset="utf-8">
<title>Recordings: old and new</title>
<style>
body { background: #181818; color: #ddd; font: 15px sans-serif; margin: 12px; }
.row { display: flex; gap: 8px; }
.row div { flex: 1; min-width: 0; }
video { width: 100%; }
button { font-size: 15px; margin: 2px; padding: 4px 10px; }
.on { background: #6cf; }
#seek { width: 100%; }
</style>
<div id="tabs"></div>
<div>
  <button id="play">Play/pause</button> <button id="restart">Restart</button>
  <label>Speed <select id="speed"><option>0.5<option selected>1<option>2<option>4</select></label>
  <span id="time"></span>
</div>
<input id="seek" type="range" min="0" step="0.05" value="0">
<div class="row">
  <div>OLD (committed)<video id="a" muted playsinline></video></div>
  <div>NEW (working tree)<video id="b" muted playsinline></video></div>
</div>
<p>Space: play/pause. Left/right: step 0.5s. Up/down: previous/next recording.
Click a video to open it full size.</p>
<script>
HTML
    printf 'const names = "%s".split(" ");\n' "${names[*]}"
    cat <<'HTML'
const $ = id => document.getElementById(id);
const videos = [$('a'), $('b')];
let current = 0;
const duration = () => Math.max(...videos.map(v => v.duration || 0));
const now = () => Math.max(...videos.map(v => v.currentTime));
const pause = () => videos.forEach(v => v.pause());
const setRate = () => videos.forEach(v => { v.playbackRate = +$('speed').value; });
function seek(t) {
  t = Math.max(0, Math.min(t, duration()));
  videos.forEach(v => { v.currentTime = Math.min(t, v.duration || 0); });
}
function play() {
  if (now() >= duration() - 0.05) seek(0);
  setRate();
  // The shorter one stays on its last frame instead of starting over.
  videos.forEach(v => { if (v.currentTime < v.duration - 0.05) v.play(); });
}
const toggle = () => videos.some(v => !v.paused && !v.ended) ? pause() : play();
function load(i) {
  current = (i + names.length) % names.length;
  const ready = videos.map(v => new Promise(r => v.addEventListener('canplay', r, {once: true})));
  $('a').src = `old/${names[current]}.mp4`;
  $('b').src = `new/${names[current]}.mp4`;
  [...$('tabs').children].forEach((b, j) => { b.className = j === current ? 'on' : ''; });
  Promise.all(ready).then(play);
}
names.forEach((name, i) => {
  const b = document.createElement('button');
  b.textContent = name;
  b.onclick = () => { load(i); b.blur(); };
  $('tabs').append(b);
});
$('play').onclick = e => { toggle(); e.target.blur(); };
$('restart').onclick = e => { seek(0); play(); e.target.blur(); };
$('speed').onchange = e => { setRate(); e.target.blur(); };
$('seek').oninput = e => { pause(); seek(+e.target.value); };
videos.forEach(v => { v.onclick = () => open(v.src); });
setInterval(() => {
  $('seek').max = duration();
  $('seek').value = now();
  const [a, b] = videos.map(v => (v.duration || 0).toFixed(1));
  $('time').textContent = `${now().toFixed(1)}s (old ${a}s, new ${b}s)`;
}, 100);
const keys = {
  ' ': toggle,
  ArrowLeft: () => { pause(); seek(now() - 0.5); },
  ArrowRight: () => { pause(); seek(now() + 0.5); },
  ArrowUp: () => load(current - 1),
  ArrowDown: () => load(current + 1),
};
onkeydown = e => { if (keys[e.key]) { e.preventDefault(); keys[e.key](); } };
load(0);
</script>
HTML
} > "$page"

echo "compare-demo: ${#names[@]} changed since $ref: ${names[*]}"
echo "compare-demo: wrote $page"
if command -v xdg-open >/dev/null && [[ -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
    xdg-open "$page" >/dev/null 2>&1 &
fi
