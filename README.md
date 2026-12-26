# Offline Audio File Format Converter

[![tests](https://github.com/arpit4/aconv/actions/workflows/tests.yml/badge.svg)](https://github.com/arpit4/aconv/actions/workflows/tests.yml)

A fast, offline command-line tool for converting audio files between formats
(e.g. `.m4a` to `.mp3`) using `ffmpeg`. It mirrors your folder structure, converts
files in parallel, and never replaces a file you already have unless you ask it to. Works
interactively or unattended from cron and CI.

## Features

- **Interactive Mode**: Run the script with no arguments to be prompted for inputs.
- **Fast & Parallel**: Converts files concurrently (defaults to half your CPU cores to avoid oversubscribing ffmpeg, which is itself multi-threaded).
- **Quality Control**: Set bitrate, VBR quality, and sample rate via flags.
- **Smart Directory Handling**: Replicates the original folder structure in the destination.
- **Collision-Safe**: Files that would map to the same output name (e.g. `song.wav` and `song.flac` both mapping to `song.mp3`) are disambiguated instead of silently overwritten. Comparison is case-insensitive, so `SONG.wav` and `song.flac` are also kept apart on macOS and Windows.
- **Existing Files Are Safe**: A file already at the destination is left alone and reported. `--overwrite` replaces it, and even then only once the new one is complete.
- **Existing File Detection**: Automatically detects files that are already in the target format and offers to copy, move, or skip them without re-encoding. Copied and moved files reserve their destination first, so a conversion can never overwrite one.
- **Tags and Cover Art**: Metadata is carried over, and embedded cover art is kept whenever the target container supports it.
- **Lossless Remuxing**: A file whose audio is already a codec the target container stores natively (e.g. FLAC inside `.mka` going to `.flac`) has its stream copied bit-for-bit instead of re-encoded: no generation loss, and near-instant. Any quality flag forces a real encode.
- **Honest Exit Status**: Exits non-zero if any file failed, lists every failure with a one-line reason at the end of the run, and never leaves a truncated file under a finished output's name.
- **Format Filtering**: Optionally filter conversions to a specific source extension.
- **Scriptable**: `--dry-run`, `--overwrite`, `--on-existing` and `--no-input` mean cron and CI never hit a prompt.
- **Clean Progress Bar**: Shows conversion progress via `tqdm`, weighted by audio length so a long podcast does not stall the bar.
- **Machine-Readable Progress**: `--progress jsonl` streams one JSON object per line on stdout for GUIs and other wrappers, with a stdin cancel channel via `--stdin-control`.
- **Optional GUI**: A Tk front end, `python3 aconv_gui.py`, standard library only, that drives the CLI over that protocol. The CLI stays the primary tool.

## Requirements

1. **Python 3.9 or newer** (no third-party packages beyond `tqdm`). CI covers
   3.9 through 3.15 on Linux and macOS.
2. **ffmpeg**: Must be installed and accessible in your system's PATH.
   - macOS: `brew install ffmpeg`
   - Linux: `sudo apt install ffmpeg`
   - Windows: Install via `winget install ffmpeg` or download from [ffmpeg.org](https://ffmpeg.org).
   - `ffprobe`, which ships alongside ffmpeg, is used to weight the progress bar
     by audio length. Without it the bar simply counts files instead.
3. **Python Packages**:
   - Install dependencies using `pip install -r requirements.txt` (currently requires `tqdm`).
   - `tqdm` draws the progress bar and nothing else, so `--progress jsonl` and
     `--progress none` run on a bare checkout without it. The GUI, which uses
     the former, needs no packages at all, only Tk, which the standard library
     ships (see [Graphical interface](#graphical-interface-optional)).

## Installation

1. Clone or download this repository.
2. Open a terminal in the project directory.
3. (Optional but recommended) Set up a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
4. Install requirements:
   ```bash
   pip install -r requirements.txt
   ```

## Usage

The two positional arguments are the source and the target format:

```bash
python3 aconv.py <source> <format> [options]
```

The source is a directory or a single file. Anything you leave out is asked for,
so running with no arguments walks you through it:

```bash
python3 aconv.py
```

### Examples

**Convert a folder to mp3:**
```bash
python3 aconv.py /path/to/my_music mp3
```
*(Creates a new folder named `my_music_mp3` next to `my_music`, mirroring its
directory tree. Files already in mp3 are handled separately, see below.)*

**Convert a single file:**
```bash
python3 aconv.py /path/to/song.m4a flac
```
*(Writes `song_flac/song.flac`. A file you name directly is converted whatever
its extension, since ffmpeg reads more containers than a folder scan looks for.)*

**Choose the destination, or convert in place:**
```bash
python3 aconv.py /path/to/my_music wav --dest /path/to/destination_folder
python3 aconv.py /path/to/my_music wav --dest /path/to/my_music
```

**Only convert the `.m4a` files in a mixed folder:**
```bash
python3 aconv.py /path/to/my_music mp3 --ext m4a
```

**Convert to 320k CBR mp3 with 4 workers:**
```bash
python3 aconv.py /path/to/my_music mp3 --bitrate 320k --workers 4
```

**Convert to VBR mp3 (quality 2) at 44.1 kHz:**
```bash
python3 aconv.py /path/to/my_music mp3 --quality 2 --sample-rate 44100
```

**See the plan without writing anything:**
```bash
python3 aconv.py /path/to/my_music mp3 --dry-run
```

**Resume an interrupted run:** repeat the same command. Finished outputs are
left alone.

**Convert again with other settings, replacing the earlier outputs:**
```bash
python3 aconv.py /path/to/my_music mp3 --bitrate 192k --overwrite
```

### Files Already at the Destination

A file that already has an output's name is never touched by default. It may be
an earlier result or an original of yours, and nothing on disk tells the two
apart, so aconv leaves it alone, says so, and carries on with the rest. A long list is
shortened, except under `--dry-run`.

`--overwrite` replaces such files. It means every one of them, so take care in
two cases where the file may be an original rather than an earlier result: when
converting in place, and when repeating a run that used `--on-existing move`.
Add `--dry-run` to see the list first.

### Files Already in the Target Format

Converting a folder to mp3 when some of it is already mp3 would mean re-encoding
lossy audio, so those files are set aside and you choose what happens to them:
`copy` them across, `move` them (which removes the originals), or `skip` them.

On a terminal you are asked. `--on-existing` answers up front instead:

```bash
python3 aconv.py /path/to/my_music mp3 --on-existing copy
```

An interactive `move` asks for a typed confirmation first. `--on-existing move`
does not, because passing the flag is itself the confirmation.

Files are copied or moved after the conversions. If a conversion fails, a file of
the same name that was due to move stays where it is, so that repeating the
command works out the same names and picks up what is missing.

A move is atomic, including across filesystems: an interrupt mid-move leaves
either the intact original or a complete destination file, never neither.

### Unattended Runs

Nothing prompts when there is no terminal, so cron and CI runs never stall: the
tool converts every audio file it finds and skips anything already in the target
format. Pass `source` and `format` as arguments, and `--on-existing` if skipping
is not what you want.

On a terminal, a fully specified command line also runs as given. The optional
extension filter is only offered when you are already being prompted for the
source and format. To rule prompts out entirely, even on a terminal:

```bash
python3 aconv.py /path/to/my_music mp3 --no-input
```

### Machine-readable progress (--progress jsonl)

`--progress jsonl` is for wrappers: the GUI below, or any script that wants
to know what a run is doing without scraping the progress bar. It writes one
JSON object per line to stdout and moves all human-readable output to stderr,
so stdout stays parseable. It never prompts (it behaves like a run without a
terminal), and it needs nothing beyond the standard library, not even
`tqdm`, which only the bar uses.

The first line is always `hello`, and its `protocol` field, currently `1`,
only changes when the shape of the stream changes incompatibly, so a consumer
that checks it will never misparse a newer aconv:

```console
$ python3 aconv.py /home/me/music mp3 --progress jsonl
{"event": "hello", "protocol": 1, "version": "0.2.0"}
{"event": "scan", "found": 2, "to_convert": 2, "already_in_format": 0, "unreadable": 0}
{"event": "plan", "keep": 0, "convert": 2, "remux": 0, "skipped": 0, "dest": "/home/me/music_mp3", "on_existing": "skip"}
{"event": "probe", "done": 1, "total": 2}
{"event": "probe", "done": 2, "total": 2}
{"event": "measured", "total_seconds": 2.0}
{"event": "file_start", "source": "/home/me/music/track02.wav", "dest": "/home/me/music_mp3/track02.mp3", "action": "convert"}
{"event": "file_start", "source": "/home/me/music/track01.wav", "dest": "/home/me/music_mp3/track01.mp3", "action": "convert"}
{"event": "file_done", "source": "/home/me/music/track01.wav", "dest": "/home/me/music_mp3/track01.mp3", "seconds": 1.0}
{"event": "file_done", "source": "/home/me/music/track02.wav", "dest": "/home/me/music_mp3/track02.mp3", "seconds": 1.0}
{"event": "done", "converted": 2, "failed": 0, "warnings": 0}
```

Conversions run in parallel, so the per-file events interleave. A failed file
emits `file_failed` with the captured ffmpeg stderr. A file that converted while
ffmpeg complained emits `file_done` with ffmpeg's words in a `warning` field. A
cancel emits `interrupted` once. Each file it kept from finishing either gets a
`file_cancelled`, with or without a `file_start` before it, or is only counted in
the `dropped` field of `interrupted`. Dry runs
list each planned file as a `plan_item`. `measured` gives the total audio length
once it is known, or `null` when the progress has to count files instead.

Every fatal exit is preceded by an `error` event, with one exception: a command
line that argparse itself rejects exits `2` before the stream starts, so in that
case there is no `hello` either. New fields and events may be added without a
protocol change, so ignore the ones you do not know.

In `plan`, `convert` and `remux` are disjoint counts: their sum is the whole
batch. `skipped` counts the files left out because their output already exists.

`--stdin-control` (valid only with `--progress jsonl`) adds a cancel channel:
the process watches stdin, and the line `cancel`, or EOF, which is what a
crashed controller looks like, stops the run and exits `130`, just as Ctrl-C
does on a terminal. It also terminates the conversions already running, since
no signal reaches them through a pipe the way a terminal's Ctrl-C reaches the
whole process group; their partial outputs are removed as usual. `SIGTERM`
does the same, in every mode, so a controller that gives up on the channel and
kills the process still leaves no orphaned `ffmpeg` behind.

The stream is for detail; the process exit code stays the ground truth of the
outcome, with the same meanings as ever (see [Exit Status](#exit-status)).

### Options

| Flag | Description | Default |
|------|-------------|---------|
| `--dest` | Destination directory | `<source>_<format>` next to the source |
| `--ext` | Only convert this source extension (e.g. `m4a`). May name one a scan would otherwise ignore, such as `mp4` | all audio files |
| `--workers` | Number of parallel conversions | half the CPU cores |
| `--bitrate` | Target audio bitrate / CBR (e.g. `320k`). A bare number such as `320` is refused, because ffmpeg would read it as bits per second. Cannot be combined with `--quality` | ffmpeg default |
| `--quality` | VBR quality (ffmpeg `-q:a`, e.g. `2` for mp3). Cannot be combined with `--bitrate` | ffmpeg default |
| `--sample-rate` | Target sample rate in Hz (e.g. `44100`) | source rate |
| `--on-existing` | `copy`, `move` or `skip` files already in the target format, without prompting | prompt on a terminal, otherwise `skip` |
| `--overwrite` | Replace files that already exist at the destination | leave them alone |
| `--skip-existing` | Leave files that already exist at the destination alone. The default, kept for existing scripts. Cannot be combined with `--overwrite` | on |
| `--dry-run` | Print the plan and exit without writing anything | off |
| `--no-input` | Never prompt; use the defaults and fail if a required value is missing | off |
| `--progress` | How to report progress: `bar`, `jsonl` (one JSON object per line on stdout, for machine consumers) or `none` | `bar` |
| `--stdin-control` | Read control lines from stdin; `cancel` or EOF stops the run like Ctrl-C, ending the conversions in flight. Requires `--progress jsonl` | off |

### Exit Status

A file that converted while ffmpeg complained about it still counts as converted,
but is listed at the end of the run. The cause is often harmless, such as stray
bytes after the audio, but it can be damage that ffmpeg skipped, so listen to the
file before deleting the source. The absence of a complaint proves nothing: ffmpeg
does not notice every truncated file.

`0` when every file converted, `1` on a usage error or if any file failed to convert,
`2` on invalid arguments, `130` if the run was cancelled: with Ctrl-C, by
`SIGTERM`, by closing the terminal, or through the `--stdin-control` channel.

Ctrl-C drops everything still queued and stops the conversions already running,
so the run ends at once rather than finishing the batch. Any half-written output
is removed, so running the same command again resumes from the last file that
actually completed.

Outputs are written under a temporary name, `.aconv-*.partial.*`, and renamed
when complete. Only a run that gets no chance to clean up, through `SIGKILL` or
a power cut, can leave one behind. It is ignored by later runs and safe to
delete.

## Graphical interface (optional)

The CLI is the primary tool; `aconv_gui.py` is an optional Tk front end that
drives it over the `--progress jsonl` protocol above. It is standard library
only, with zero extra Python packages, not even `tqdm`, so it launches
straight from a source checkout:

```bash
git clone https://github.com/arpit4/aconv.git
python3 aconv/aconv_gui.py
```

It offers the same conversions with the same defaults: pick a source and a
format, preview the plan with a dry run, watch per-file progress weighted by
audio length, read the raw ffmpeg output behind any failure, and cancel
mid-run, after which the Convert button offers to resume. Files that already
exist at the destination are left alone unless you tick the box to replace them. Moving files already in the target format asks for confirmation first.

ffmpeg is still required. When it is not found, the GUI shows the install
command for your platform ready to copy, and it also checks the usual
Homebrew and `/usr/local` locations, because apps launched from Finder or a
desktop environment often get a minimal PATH.

Tk ships with the python.org, macOS and Windows Python installers, but some
Linux distributions package it separately. If the GUI reports that tkinter is
missing, install your distribution's Tk package. On Debian and Ubuntu that is
`sudo apt install python3-tk`.

## How It Works

1. Scans the source for audio files, skipping the destination if it sits inside
   the source tree. A single named file is taken as-is.
2. Sets aside anything already in the target format, to be copied, moved or
   skipped rather than re-encoded.
3. Maps every remaining file to a destination path, mirroring the source tree.
   Two files that would land on the same name are disambiguated, and the copied
   or moved files claim their paths first so a conversion cannot overwrite one.
4. Probes each file's audio codec with `ffprobe`. A file whose audio the target
   container stores natively is remuxed (the stream copied bit-for-bit) instead
   of re-encoded, unless a quality flag asks for a transformation. A failed probe
   just means a normal encode.
5. Measures the audio length of each file with `ffprobe`, to weight the progress
   bar. If any file cannot be measured, the bar counts files instead.
6. Runs one `ffmpeg` process per file, several at a time, each writing to a
   temporary name that is renamed on success. A conversion that fails
   has its half-written output removed and listed in the summary at the end, and
   the run finishes with a non-zero exit status.

## Notes

- **Codec is chosen by ffmpeg from the target extension.** The container's default
  codec applies, and these defaults can vary between ffmpeg versions. For example,
  recent ffmpeg defaults the `.ogg` container to the **FLAC** codec (lossless), in
  which case `--bitrate` has no effect. Prefer an extension that maps unambiguously
  to your intended codec (e.g. `.mp3`, `.opus`) when bitrate matters.
- **Which files a directory scan picks up.** Audio-only containers (`.mp3`, `.m4a`,
  `.flac`, `.wav`, `.ogg`, `.opus`, `.aiff`, `.mka`, `.wv`, `.ape` and friends), so
  that scanning a folder of home videos does not quietly rip their soundtracks.
  `--ext` adds the extension it names, so `--ext mp4` does convert those videos'
  audio. A file named directly on the command line is converted whatever its
  extension. macOS `._name` companion files are ignored, and a folder that cannot
  be read is reported.
- **Only audio comes out.** A video's picture is never copied into the output, and
  when a file has several audio tracks the first one is converted.
- **Bit depth.** Converting a 24-bit or float lossless source to `.wav` or `.aiff`
  keeps that depth. Everything else gets the usual 16 bits.
- **Matroska.** A `.mka` target takes most audio as it is, so it is copied in
  without re-encoding wherever possible. Anything else is encoded with the ffmpeg
  build's default for the container, which is often lossy.
- **Paths.** A leading `~` in the source or `--dest` is expanded, also when the
  shell did not get the chance to.
- **A destination inside the source tree is excluded from the scan**, so re-running
  the same command does not start converting its own output.
- **Cover art.** The first embedded picture is copied as-is into `.mp3`, `.flac`, `.m4a`, `.m4b` and `.mp4`
  outputs. For any other target it is dropped, because ffmpeg would otherwise try to
  re-encode the picture with the container's default video codec and fail (converting
  a file with embedded art to `.ogg` fails outright without this).

## Tests

```bash
python3 -m unittest test_aconv -v      # the CLI
python3 -m unittest test_aconv_gui -v  # the GUI plumbing, no display needed
```

Fixtures are generated with ffmpeg's `lavfi` source, so no binary test files are
needed. Tests that shell out to ffmpeg are skipped when it is not installed, and
the GUI suite's one Tk smoke test skips itself when no display is available.

## Changelog

See [CHANGELOG.md](CHANGELOG.md), including the known issues for the current
release.

## License

MIT, see [LICENSE](LICENSE).
