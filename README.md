# orqoyoutube (`oy`)

**YouTube in your terminal** — video playing *inside* the terminal, karaoke lyrics under it, a searchable
control menu, downloads, and speaker routing. One Python file, built on `yt-dlp`, `mpv` and `tmux`.

```
 ┌─ search / chat pane ──────┐┌─ controls (Nokia-style LCD + keys) ────────┐
 │ ❯ lofi hip hop            ││ ▶ Title ........................ 1:23/4:56 │
 │  1  lofi hip hop radio…   ││ ████████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░ │
 │  2  …                     ││ ◂ SPEAKERS ▸   480p·tct   VOL ▮▮▮▮▮▮▮▮ 80  │
 │ ❯ 1                       │├─ video (rendered in the terminal) ─────────┤
 │                           ││                                            │
 │                           │├─ karaoke lyrics ───────────────────────────┤
 └───────────────────────────┘└────────────────────────────────────────────┘
```

## Features
- **In-terminal video** (mpv `tct` half-block renderer; `sixel` / `kitty` experimental), switchable quality **while playing**
- **Karaoke lyrics** with word-by-word highlighting. Sources, in order: YouTube captions → LRCLIB → NetEase →
  description → **offline AI transcription with [Telegram's tinyasr](https://github.com/dkaraush/tinyasr)**
  (Uzbek, Turkish, Kazakh, Kyrgyz, Tatar, Russian, … — handy for songs nobody has lyrics for) → auto-captions → lyrics.ovh
- **Easy controls**: click the video to pause, scroll for volume, adaptive key row, clickable LCD,
  `⋯ MORE` = searchable list of every control (`⌥/` anywhere)
- **Audio outputs**: pick one speaker or **several at once** (PipeWire combine-sink with latency compensation)
- **Downloads**: mp4 / mp3 / m4a / opus / flac, quality, cover art, metadata, chapters, subtitles, `.lrc` lyrics file
- Queue with autoplay, history, favourites, audio-only mode with visualizer, `/` commands with tab-completion
- `oy --doctor` checks your system

## Install
Needs: `python3` (3.9+), `yt-dlp`, `mpv`, `tmux` (3.2+), `ffmpeg`, `curl`. Optional: PipeWire (`pw-cli`) for multi-output,
`cargo` + `gcc` + `git` for the AI lyrics engine (built automatically on first use, ~1 min).

```bash
git clone https://github.com/hadytech/orqoyoutube && cd orqoyoutube
ln -s "$PWD/oy.py" ~/.local/bin/oy     # make sure ~/.local/bin is on PATH
oy --doctor
oy
```
On **NixOS** nothing else is needed: if a tool is missing, `oy` re-launches itself inside `nix shell`.
Use a truecolor terminal (Konsole, kitty, WezTerm, GNOME Terminal, iTerm2 …).

## Use
```
oy                      open        oy <words>   search        oy <youtube-url>   play
 lofi beats             search      3 play · a3 audio · d3 download · i3 info · q3 queue
 /help                  everything  /quality 720  /out all  /lyrics ai  /dl 3 720  /queue all
```
Settings via environment: `YT_DIR` (download folder), `YT_RES` (start quality), `YT_VO` (`tct|tct-256|sixel|kitty`),
`YT_ALPHABET=new` (Uzbek new Latin), `YT_SUBS=0` (no lyrics pane), `ANTHROPIC_API_KEY` (`/sum`, `/ask`).

## Notes & responsibility
- Linux first (developed on NixOS + PipeWire). macOS should mostly work except audio-output routing; not tested.
- Lyrics come from third-party services (LRCLIB, NetEase's public endpoint, lyrics.ovh). Those are unofficial or
  community APIs and may change or disappear. Be kind to them.
- Downloading from YouTube may violate its Terms of Service and copyright law in your country. Use `oy` only for content
  you have the right to download.
- Speech models are fetched from Hugging Face (`TelegramMessenger/TinyASR`) on first use (~35 MB per language).
  tinyasr is third-party software with its own license; `oy` only builds and calls it on your machine.
- Not affiliated with YouTube, Google or Telegram.

## License
GPL-3.0-or-later — see [LICENSE](LICENSE). Third-party tools (yt-dlp, mpv, tmux, ffmpeg, tinyasr) keep their own licenses.
