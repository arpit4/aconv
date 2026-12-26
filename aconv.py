import _thread
import argparse
import contextlib
import errno
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unicodedata
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

__version__ = "0.2.0"

# Extensions picked up when scanning a directory. Audio-only containers, so that
# scanning a folder of home videos does not quietly rip their soundtracks; a file
# named directly on the command line is converted whatever its extension.
# ('.alac' is deliberately absent: ALAC is a codec that lives inside .m4a.)
AUDIO_EXTENSIONS = {
    '.mp3', '.mp2', '.m4a', '.m4b', '.aac', '.wav', '.flac', '.ogg', '.oga',
    '.opus', '.wma', '.aiff', '.aif', '.aifc', '.mka', '.caf', '.wv', '.ape',
    '.amr', '.dsf',
}

# Containers that can carry an embedded cover image. For every other target the
# attached picture has to be dropped, because ffmpeg otherwise tries to re-encode
# it with the container's default video codec and fails outright (for example
# .ogg defaults to theora, which is usually not built in).
ART_CAPABLE_FORMATS = {'mp3', 'flac', 'm4a', 'm4b', 'mp4'}

# Ogg keeps its tags on the audio stream, where every other container here keeps
# them on the file, so these sources need their tags mapped across explicitly.
OGG_EXTENSIONS = {'.ogg', '.oga', '.opus'}

# Outputs are written under a temporary name and renamed once complete. The
# name does not embed the final one, which could push it past the filesystem's
# length limit, and the directory scan ignores it.
PARTIAL_PREFIX = '.aconv-'
PARTIAL_MARKER = '.partial'

# Codecs each target container stores natively, so a matching source stream can
# be remuxed with -c:a copy instead of decoded and re-encoded. A lossy codec
# loses quality on every re-encode. Deliberately conservative: only pairings
# every mainstream player accepts. mp3-in-mp4 is legal but widely unsupported,
# and Ogg can carry FLAC and Opus but most software expects those under
# .flac/.opus, so all of them get a normal encode instead.
REMUX_CODECS = {
    'mp3': {'mp3'},
    'flac': {'flac'},
    'opus': {'opus'},
    'm4a': {'aac', 'alac'},
    'm4b': {'aac', 'alac'},
    'ogg': {'vorbis'},
    # Matroska takes nearly anything, and its default encoder varies from one
    # ffmpeg build to the next (often a lossy one), so copy wherever possible.
    'mka': {'flac', 'alac', 'wavpack', 'tta', 'truehd', 'mp2', 'mp3', 'aac',
            'opus', 'vorbis', 'ac3', 'eac3', 'dts', 'pcm_u8',
            'pcm_s16le', 'pcm_s24le', 'pcm_s32le', 'pcm_f32le', 'pcm_f64le',
            'pcm_s16be', 'pcm_s24be', 'pcm_s32be'},
    # WAV is little-endian only; the big-endian and companded pcm variants
    # would have to be converted anyway.
    'wav': {'pcm_u8', 'pcm_s16le', 'pcm_s24le', 'pcm_s32le', 'pcm_f32le', 'pcm_f64le'},
}

# Targets that hold plain PCM, with the byte order each one wants. ffmpeg
# writes 16 bits unless told otherwise, which silently cuts down a 24-bit or
# float source, so those get a matching codec chosen per file.
PCM_TARGETS = {'wav': 'le', 'aiff': 'be', 'aif': 'be', 'aifc': 'be'}

# Sources whose extra depth is real. A lossy decoder also hands over float
# samples, but there is nothing beyond 16 bits in them worth the space.
LOSSLESS_CODECS = {'flac', 'alac', 'wavpack', 'ape', 'tta', 'truehd', 'mlp',
                   'wmalossless', 'tak', 'mp4als', 's302m'}

# Complaints about a tag, which say nothing about the audio. ffmpeg drops the
# tag and carries on, and some taggers write the same defect into every file.
TAG_COMPLAINT = re.compile(r'Incorrect BOM value|Error reading frame \S+, skipped')

# What convert_file() returns for work a cancel request stopped.
CANCELLED = "cancelled"
NOT_STARTED = "cancelled before it started"

# Verb and present participle for the three ways of handling files that are
# already in the target format, keyed by the first letter of the choice.
ON_EXISTING_WORDS = {'c': ('copy', 'copying'), 'm': ('move', 'moving'), 's': ('skip', 'skipping')}

# Above this many files, show progress while measuring durations. Below it the
# measuring pass is over before a bar would finish drawing.
MEASURE_PROGRESS_THRESHOLD = 50

def load_tqdm():
    """Import tqdm at the moment a bar is drawn.

    --progress jsonl and --progress none have to run from a bare checkout with
    nothing installed beyond the stdlib; only the bar needs tqdm.
    """
    try:
        from tqdm import tqdm
    except ImportError:
        print("tqdm not installed. Please run: pip install -r requirements.txt")
        sys.exit(1)
    return tqdm

# The jsonl emitter once there is one, for the handlers in main().
_emit = None

def make_emitter():
    """The jsonl channel: one flushed JSON object per line on the real stdout.

    sys.stdout is re-pointed at stderr first, so every human print() in the
    program lands on stderr and stdout stays machine-parseable. Worker threads
    emit concurrently, so each line is serialised, written and flushed under
    one lock or the line protocol would interleave.
    """
    global _emit
    stream, sys.stdout = sys.stdout, sys.stderr
    lock = threading.Lock()
    interrupted = False

    def emit(event, **fields):
        nonlocal interrupted
        if event == 'interrupted':
            # Reported where the queue was dropped if there was one, and by
            # main() otherwise, but only ever once.
            if interrupted:
                return
            interrupted = True
        line = json.dumps(dict(event=event, **fields))
        with lock:
            stream.write(line + "\n")
            stream.flush()

    _emit = emit
    return emit

def fail(emit, message):
    """Report a fatal problem the way every mode expects it, and exit."""
    if emit:
        emit('error', message=message)
    print(f"Error: {message}")
    sys.exit(1)

# The ffmpeg processes currently running, so a cancel request can reach them.
# A controller on the far side of a pipe has no terminal: its ffmpeg
# grandchildren never see a SIGINT, and _thread.interrupt_main() alone is not
# delivered while the main thread waits untimed on a future. Without the
# sweep, a single long encode would run to completion after the cancel.
_cancel_event = threading.Event()
_live_processes = set()
# Reentrant, because the signal handlers take it on the main thread and a
# second signal can arrive while the first is still being handled.
_live_lock = threading.RLock()

