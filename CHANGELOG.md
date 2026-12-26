# Changelog

## Unreleased

Closes several ways a run could lose or damage files.

- **Changed default: existing files are no longer replaced.** A file already at
  the destination is left alone and reported, where it used to be re-encoded
  over. Pass `--overwrite` for the old behaviour. Before this, converting in
  place replaced an unrelated `song.mp3` beside `song.wav` while reporting it
  as skipped, and repeating an `--on-existing move` run replaced the moved
  original. `--skip-existing` still works and is now the default. In the GUI, a
  checkbox to replace existing files takes the place of the skip one.
- **A failed or cancelled run keeps the earlier output.** Conversions and
  copies are written under a temporary name and renamed once complete. They
  used to be written in place, and the cleanup then deleted whatever had been
  there.
- **Killed runs leave nothing that looks finished.** `SIGTERM` and a closed
  terminal now stop the running `ffmpeg` processes, clean up and exit 130 in
  every mode, not only with `--stdin-control`. `nohup` is still respected.
  Files truncated by a killed run of an earlier version are not detected: if
  you suspect any, delete them or use `--overwrite`.
- **Tags survive leaving Ogg.** `.ogg`, `.oga` and `.opus` sources lost title,
  artist and everything else when converted to another container. AIFF outputs
  now keep all their tags too, whatever the source.
- **An interrupt early in a large batch stops it.** It could be ignored until
  the whole queue had run, or hang.
- **Files are copied or moved after the conversions, not before**, so that
  repeating an interrupted or partly failed `--on-existing move` run converts
  what is missing. One file that cannot be copied or moved no longer ends the
  run.
- **Accented names that differ only in Unicode form no longer collide.** On
  macOS, one output or a moved original could be lost.
- **In-place `--on-existing copy` no longer crashes** on files that are already
  where they were going.
- A filesystem error on one conversion is reported as that file's failure
  instead of ending the run with a traceback.
- **Mistakes are caught before the run starts.** `--bitrate 320` is refused
  with the likely meaning, `320k`, where it used to be passed on as 320 bits
  per second. A format that is not a file extension, and a `--dest` that is a
  file, each give one clear error.
- **Complaints from ffmpeg are no longer swallowed.** When it converts a file
  but reports a problem on the way, such as damaged audio it skipped, the file
  is listed at the end of the run and marked in the jsonl stream and the GUI.
- **A `--dest` that contains the source finds the source.** It used to report
  no audio files and exit 0.
- **24-bit and float sources keep their depth** when converted to WAV or AIFF.
  They were cut to 16 bits without notice.
- **A video named directly gives only its audio.** Converting to `.m4a` used to
  copy the whole video track into the output.
- **`.mka` targets copy the audio in** for all common codecs, where the build's
  default encoder, often a lossy one, used to be applied.
- **The first audio track is the one converted** when a file has several.
- **Scans are sorted and say what they could not read.** Output names no longer
  depend on scan order or on `--ext`, so a name chosen by an earlier version
  for one of two colliding files may now go to the other. (Copying or moving
  files already in the target format still claims their names first.) macOS `._name` files
  are ignored, and `--ext` can name an extension outside the built-in list.
- A leading `~` in the source or `--dest` is expanded.
- Moving a symbolic link puts a copy of the file it points to at the
  destination and removes the link, so the result plays.
- The jsonl stream gains `measured`, `file_cancelled`, a `warning` field on
  `file_done`, `seconds` on `file_failed`, and counts for unreadable folders
  and warnings. Cancelled files are no longer reported as `file_failed`, and
  an unexpected crash is preceded by an `error` event.
- **GUI:** the progress bar follows audio length, as documented. The final
  status says what happened, including when that was nothing. Cancelled files
  are not listed as failures.
- The supported minimum is now Python 3.9, up from 3.7, and CI runs 3.9
  through 3.15. Older versions were never covered by CI.
- The jsonl `plan` event has a new `skipped` count. The protocol version is
  unchanged.

## v0.2.0

Fixes both known issues from v0.1.0.

- **Remuxing instead of re-encoding.** When a source file's audio is already a
  codec the target container stores natively (FLAC inside `.mka` converted to
  `.flac`, raw AAC converted to `.m4a`), the stream is now copied bit-for-bit
  instead of decoded and re-encoded. Lossy audio no longer loses a generation
  of quality on such conversions, and they finish in milliseconds. The codec
  map is deliberately conservative (only pairings every mainstream player
  accepts), any of `--bitrate`, `--quality` or `--sample-rate` forces a real
  encode, and a failed codec probe falls back to encoding rather than failing
  the file. The dry run reports which files would be remuxed.