def stop_live_processes(force=False):
    with _live_lock:
        processes = list(_live_processes)
    for process in processes:
        # One that has just exited must not keep the rest from being reached.
        with contextlib.suppress(OSError):
            if force:
                process.kill()
            else:
                process.terminate()

def cancel_active_conversions():
    """Terminate the ffmpeg and ffprobe processes in flight and start no more."""
    _cancel_event.set()
    stop_live_processes()

@contextlib.contextmanager
def tracked(process):
    """Keep `process` within reach of cancel_active_conversions() while it runs."""
    with _live_lock:
        _live_processes.add(process)
        # The cancel sweep may have run just before this registration; decide
        # under the lock the sweep holds, act outside it.
        already_cancelled = _cancel_event.is_set()
    try:
        if already_cancelled:
            with contextlib.suppress(OSError):
                process.terminate()
        yield process
    finally:
        with _live_lock:
            _live_processes.discard(process)

def install_termination_handlers(force_sigint=False):
    """Give Ctrl-C, SIGTERM and a closed terminal one shared way to stop a run.

    By default the last two kill Python on the spot, leaving its ffmpeg
    children running with nobody to collect them.

    Only the first signal raises. They often come in pairs (a shutdown sends
    SIGHUP and SIGTERM together), and a second KeyboardInterrupt would land in
    the middle of the cleanup the first one started. A repeat kills whatever
    is still running instead.
    """
    stopping = False

    def on_terminate(*_):
        nonlocal stopping
        if stopping:
            stop_live_processes(force=True)
            return
        stopping = True
        cancel_active_conversions()
        raise KeyboardInterrupt

    # signal.signal is refused outside the main thread; embedders and the
    # test suite may call in from elsewhere, and they can live without this.
    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGTERM, on_terminate)
        # An ignored signal is the parent asking for the run to survive it:
        # nohup does that with SIGHUP, a shell's background jobs with SIGINT.
        if force_sigint or signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
            signal.signal(signal.SIGINT, on_terminate)
        if hasattr(signal, 'SIGHUP') and signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
            signal.signal(signal.SIGHUP, on_terminate)
        # Ctrl-Break on Windows.
        if hasattr(signal, 'SIGBREAK'):
            signal.signal(signal.SIGBREAK, on_terminate)

def start_stdin_control():
    """Watch stdin for a cancel request from the controlling process.

    The line "cancel", or EOF, which is what a dead controller looks like,
    terminates the conversions in flight and funnels into the same
    KeyboardInterrupt/exit-130 path as Ctrl-C. SIGTERM gets the same
    treatment, so a controller that gives up on the channel and terminates
    the process outright still leaves no orphaned ffmpeg behind.
    """
    def watch():
        while True:
            line = sys.stdin.readline()
            if not line or line.strip() == 'cancel':
                break
        cancel_active_conversions()
        _thread.interrupt_main()

    # A shell starts background jobs with SIGINT ignored, and interrupt_main()
    # is a silent no-op while SIGINT is SIG_IGN or SIG_DFL. The cancel channel
    # was explicitly requested, so install the handler it depends on anyway.
    install_termination_handlers(force_sigint=True)
    threading.Thread(target=watch, daemon=True).start()

def prompt(message, default=None):
    """input() that returns `default` instead of raising when stdin hits EOF."""
    try:
        return input(message).strip()
    except EOFError:
        print()
        return default

def prompt_required(message, retry_message):
    """Prompt until a non-empty answer is given; exit if stdin closes first."""
    while True:
        value = prompt(message)
        if value is None:
            print("Error: no input available.")
            sys.exit(1)
        if value:
            return value
        message = retry_message