- **`--on-existing move` is now atomic across filesystems** (a v0.1.0 known
  issue). Same-filesystem moves use an atomic rename; across filesystems the
  copy is staged under a temporary name in the destination directory, synced
  to disk, renamed into place, and only then is the original removed. An
  interrupt at any point leaves either the intact source or a complete
  destination, never neither.
- **Failures are summarized after the bar** (a v0.1.0 known issue). Per-file
  errors still print the moment they happen, but a partially failed run now
  ends with a grouped block listing every failed file with a one-line reason,
  instead of letting a dozen failures on a 500-file library scroll away with
  only a count surviving.
- **Machine-readable progress for wrappers.** `--progress jsonl` writes one
  JSON object per line to stdout and moves every human-readable print to
  stderr, so stdout stays parseable. The first event is always `hello` with
  `protocol: 1`, a number that only changes when the stream's shape changes
  incompatibly; per-file events report each start, finish and failure (with
  the captured ffmpeg stderr), and `done` closes every completed run. jsonl
  never prompts, since a prompt would deadlock the consumer, and never imports
  `tqdm`, so it runs from a bare checkout. `--stdin-control` adds a cancel
  channel: the line `cancel`, or EOF from a dead controller, stops the run
  exactly like Ctrl-C, exiting 130, including terminating the encode in
  flight, which no signal on the far side of a pipe would otherwise reach,
  and the same cleanup runs on SIGTERM. The default bar mode's output is
  byte-identical to before, and exit codes stay the ground truth throughout.
- **An optional Tk GUI.** `aconv_gui.py` runs straight from a source checkout
  (`python3 aconv_gui.py`, standard library only) and is a pure consumer of
  the jsonl protocol; the CLI stays the primary tool. It shows a copyable
  install command when ffmpeg is missing (and checks the Homebrew and
  `/usr/local` bins, since Finder-launched apps get a minimal PATH), previews
  dry runs, reports failures live with the raw ffmpeg output, weights the bar
  by audio length, mirrors the CLI's typed move confirmation, and offers a
  `--skip-existing` resume after a cancelled or failed run.
- **main() split into resolve_options() and execute()**, so the decision logic
  (the copy/move/skip choice, destination resolution, `--skip-existing`
  filtering) is testable in-process without a pty. Pure refactor; the CLI
  behaves identically.
- 119 tests across the CLI and GUI suites, up from 41.

### Known issues

- Windows is not covered by CI, which runs Linux and macOS. The cancel channel
  is the least tested part there: the SIGTERM cleanup and the restored SIGINT
  handler are asserted only on POSIX, so on Windows they rest on the platform's
  documented behaviour rather than on a passing test.
- The Tk widget paths need a display, so they skip on headless runners. A green
  CI run says the protocol and the GUI's logic layers are sound, not that the
  window opens; that has been checked by hand on macOS.
- The GUI converts one source per run, matching the CLI. Queueing several
  folders means running it several times.

## v0.1.0

First tagged release. The tool converts audio between formats with ffmpeg,
mirrors the source directory tree, and runs conversions in parallel.

Highlights since the initial commit:

- **Destination planning that cannot lose a file.** Files already in the target
  format that you choose to copy or move reserve their destination before any
  conversion is assigned one, so converting `song.wav` can no longer overwrite
  the `song.mp3` you asked to keep. Collision keys are case-insensitive, which
  matters on macOS and Windows, and the disambiguating suffix is re-checked
  rather than applied once.
- **Failures are visible.** A conversion that fails has its truncated output
  removed instead of being left to look like finished work, and a partially
  failed batch exits non-zero.
- **Ctrl-C stops the batch.** Queued work is dropped rather than drained, and
  the duration-measuring pass cancels too.
- **Cover art and tags survive.** Art is copied into containers that support it
  and dropped for the rest, which is what stops files with embedded art from
  failing outright on `.ogg`. Metadata is carried over explicitly, and mp3 gets
  id3v2.3 tags for player compatibility.
- **Scriptable.** `--dry-run`, `--skip-existing`, `--on-existing` and
  `--no-input` mean cron and CI never hit a prompt, and a fully specified
  command line no longer prompts on a terminal either.
- **Quality control.** `--bitrate`, `--quality` and `--sample-rate`, with the
  first two mutually exclusive because passing both let ffmpeg silently ignore
  one.
- **Progress weighted by audio length**, so a long podcast does not stall the bar.
- 40 tests, run on Linux and macOS across Python 3.9 to 3.13.

### Known issues

- `--on-existing move` is not atomic across filesystems. `shutil.move` falls
  back to copy-then-delete, so an interrupt mid-move can leave a file in
  neither place. Moves within one filesystem are safe.
- Per-file errors scroll past inside the progress output and only a count
  survives at the end, which is awkward on a large library.