def check_ffmpeg(emit=None):
    try:
        subprocess.run(['ffmpeg', '-version'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       stdin=subprocess.DEVNULL, check=True, timeout=15)
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        if emit:
            emit('error', message="ffmpeg is not installed or not found in PATH.")
        print("Error: ffmpeg is not installed or not found in PATH.")
        print("Please install it (e.g., 'brew install ffmpeg' on macOS) and try again.")
        sys.exit(1)

def is_within(path, directory):
    """True if `path` is `directory` or sits underneath it."""
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False

def partial_path(dest_file):
    """A fresh temporary name beside `dest_file`.

    Same directory, so the final rename cannot cross a filesystem boundary,
    and same extension, because ffmpeg picks the container from it.
    """
    return dest_file.with_name(
        f"{PARTIAL_PREFIX}{uuid.uuid4().hex}{PARTIAL_MARKER}{dest_file.suffix}")

def is_partial(path):
    """True for the leftover of a run that was killed too hard to clean up."""
    return path.name.startswith(PARTIAL_PREFIX) and path.stem.endswith(PARTIAL_MARKER)

def put_in_place(finished, dest_file, overwrite):
    """Give the complete file `finished` its final name.

    The plan already left out names that were taken, but on a long batch that
    was hours ago, so without --overwrite look again before replacing.
    """
    if not overwrite and os.path.lexists(dest_file):
        raise FileExistsError(
            errno.EEXIST, "A file appeared here during the run and was left alone",
            str(dest_file))
    os.replace(finished, dest_file)

def normalize_ext(ext):
    """'M4A' or '.m4a' as '.m4a'; None for no filter."""
    if not ext:
        return None
    ext = ext.lower()
    return ext if ext.startswith('.') else '.' + ext

def find_audio_files(source_dir, ext_filter=None, exclude_dir=None, unreadable=None,
                     also=None):
    """The audio files under `source_dir`, sorted.

    `also` is one more extension to pick up besides AUDIO_EXTENSIONS, for a
    user who asked for it by name. Folders that cannot be read are appended
    to `unreadable` so the caller can say so, where they used to be left out
    without a word.
    """
    source_path = Path(source_dir)
    ext_filter = normalize_ext(ext_filter)

    if source_path.is_file():
        # A file named explicitly on the command line is converted whatever its
        # extension: ffmpeg reads many more containers than AUDIO_EXTENSIONS
        # lists, and refusing a file the user pointed at is just obstructive.
        if ext_filter and source_path.suffix.lower() != ext_filter:
            return []
        return [source_path]

    extensions = AUDIO_EXTENSIONS | {e for e in (ext_filter, normalize_ext(also)) if e}

    def on_error(error):
        if unreadable is not None:
            unreadable.append(error.filename)

    audio_files = []
    for folder, subfolders, names in os.walk(source_path, onerror=on_error):
        folder = Path(folder)
        # Never pick up our own output, so that a destination inside the source
        # tree does not get re-converted on the next run.
        if exclude_dir is not None:
            subfolders[:] = [d for d in subfolders if not is_within(folder / d, exclude_dir)]
        for name in names:
            path = folder / name
            # '._name' is where macOS keeps a file's metadata on drives that
            # cannot store it, not audio.
            if name.startswith('._') or is_partial(path):
                continue
            suffix = path.suffix.lower()
            if suffix not in extensions or (ext_filter and suffix != ext_filter):
                continue
            # Not Path.is_file(), which raises for a link into a locked folder.
            if os.path.isfile(path):
                audio_files.append(path)
    # Sorted, so that the same folder always gets the same plan: which of two
    # colliding files keeps the plain name must not depend on scan order.
    return sorted(audio_files)

def run_ffprobe(args, path):
    """ffprobe's stdout as text, or None if it could not be run to the end."""
    if _cancel_event.is_set():
        return None
    try:
        process = subprocess.Popen(['ffprobe', '-v', 'error', *args, str(path)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL)
    except OSError:
        return None
    with process, tracked(process):
        try:
            stdout, _ = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return None
    if process.returncode != 0:
        # Failed or cancelled partway, so the output may be incomplete.
        return None
    return stdout.decode('utf-8', errors='replace')

def probe_duration(path):
    """Length of `path` in seconds, or None if ffprobe cannot determine it."""
    output = run_ffprobe(['-show_entries', 'format=duration',
                          '-of', 'default=nw=1:nk=1'], path)
    try:
        duration = float((output or '').strip())
    except ValueError:
        return None
    return duration if duration > 0 else None

def probe_audio_codecs(path):
    """Codec of every audio stream in `path`, or None if ffprobe cannot say."""
    output = run_ffprobe(['-select_streams', 'a', '-show_entries', 'stream=codec_name',
                          '-of', 'default=nw=1:nk=1'], path)
    codecs = tuple((output or '').split())
    return codecs or None

def should_stream_copy(source_file, target_format):
    """True when the audio in `source_file` already fits the target container.

    Every audio stream has to match, not just the first one, which is the one
    kept: a mixed-codec source is unusual enough to get the plain encode. So
    does one whose probe failed, slower but always safe, never a failed file.
    """
    codecs = REMUX_CODECS.get(target_format)
    if not codecs:
        return False
    found = probe_audio_codecs(source_file)
    return found is not None and all(codec in codecs for codec in found)

def probe_all(function, items, workers, emit=None):
    """`function` over every item on a pool of probes, results in order.

    Anything that stops it drops the queue first: shutdown would otherwise
    drain it, starting a fresh ffprobe for every remaining file.
    """
    with ThreadPoolExecutor(max_workers=workers) as executor:
        tasks = []
        try:
            for item in items:
                tasks.append(executor.submit(function, item))
            return [task.result() for task in tasks]
        except BaseException as e:
            dropped = sum(1 for task in tasks if task.cancel())
            if emit and isinstance(e, KeyboardInterrupt):
                emit('interrupted', dropped=dropped)
            raise

def pcm_codec_for(source_file, target_format):
    """The PCM codec that keeps all of a lossless source's depth, or None when
    ffmpeg's 16-bit default already does, or the probe cannot say."""
    output = run_ffprobe(['-select_streams', 'a:0', '-show_entries',
                          'stream=codec_name,sample_fmt,bits_per_raw_sample',
                          '-of', 'default=nw=1'], source_file)
    fields = dict(line.split('=', 1) for line in (output or '').splitlines() if '=' in line)
    codec = fields.get('codec_name', '')
    if codec not in LOSSLESS_CODECS and not codec.startswith('pcm_'):
        return None
    endian = PCM_TARGETS[target_format]
    sample_fmt = fields.get('sample_fmt', '')
    if sample_fmt.startswith('dbl'):
        return f'pcm_f64{endian}'
    if sample_fmt.startswith('flt'):
        return f'pcm_f32{endian}'
    try:
        bits = int(fields.get('bits_per_raw_sample', ''))
    except ValueError:
        bits = 0
    if bits <= 0:
        # Not stated, which some demuxers spell as 0.
        bits = 32 if sample_fmt.startswith(('s32', 's64')) else 16
    if bits > 24:
        return f'pcm_s32{endian}'
    if bits > 16:
        return f'pcm_s24{endian}'
    return None

def plan_pcm_codecs(convert_plan, remux_sources, target_format, workers, emit=None):
    """Per-file ffmpeg arguments for the sources that need more than 16 bits."""
    if target_format not in PCM_TARGETS or not shutil.which('ffprobe'):
        return {}
    sources = [src for src, _ in convert_plan if src not in remux_sources]
    codecs = probe_all(lambda src: pcm_codec_for(src, target_format), sources, workers, emit)
    return {src: ['-c:a', codec] for src, codec in zip(sources, codecs) if codec}

def plan_remuxes(convert_plan, target_format, workers, emit=None):
    """The sources in `convert_plan` that can be remuxed instead of re-encoded.

    Empty when ffprobe is missing or the target has no codec map: without a
    trustworthy answer every file gets the normal encode.
    """
    if target_format not in REMUX_CODECS or not shutil.which('ffprobe'):
        return set()
    sources = [src for src, _ in convert_plan]
    wanted = probe_all(lambda src: should_stream_copy(src, target_format), sources,
                       workers, emit)
    return {src for src, copy in zip(sources, wanted) if copy}

def measure_durations(files, workers, use_bar=True, emit=None):
    """Per-file durations, or None if any file cannot be measured.

    Used to weight the progress bar: counting files makes a 3 minute track and
    a 90 minute podcast advance it equally. All or nothing, because a partial
    set of weights would be more misleading than plain file counts.
    """
    if not shutil.which('ffprobe'):
        return None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        tasks = []
        try:
            for f in files:
                tasks.append(executor.submit(probe_duration, f))
            todo = tasks
            if use_bar:
                # One ffprobe per file is quick, but on a large library the
                # wait is long enough to look like a hang, so show it for
                # anything sizeable.
                todo = load_tqdm()(tasks, desc="Measuring", unit="file", leave=False,
                                   disable=len(files) < MEASURE_PROGRESS_THRESHOLD)
            durations = []
            for task in todo:
                durations.append(task.result())
                if emit:
                    emit('probe', done=len(durations), total=len(tasks))
        except KeyboardInterrupt:
            # Same reason as run_conversions: the queue would otherwise drain.
            dropped = sum(1 for task in tasks if task.cancel())
            if emit:
                emit('interrupted', dropped=dropped)
            raise
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    if any(d is None for d in durations):
        return None
    return durations

def source_tag_args(source_file):
    """Extra metadata mapping for sources that keep their tags on the stream.

    Only for Ogg: mapping the stream's tags from an m4a or mka as well would
    put track labels such as "SoundHandler" into the output. The file-level
    mapping in build_ffmpeg_args() comes first and wins where both have a tag.
    """
    if source_file.suffix.lower() in OGG_EXTENSIONS:
        return ['-map_metadata', '0:s:a:0']
    return []

def convert_file(source_file, dest_file, extra_args=None, overwrite=False, on_warning=None):
    """Convert one file. Returns None on success, the reason on failure.

    ffmpeg can exit cleanly having skipped over damaged audio. Whatever it
    said on the way, short of remarks about tags, goes to `on_warning`: the
    output is kept, but the user should know before deleting the source.

    ffmpeg writes to a temporary name that takes the final one only when it is
    complete. A failed, cancelled or killed conversion therefore never leaves
    a truncated file that looks finished, and never costs the user whatever
    already had that name.
    """
    if _cancel_event.is_set():
        # A worker that picked its file up after a cancel request must not
        # start a fresh encode while the run is unwinding.
        return NOT_STARTED
    partial = partial_path(dest_file)
    try:
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        # -v error suppresses standard output except errors
        # -nostdin keeps parallel ffmpeg processes from competing for the terminal
        cmd = ['ffmpeg', '-y', '-v', 'error', '-nostdin', '-i', str(source_file)]
        cmd.extend(extra_args or [])
        cmd.extend(source_tag_args(source_file))
        cmd.append(str(partial))
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        with process, tracked(process):
            _, stderr = process.communicate()
        if process.returncode == 0:
            put_in_place(partial, dest_file, overwrite)
            complaint = "\n".join(
                line for line in stderr.decode('utf-8', errors='replace').splitlines()
                if line.strip() and not TAG_COMPLAINT.search(line))
            if complaint and on_warning:
                on_warning(complaint)
            return None
    except OSError as e:
        return str(e)
    finally:
        # Already renamed away on success.
        with contextlib.suppress(OSError):
            partial.unlink()
    if _cancel_event.is_set():
        return CANCELLED
    error = stderr.decode('utf-8', errors='replace').strip()
    if 'matches no streams' in error:
        # Only the audio mapping is mandatory, and ffmpeg's advice about it is
        # nothing the user can act on.
        return "There is no audio track in this file."
    return error

def copy_file(source_file, dest_file, overwrite=False):
    """Copy `source_file` onto `dest_file`, which only ever appears complete."""
    fd, tmp_name = tempfile.mkstemp(dir=dest_file.parent, prefix=PARTIAL_PREFIX,
                                    suffix=PARTIAL_MARKER + dest_file.suffix)
    try:
        with open(fd, 'wb') as tmp, open(source_file, 'rb') as src:
            shutil.copyfileobj(src, tmp)
            tmp.flush()
            # Force the copy to disk before it can take the final name: a
            # rename can survive a crash that the data it points to did not.
            os.fsync(tmp.fileno())
        # mkstemp makes the file private to its owner; an interrupt after the
        # rename must not leave it that way.
        shutil.copymode(source_file, tmp_name)
        put_in_place(tmp_name, dest_file, overwrite)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    # The rest last, because a locked file's flags would block the rename and cleanup.
    shutil.copystat(source_file, dest_file)

def move_file(source_file, dest_file, overwrite=False):
    """Move `source_file` onto `dest_file` without a moment where neither exists.

    shutil.move degrades to copy-then-delete across filesystems, so an
    interrupt mid-move can lose the file: already gone from the source, not
    yet whole at the destination. Same filesystem gets the atomic rename;
    across filesystems the source is removed only after copy_file() has put
    a complete copy in place. Every interruption leaves either the intact
    source or a complete destination.
    """
    if not os.path.islink(source_file):
        try:
            put_in_place(source_file, dest_file, overwrite)
            return
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
    # A link is copied as what it points to: renamed into another folder, a
    # relative one would point nowhere.
    copy_file(source_file, dest_file, overwrite)
    os.unlink(source_file)

def build_ffmpeg_args(args, target_format, stream_copy=False):
    """Translate CLI options into ffmpeg arguments."""
    # Always the first audio track, where ffmpeg left to itself picks the one
    # with the most channels, which can be the commentary.
    extra = ['-map', '0:a:0']
    # Keep embedded cover art where the target container supports it, and drop
    # it everywhere else so that art does not turn into a conversion failure.
    # 'V' is video that is not an attached picture: a film named directly must
    # give up its soundtrack, not be copied whole into an .m4a. Only the first
    # picture, because one the container cannot hold fails the whole file.
    if target_format in ART_CAPABLE_FORMATS:
        extra.extend(['-map', '0:v:0?', '-map', '-0:V?', '-c:v', 'copy'])
    else:
        extra.append('-vn')
    if stream_copy:
        extra.extend(['-c:a', 'copy'])
    extra.extend(['-map_metadata', '0'])
    if target_format == 'mp3':
        # id3v2.3 is far more widely readable than ffmpeg's id3v2.4 default.
        extra.extend(['-id3v2_version', '3'])
    elif target_format in ('aiff', 'aif', 'aifc'):
        # Without an ID3 chunk AIFF has room for little beyond the title.
        extra.extend(['-write_id3v2', '1', '-id3v2_version', '3'])
    if args.bitrate:
        extra.extend(['-b:a', args.bitrate])
    if args.quality is not None:
        extra.extend(['-q:a', str(args.quality)])
    if args.sample_rate:
        extra.extend(['-ar', str(args.sample_rate)])
    return extra

def dest_key(path):
    """Key used to compare destinations.

    Casefolded, because the filesystems this tool runs on are usually
    case-insensitive: SONG.wav and song.flac must not both claim song.mp3.
    Normalized too, because some of them also treat the composed and the
    decomposed form of an accented letter as the same name.
    """
    folded = unicodedata.normalize('NFD', str(path)).casefold()
    return unicodedata.normalize('NFC', folded)

def is_same_file(path, other):
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False

def user_path(text):
    """A path as typed, with a leading ~ expanded: a GUI field or a quoted
    argument never passes through a shell that would do it."""
    try:
        return Path(text).expanduser().resolve()
    except RuntimeError:
        # No home directory to expand to.
        return Path(text).resolve()

def reserve_dest(dest_file, used_dests, hint=''):
    """Claim `dest_file`, adding a suffix while the path is already claimed."""
    candidate = dest_file
    attempt = 0
    while dest_key(candidate) in used_dests:
        attempt += 1
        if hint and attempt == 1:
            marker = hint
        elif hint:
            marker = f"{hint}_{attempt}"
        else:
            marker = str(attempt)
        candidate = dest_file.with_name(f"{dest_file.stem}_{marker}{dest_file.suffix}")
    used_dests.add(dest_key(candidate))
    return candidate

def relative_dest(source_path, audio_file):
    """Path of `audio_file` relative to the source root."""
    if source_path.is_file():
        return Path(audio_file.name)
    return audio_file.relative_to(source_path)

def plan_destinations(source_path, dest_dir, keep_files, convert_files, target_format):
    """Map every source file to a destination, disambiguating collisions.

    `keep_files` are the files already in the target format that will be copied
    or moved verbatim. They reserve their destinations first, so that a
    conversion output can never silently overwrite one of them.

    Returns (keep_plan, convert_plan) as lists of (source, destination) pairs.
    """
    used_dests = set()

    keep_plan = []
    for audio_file in keep_files:
        dest_file = dest_dir / relative_dest(source_path, audio_file)
        keep_plan.append((audio_file, reserve_dest(dest_file, used_dests)))

    convert_plan = []
    for audio_file in convert_files:
        rel_path = relative_dest(source_path, audio_file).with_suffix(f".{target_format}")
        # On a collision, prefer the original extension as the marker so that
        # song.wav and song.flac become song.mp3 and song_flac.mp3.
        hint = audio_file.suffix.lstrip('.').lower()
        convert_plan.append((audio_file, reserve_dest(dest_dir / rel_path, used_dests, hint)))

    return keep_plan, convert_plan

def failure_reason(err):
    """Reduce ffmpeg's captured stderr to a single summary line.

    -v error usually leaves a line or two, worth keeping whole, but a corrupt
    container can produce a complaint per packet; the summary has to stay one
    line per file or a big batch scrolls just like the live errors it exists
    to outlast.
    """
    lines = [line.strip() for line in err.splitlines() if line.strip()]
    if not lines:
        return "ffmpeg reported no error output"
    joined = "; ".join(lines)
    return joined if len(joined) <= 160 else lines[0]

def run_conversions(convert_plan, extra_args, workers, weights=None, bar_args=None,
                    remux_sources=frozenset(), remux_args=None, use_bar=True, emit=None,
                    overwrite=False, file_args=None, warned=None):
    """Convert every (source, destination) pair.

    Sources in `remux_sources` run with `remux_args` instead of `extra_args`,
    so a remux and an encode can share one batch, one bar and one summary.

    `file_args` holds extra arguments for individual sources that are encoded.

    Returns (success_count, failures), the failures as (source, stderr) pairs.
    Files that converted but drew complaints from ffmpeg are appended to
    `warned` in the same form.
    Each failure is also tqdm.write()n the moment it happens: on a long batch
    the returned list is hours away, and trouble should be visible live.

    `emit` receives the per-file protocol events; they fire on the worker
    thread, so a consumer sees each file the moment its ffmpeg starts rather
    than when the main loop collects the result.

    Ctrl-C drops whatever is still queued. Without that, an interrupted run keeps
    going: ThreadPoolExecutor.shutdown(wait=True) drains the queue rather than
    discarding it, so worker threads carry on pulling files and each one starts a
    fresh ffmpeg, after the terminal's signal has already been and gone. The
    progress bar is down by then, so the batch continues out of sight.

    Conversions already running are stopped or left to finish, bounded by the
    worker count: a terminal's Ctrl-C reaches their ffmpeg processes through
    the process group, and a --stdin-control cancel terminates them explicitly,
    since no signal crosses a pipe. Either way convert_file() clears up any
    partial output.
    """
    if bar_args is None:
        bar_args = dict(total=len(convert_plan), unit='file')

    tqdm = load_tqdm() if use_bar else None

    # Workers report here rather than through as_completed(), which takes the
    # lock of every future at once: an interrupt landing inside it can leave
    # some of them held, and the workers then wait on them for ever. Simple,
    # because queue.Queue has the same weakness in its Python-level locking.
    results = queue.SimpleQueue()

    def convert_one(source_file, dest_file):
        try:
            results.put((source_file, *run_one(source_file, dest_file), None))
        except BaseException as e:
            results.put((source_file, None, None, e))

    def run_one(source_file, dest_file):
        names = dict(source=str(source_file), dest=str(dest_file))
        if _cancel_event.is_set():
            # Not a failure, and it never started: say neither.
            if emit:
                emit('file_cancelled', **names)
            return NOT_STARTED, None
        remux = source_file in remux_sources
        if emit:
            emit('file_start', **names, action='remux' if remux else 'convert')
        ffmpeg_args = remux_args if remux else extra_args
        if not remux and file_args and source_file in file_args:
            ffmpeg_args = list(ffmpeg_args or []) + file_args[source_file]
        complaints = []
        error = convert_file(source_file, dest_file, ffmpeg_args, overwrite, complaints.append)
        warning = complaints[0] if complaints else None
        if emit:
            seconds = weights[source_file] if weights else None
            if error is None and warning:
                emit('file_done', **names, seconds=seconds, warning=warning)
            elif error is None:
                emit('file_done', **names, seconds=seconds)
            elif error in (CANCELLED, NOT_STARTED):
                emit('file_cancelled', **names)
            else:
                emit('file_failed', **names, error=error, seconds=seconds)
        return error, warning

    success_count = 0
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        tasks = []
        try:
            for src, dst in convert_plan:
                tasks.append(executor.submit(convert_one, src, dst))
            with (tqdm(desc="Converting", **bar_args) if use_bar
                  else contextlib.nullcontext()) as pbar:
                for _ in convert_plan:
                    source, error, warning, crash = results.get()
                    if crash is not None:
                        raise crash
                    write = tqdm.write if use_bar else print
                    if error is None:
                        success_count += 1
                        if warning:
                            write(f"Converted {source}, but ffmpeg complained: "
                                  f"{failure_reason(warning)}")
                            if warned is not None:
                                warned.append((source, warning))
                    elif error in (CANCELLED, NOT_STARTED):
                        # The interrupt that caused it is on its way here.
                        pass
                    else:
                        # Print error without breaking progress bar
                        write(f"Failed to convert {source}: {error}")
                        failures.append((source, error))
                    if pbar is not None:
                        pbar.update(weights[source] if weights else 1)
        except KeyboardInterrupt:
            dropped = sum(1 for future in tasks if future.cancel())
            if emit:
                emit('interrupted', dropped=dropped)
            # The terminal may be what just went away.
            with contextlib.suppress(OSError):
                print(f"\nInterrupted. Dropped {dropped} queued file(s), "
                      "waiting for the conversion(s) already running to stop.")
            raise
        except BaseException:
            for future in tasks:
                future.cancel()
            raise
    return success_count, failures

def resolve_options(argv=None):
    """Resolve the command line into a run plan, prompting where needed.

    Everything up to the first filesystem write is decided here: source
    files, destination, ffmpeg arguments, and what happens to files already
    in the target format. That keeps the decision logic testable without a
    terminal. Returns a namespace with what execute() needs; exits on
    validation failures exactly as the CLI reports them.
    """
    parser = argparse.ArgumentParser(description="Offline Audio Format Converter")
    parser.add_argument("--version", action="version", version=f"aconv {__version__}")
    parser.add_argument("source", nargs='?', help="Source directory or file")
    parser.add_argument("format", nargs='?', help="Target audio format (e.g., mp3, wav, flac)")
    parser.add_argument("--dest", help="Destination directory (optional)", default=None)
    parser.add_argument("--ext", help="Specific source extension to filter by (optional)", default=None)
    parser.add_argument("--workers", help="Number of parallel conversions", type=int,
                        default=max(1, (os.cpu_count() or 4) // 2))
    # -b:a and -q:a select CBR and VBR respectively. Passing both leaves ffmpeg
    # to pick one per codec and silently ignore the other, so refuse it up front.
    quality_opts = parser.add_mutually_exclusive_group()
    quality_opts.add_argument("--bitrate", help="Target audio bitrate, e.g. 320k (CBR)", default=None)
    quality_opts.add_argument("--quality", help="VBR quality for the codec (ffmpeg -q:a), e.g. 2 for mp3",
                              type=int, default=None)
    parser.add_argument("--sample-rate", dest="sample_rate", type=int, default=None,
                        help="Target sample rate in Hz, e.g. 44100")
    parser.add_argument("--on-existing", dest="on_existing", choices=['copy', 'move', 'skip'],
                        default=None,
                        help="What to do with files already in the target format, "
                             "without prompting. 'move' removes the originals")
    existing_outputs = parser.add_mutually_exclusive_group()
    existing_outputs.add_argument("--overwrite", action="store_true",
                                  help="Replace files that already exist at the destination, "
                                       "which are otherwise left alone")
    existing_outputs.add_argument("--skip-existing", dest="skip_existing", action="store_true",
                                  help="Leave files that already exist at the destination alone. "
                                       "This is the default")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true",
                        help="Print what would happen and exit without writing anything")
    parser.add_argument("--no-input", dest="no_input", action="store_true",
                        help="Never prompt; use the defaults and fail if a required value is missing")
    parser.add_argument("--progress", choices=['bar', 'jsonl', 'none'], default='bar',
                        help="How to report progress: a live bar, one JSON object per "
                             "line on stdout for machine consumers, or nothing")
    parser.add_argument("--stdin-control", dest="stdin_control", action="store_true",
                        help="Read control lines from stdin; 'cancel' or EOF stops the run "
                             "(requires --progress jsonl)")

    args = parser.parse_args(argv)

    if args.stdin_control and args.progress != 'jsonl':
        parser.error("--stdin-control requires --progress jsonl")

    emit = make_emitter() if args.progress == 'jsonl' else None
    if emit:
        emit('hello', protocol=1, version=__version__)
    if args.stdin_control:
        start_stdin_control()

    if args.workers < 1:
        fail(emit, "--workers must be a positive integer.")
    if args.sample_rate is not None and args.sample_rate < 1:
        fail(emit, "--sample-rate must be a positive number of Hz.")
    if args.bitrate:
        # ffmpeg reads a bare number as bits per second, so "320" quietly
        # gives the lowest quality the encoder has.
        # A small m is no better: it stands for a thousandth.
        number = re.fullmatch(r'(\d+(?:\.\d+)?)([kKM]i?)?', args.bitrate)
        if not number or not float(number.group(1)):
            fail(emit, f"--bitrate '{args.bitrate}' is not a bitrate. "
                       "Use a number with a unit, for example 192k.")
        if not number.group(2) and float(number.group(1)) < 1000:
            fail(emit, f"--bitrate {args.bitrate} would mean {args.bitrate} bits per second. "
                       f"Did you mean {args.bitrate}k?")

    # Whether the run started fully specified. The optional extension filter is
    # only worth asking about when the user is already being guided through the
    # required values; a complete command line should just run.
    guided = not (args.source and args.format)

    # jsonl is a machine protocol: a prompt would deadlock the consumer, so it
    # always behaves like today's non-TTY path.
    interactive = sys.stdin.isatty() and not args.no_input and args.progress != 'jsonl'

    if not args.source:
        if not interactive:
            if emit:
                emit('error', message="source is required (no input available to prompt for it).")
            print("Error: source is required (no input available to prompt for it).")
            sys.exit(1)
        args.source = prompt_required(
            "Enter the source directory or file path: ",
            "Source path cannot be empty. Enter source directory or file path: ")

    if not args.format:
        if not interactive:
            if emit:
                emit('error', message="target format is required (no input available to prompt for it).")
            print("Error: target format is required (no input available to prompt for it).")
            sys.exit(1)
        args.format = prompt_required(
            "Enter the target audio format (e.g., mp3, wav, flac): ",
            "Target format cannot be empty. Enter the target audio format: ")

    source_path = user_path(args.source)

    # Validate early, before any further prompts, so the user isn't asked
    # questions only to be told the source is missing or ffmpeg is absent.
    if not os.path.exists(source_path):
        if emit:
            emit('error', message=f"Source '{args.source}' does not exist.")
        print(f"Error: Source '{args.source}' does not exist.")
        sys.exit(1)

    check_ffmpeg(emit)

    # Only offer the extension filter when the user is already being walked
    # through the required values. A fully specified command line runs as given.
    if not args.ext and source_path.is_dir() and interactive and guided:
        ext_input = prompt("Enter specific source extension to convert (e.g. m4a), or press Enter to convert all audio files: ")
        if ext_input:
            args.ext = ext_input

    target_format = args.format.lower().lstrip('.')
    if not re.fullmatch(r'[a-z0-9]+', target_format):
        fail(emit, f"'{args.format}' is not a format. Give a file extension such as mp3 or flac.")
    extra_args = build_ffmpeg_args(args, target_format)

    if args.dest:
        dest_dir = user_path(args.dest)
    else:
        # Default destination: source_path_targetFormat
        if source_path.is_file():
            dest_dir = source_path.parent / f"{source_path.stem}_{target_format}"
        else:
            dest_dir = source_path.parent / f"{source_path.name}_{target_format}"

    # os.path, because the Path methods raise below a folder that cannot be
    # searched. There the run itself reports what it could not write.
    if os.path.exists(dest_dir) and not os.path.isdir(dest_dir):
        fail(emit, f"Destination '{dest_dir}' is a file, not a folder.")

    # Only a destination strictly inside the source tree is excluded from the
    # scan. Converting in place, or into a folder the source itself sits in,
    # must still find the sources.
    inside = dest_dir != source_path and is_within(dest_dir, source_path)
    ext = normalize_ext(args.ext)
    unreadable = []
    # Scanned without the filter: the files it leaves out still decide who
    # gets which name, so that converting one extension at a time gives every
    # source the same output as converting them all at once. (Unless files
    # already in the target format are kept: those claim their names only in a
    # run that includes them.)
    scanned = find_audio_files(source_path, exclude_dir=dest_dir if inside else None,
                               unreadable=unreadable, also=ext)
    if source_path.is_dir() and str(source_path) in map(str, unreadable):
        fail(emit, f"Source '{args.source}' cannot be read.")
    if unreadable:
        print(f"Warning: {len(unreadable)} folder(s) could not be read and were left out:")
        for folder in unreadable[:5]:
            print(f"  - {folder}")
        if len(unreadable) > 5:
            print(f"  ... and {len(unreadable) - 5} more.")
    # An extension that only --ext brought in goes last, so that it cannot take
    # a name some other source gets when it is left out.
    scanned.sort(key=lambda f: f.suffix.lower() not in AUDIO_EXTENSIONS)
    audio_files = [f for f in scanned if not ext or f.suffix.lower() == ext]

    if not audio_files:
        if emit:
            emit('scan', found=0, to_convert=0, already_in_format=0,
                 unreadable=len(unreadable))
            emit('done', converted=0, failed=0, warnings=0)
        print(f"No audio files found in '{args.source}'.")
        sys.exit(0)

    target_ext = f".{target_format}"
    to_convert = []
    already_in_format = []

    for f in audio_files:
        if f.suffix.lower() == target_ext:
            already_in_format.append(f)
        else:
            to_convert.append(f)

    if emit:
        emit('scan', found=len(audio_files), to_convert=len(to_convert),
             already_in_format=len(already_in_format), unreadable=len(unreadable))

    choice = 's'
    if already_in_format:
        print(f"\nFound {len(already_in_format)} file(s) already in '{target_format}' format:")
        for f in already_in_format[:5]:
            print(f"  - {f.name}")
        if len(already_in_format) > 5:
            print(f"  ... and {len(already_in_format) - 5} more.")

        if args.on_existing:
            # An explicit flag is the decision, including for move: asking a
            # script to confirm what it just asked for would only deadlock it.
            choice = args.on_existing[0]
            print(f"--on-existing {args.on_existing}: {ON_EXISTING_WORDS[choice][1]} these files.")
        elif not interactive:
            # No TTY: default to the non-destructive choice rather than crash.
            print("Non-interactive run: skipping files already in the target format.")
        else:
            while True:
                answer = prompt(f"\nWould you like to [c]opy, [m]ove, or [s]kip these files to the destination? ", 's').lower()
                if answer in ['c', 'm', 's', 'copy', 'move', 'skip']:
                    choice = answer
                    break

            if choice.startswith('m') and not args.dry_run:
                # Moving deletes the originals; require explicit confirmation.
                # Not under --dry-run, where nothing is going to move.
                confirm = prompt(f"This will MOVE (remove) {len(already_in_format)} original file(s). Type 'yes' to proceed: ", '').lower()
                if confirm != 'yes':
                    print("Move cancelled; skipping these files.")
                    choice = 's'

    # Reserve destinations for the copied or moved files before planning the
    # conversions, so that converting song.wav cannot overwrite a song.mp3 that
    # the user asked to keep.
    keep_files = already_in_format if choice.startswith(('c', 'm')) else []
    # In place, a kept file is already where it was going. It must not reserve
    # its name either: that would push song.wav on to a fresh song_wav.mp3 on
    # every repeat, where the taken song.mp3 should leave it alone.
    keep_files = [f for f in keep_files
                  if not is_same_file(f, dest_dir / relative_dest(source_path, f))]
    keep_plan, convert_plan = plan_destinations(
        source_path, dest_dir, keep_files,
        [f for f in scanned if f.suffix.lower() != target_ext], target_format)
    selected = set(to_convert)
    convert_plan = [(src, dst) for src, dst in convert_plan if src in selected]

    # An existing file may be this tool's own earlier output or somebody's
    # original, and nothing on disk tells the two apart, so replacing one
    # takes an explicit flag. Covers the copied and moved files too.
    existing = [(src, dst) for src, dst in keep_plan + convert_plan if os.path.lexists(dst)]
    skipped = 0
    if existing and args.overwrite:
        print(f"--overwrite: replacing {len(existing)} existing output file(s):")
    elif existing:
        skipped = len(existing)
        taken = {dst for _, dst in existing}
        keep_plan = [(src, dst) for src, dst in keep_plan if dst not in taken]
        convert_plan = [(src, dst) for src, dst in convert_plan if dst not in taken]
        reason = "--skip-existing" if args.skip_existing else "No --overwrite"
        print(f"{reason}: leaving {skipped} existing output file(s) alone:")
    # A dry run is where the whole list gets checked.
    shown = existing if args.dry_run else existing[:5]
    for src, dst in shown:
        print(f"  - {dst} (from {src.name})")
    if len(existing) > len(shown):
        print(f"  ... and {len(existing) - len(shown)} more.")

    # Any quality flag is a request to transform the audio, which -c:a copy
    # would silently ignore; only an unqualified conversion may stream-copy.
    if args.bitrate or args.quality is not None or args.sample_rate:
        remux_sources = set()
    else:
        remux_sources = plan_remuxes(convert_plan, target_format, args.workers, emit)

    file_args = plan_pcm_codecs(convert_plan, remux_sources, target_format, args.workers, emit)

    if emit:
        # convert and remux are disjoint counts, matching the per-file action
        # in plan_item and file_start: together they sum to the whole batch.
        emit('plan', keep=len(keep_plan), convert=len(convert_plan) - len(remux_sources),
             remux=len(remux_sources), skipped=skipped, dest=str(dest_dir),
             on_existing=ON_EXISTING_WORDS[choice[0]][0])

    return argparse.Namespace(
        dest_dir=dest_dir, target_format=target_format, extra_args=extra_args,
        remux_sources=remux_sources, file_args=file_args,
        remux_args=build_ffmpeg_args(args, target_format, stream_copy=True),
        choice=choice, keep_plan=keep_plan, convert_plan=convert_plan,
        dry_run=args.dry_run, overwrite=args.overwrite, workers=args.workers, bitrate=args.bitrate,
        quality=args.quality, sample_rate=args.sample_rate,
        progress=args.progress, emit=emit)

def link_depth(path):
    """How many symbolic links lead from `path` to a real file."""
    depth = 0
    while os.path.islink(path) and depth < 40:
        path = os.path.join(os.path.dirname(path), os.readlink(path))
        depth += 1
    return depth

def keep_existing(options, failures):
    """Copy or move the files already in the target format.

    Returns the failures as (source, reason) pairs, like run_conversions().
    Runs after the conversions, whose `failures` it is given: a moved file is
    gone from the next run's plan, so a song.wav that still has to become
    song_wav.mp3 would then be taken for the song.mp3 already there and never
    be converted. For the same reason a file stays put while a source that
    shares its name has failed.
    """
    if not options.keep_plan:
        return []
    copying = options.choice.startswith('c')
    waiting = set() if copying else {
        dest_key(dest_file.with_name(source_file.stem + dest_file.suffix))
        for source_file, dest_file in options.convert_plan
        if source_file in {source for source, _ in failures}}
    print(f"{'Copying' if copying else 'Moving'} {len(options.keep_plan)} files "
          f"to {options.dest_dir}...")
    failed = []
    count = 0
    # Links before the files they lead to, which may be about to move away.
    for source_file, dest_file in sorted(options.keep_plan, key=lambda pair: -link_depth(pair[0])):
        if dest_key(dest_file) in waiting:
            print(f"Not moving {source_file} yet: a file of the same name failed to convert.")
            continue
        try:
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            (copy_file if copying else move_file)(source_file, dest_file, options.overwrite)
            count += 1
        except OSError as e:
            print(f"Failed to {'copy' if copying else 'move'} {source_file}: {e}")
            failed.append((source_file, str(e)))
            if options.emit:
                options.emit('file_failed', source=str(source_file), dest=str(dest_file),
                             error=str(e))
    print("Done.")
    if options.emit:
        options.emit('keep_done', count=count)
    return failed

def report_failures(failures, verb):
    """List what failed and exit non-zero, so scripts and CI notice."""
    # The live error messages have scrolled off with the batch, on a big
    # library hours ago, so repeat the failures as one block at the end,
    # sorted to read as a checklist rather than replaying completion order.
    print(f"\n{len(failures)} file(s) failed to {verb}:")
    for source_file, error in sorted(failures):
        print(f"  {source_file}: {failure_reason(error)}")
    sys.exit(1)

def execute(options):
    """Carry out a plan from resolve_options(): the dry-run report, the
    conversion run, and the copy or move pass."""
    emit = options.emit
    use_bar = options.progress == 'bar'
    if options.dry_run:
        verb, participle = ON_EXISTING_WORDS[options.choice[0]]
        print(f"\nDry run. Nothing will be written to {options.dest_dir}.")
        for source_file, dest_file in options.keep_plan:
            if emit:
                emit('plan_item', action=verb, source=str(source_file), dest=str(dest_file))
            print(f"  {participle} {source_file} -> {dest_file}")
        for source_file, dest_file in options.convert_plan:
            action = "remux" if source_file in options.remux_sources else "convert"
            if emit:
                emit('plan_item', action=action, source=str(source_file), dest=str(dest_file))
            print(f"  {action}ing {source_file} -> {dest_file}")
        print(f"  ffmpeg options: {' '.join(options.extra_args)}")
        if options.remux_sources:
            print(f"  ffmpeg options (remuxed files): {' '.join(options.remux_args)}")
        if options.file_args:
            print(f"  {len(options.file_args)} file(s) keep their full bit depth.")
        print(f"\n{len(options.keep_plan)} file(s) to {verb}, {len(options.convert_plan)} to convert.")
        if emit:
            emit('done', converted=0, failed=0, warnings=0)
        sys.exit(0)

    if not options.convert_plan:
        failures = keep_existing(options, [])
        if emit:
            emit('done', converted=0, failed=len(failures), warnings=0)
        print("\nNo files left to convert.")
        if failures:
            report_failures(failures, ON_EXISTING_WORDS[options.choice[0]][0])
        sys.exit(0)

    print(f"Found {len(options.convert_plan)} audio files. Converting to .{options.target_format}...")
    print(f"Destination: {options.dest_dir}")
    if options.remux_sources:
        print(f"{len(options.remux_sources)} file(s) already hold audio the "
              f".{options.target_format} container stores natively; "
              "remuxing without re-encoding.")
    if options.file_args:
        print(f"{len(options.file_args)} file(s) hold more than 16 bits; "
              "keeping their full bit depth.")
    if options.bitrate or options.quality is not None or options.sample_rate:
        print(f"ffmpeg options: {' '.join(options.extra_args)}")

    # Weight the bar by audio length where possible, so that one long podcast
    # among short tracks does not make the bar stall near the end.
    durations = measure_durations([src for src, _ in options.convert_plan], options.workers,
                                  use_bar=use_bar, emit=emit)
    if durations:
        weights = {src: seconds for (src, _), seconds in zip(options.convert_plan, durations)}
        bar_args = dict(total=sum(durations), unit='s', unit_scale=True)
    else:
        weights = None
        bar_args = dict(total=len(options.convert_plan), unit='file')
    if emit:
        emit('measured', total_seconds=sum(durations) if durations else None)

    warned = []
    success_count, failures = run_conversions(options.convert_plan, options.extra_args,
                                              options.workers, weights, bar_args,
                                              options.remux_sources, options.remux_args,
                                              use_bar=use_bar, emit=emit,
                                              overwrite=options.overwrite,
                                              file_args=options.file_args, warned=warned)
    not_kept = keep_existing(options, failures)

    if emit:
        emit('done', converted=success_count, failed=len(failures) + len(not_kept),
             warnings=len(warned))
    print(f"\nConversion complete! {success_count}/{len(options.convert_plan)} "
          "files successfully converted.")
    if warned:
        print(f"\n{len(warned)} file(s) converted with complaints from ffmpeg. "
              "Often harmless, but audio can be missing: listen before deleting the sources.")
        for source_file, warning in sorted(warned):
            print(f"  {source_file}: {failure_reason(warning)}")
    if failures or not_kept:
        report_failures(failures + not_kept, "convert" if not not_kept else
                        f"convert or {ON_EXISTING_WORDS[options.choice[0]][0]}")

def main():
    install_termination_handlers()
    try:
        execute(resolve_options())
    except KeyboardInterrupt:
        if _emit:
            _emit('interrupted', dropped=0)
        raise
    except Exception as e:
        # The traceback still goes to stderr; a consumer gets one line it can show.
        if _emit:
            _emit('error', message=f"{type(e).__name__}: {e}")
        raise

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        with contextlib.suppress(OSError):
            print("\nCancelled.")
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except OSError:
                # A closed terminal. Python flushes once more on the way out
                # and would replace the exit status if that failed as well.
                os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        sys.exit(130)
