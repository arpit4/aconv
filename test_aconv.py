"""Tests for aconv.

Fixtures are generated on the fly with ffmpeg's lavfi source, so the repository
needs no binary test files. Run with:

    python3 -m unittest test_aconv -v
"""

import argparse
import contextlib
import errno
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import aconv

try:
    import pty
except ImportError:  # Windows
    pty = None

ACONV = str(Path(__file__).parent / "aconv.py")
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def make_tone(path, frequency=440, duration=1, extra=()):
    """Write a short sine tone to `path`."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
           "-i", f"sine=frequency={frequency}:duration={duration}"]
    cmd.extend(extra)
    cmd.append(str(path))
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)


def make_tone_with_art(path):
    """Write a short tone carrying an embedded cover image."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1",
         "-map", "0:a", "-map", "1:v", "-c:v", "mjpeg",
         "-disposition:v", "attached_pic", "-c:a", "aac", str(path)],
        check=True, stdin=subprocess.DEVNULL)


def make_tone_with_two_pictures(path):
    """Write a short mp3 with a JPEG cover and a GIF, which few containers hold."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1",
         "-map", "0:a", "-map", "1:v", "-map", "1:v", "-frames:v", "1",
         "-c:v:0", "mjpeg", "-c:v:1", "gif", "-disposition:v", "attached_pic", str(path)],
        check=True, stdin=subprocess.DEVNULL)


def probe(path, entries):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", entries, "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return result.returncode, result.stdout.strip()


def run_aconv(*cli_args, cwd):
    """Run the CLI without a TTY, the way a script or CI job would."""
    return subprocess.run([sys.executable, ACONV, *cli_args], cwd=str(cwd),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)


def run_aconv_interactive(*cli_args, cwd, feed, timeout=60):
    """Run the CLI on a pty so the interactive prompts are actually exercised.

    A pty never reports EOF on its own, so `feed` must end with EOT ("\\x04")
    to exercise the closed-stdin path. The deadline turns a prompt that is
    waiting for input nobody will send into a failure rather than a hang.
    """
    master, slave = pty.openpty()
    process = subprocess.Popen([sys.executable, ACONV, *cli_args], cwd=str(cwd),
                               stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    output = b""
    deadline = time.monotonic() + timeout
    try:
        os.write(master, feed.encode())
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 1.0)[0]:
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break  # the child closed its end of the pty
            if not chunk:
                break
            output += chunk
        else:
            process.kill()
            raise AssertionError(
                f"aconv did not finish within {timeout}s. Output so far:\n"
                + output.decode("utf-8", errors="replace"))
    finally:
        os.close(master)
    return process.wait(timeout=30), output.decode("utf-8", errors="replace")


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)


class ReserveDestTest(unittest.TestCase):
    def test_distinct_paths_are_left_alone(self):
        used = set()
        self.assertEqual(aconv.reserve_dest(Path("/out/a.mp3"), used), Path("/out/a.mp3"))
        self.assertEqual(aconv.reserve_dest(Path("/out/b.mp3"), used), Path("/out/b.mp3"))

    def test_collision_uses_the_hint(self):
        used = set()
        aconv.reserve_dest(Path("/out/song.mp3"), used, "wav")
        self.assertEqual(
            aconv.reserve_dest(Path("/out/song.mp3"), used, "flac"),
            Path("/out/song_flac.mp3"))

    def test_collision_is_rechecked_after_renaming(self):
        """song.flac and song_flac.flac must not both land on song_flac.mp3."""
        used = set()
        aconv.reserve_dest(Path("/out/song.mp3"), used, "wav")
        first = aconv.reserve_dest(Path("/out/song.mp3"), used, "flac")
        second = aconv.reserve_dest(Path("/out/song_flac.mp3"), used, "flac")
        self.assertEqual(first, Path("/out/song_flac.mp3"))
        self.assertNotEqual(second, first)

    def test_comparison_is_case_insensitive(self):
        """macOS and Windows filesystems fold case, so the planner must too."""
        used = set()
        aconv.reserve_dest(Path("/out/SONG.mp3"), used, "wav")
        self.assertEqual(
            aconv.reserve_dest(Path("/out/song.mp3"), used, "flac"),
            Path("/out/song_flac.mp3"))


class PlanDestinationsTest(TempDirTestCase):
    def test_kept_files_reserve_their_destination_first(self):
        """A conversion output must never overwrite a copied or moved original."""
        source = self.tmp / "music"
        source.mkdir()
        keep = source / "song.mp3"
        convert = source / "song.wav"
        keep.touch()
        convert.touch()

        keep_plan, convert_plan = aconv.plan_destinations(
            source, self.tmp / "out", [keep], [convert], "mp3")

        self.assertEqual(keep_plan, [(keep, self.tmp / "out" / "song.mp3")])
        self.assertEqual(convert_plan, [(convert, self.tmp / "out" / "song_wav.mp3")])

    def test_skipped_files_do_not_reserve_anything(self):
        source = self.tmp / "music"
        source.mkdir()
        convert = source / "song.wav"
        convert.touch()

        keep_plan, convert_plan = aconv.plan_destinations(
            source, self.tmp / "out", [], [convert], "mp3")

        self.assertEqual(keep_plan, [])
        self.assertEqual(convert_plan, [(convert, self.tmp / "out" / "song.mp3")])

    def test_directory_structure_is_preserved(self):
        source = self.tmp / "music"
        (source / "album").mkdir(parents=True)
        track = source / "album" / "track.wav"
        track.touch()

        _, convert_plan = aconv.plan_destinations(source, self.tmp / "out", [], [track], "mp3")

        self.assertEqual(convert_plan, [(track, self.tmp / "out" / "album" / "track.mp3")])


class FailureReasonTest(unittest.TestCase):
    def test_short_output_is_kept_whole(self):
        self.assertEqual(
            aconv.failure_reason("Header missing\nInvalid data found"),
            "Header missing; Invalid data found")

    def test_long_output_is_cut_to_the_first_meaningful_line(self):
        err = "\n".join(["[mp3 @ 0x0] Header missing"] + ["decode error"] * 50)
        self.assertEqual(aconv.failure_reason(err), "[mp3 @ 0x0] Header missing")

    def test_leading_blank_lines_are_not_meaningful(self):
        self.assertEqual(aconv.failure_reason("\n   \nreal error\n"), "real error")

    def test_empty_output_still_yields_a_reason(self):
        self.assertEqual(aconv.failure_reason(""), "ffmpeg reported no error output")


class StreamCopyDecisionTest(unittest.TestCase):
    """The remux-or-encode decision, with the codec probe stubbed out."""

    def stub_probe(self, value):
        original = aconv.probe_audio_codecs
        aconv.probe_audio_codecs = lambda path: value
        self.addCleanup(setattr, aconv, "probe_audio_codecs", original)

    def test_matching_codec_is_remuxed(self):
        self.stub_probe(("flac",))
        self.assertTrue(aconv.should_stream_copy(Path("song.mka"), "flac"))

    def test_mismatched_codec_is_encoded(self):
        self.stub_probe(("vorbis",))
        self.assertFalse(aconv.should_stream_copy(Path("song.mka"), "flac"))

    def test_probe_failure_falls_back_to_encode(self):
        self.stub_probe(None)
        self.assertFalse(aconv.should_stream_copy(Path("song.mka"), "flac"))

    def test_a_mixed_codec_source_is_encoded(self):
        """ffmpeg picks the kept stream itself, so any mismatch means encode."""
        self.stub_probe(("flac", "vorbis"))
        self.assertFalse(aconv.should_stream_copy(Path("song.mka"), "flac"))

    def test_an_unmapped_target_never_probes(self):
        def explode(path):
            raise AssertionError("probed a file for a target with no codec map")
        original = aconv.probe_audio_codecs
        aconv.probe_audio_codecs = explode
        self.addCleanup(setattr, aconv, "probe_audio_codecs", original)

        self.assertFalse(aconv.should_stream_copy(Path("song.flac"), "wma"))

    def test_stream_copy_args_copy_the_audio_stream(self):
        args = argparse.Namespace(bitrate=None, quality=None, sample_rate=None)

        remux = aconv.build_ffmpeg_args(args, "flac", stream_copy=True)
        encode = aconv.build_ffmpeg_args(args, "flac")

        copy_at = remux.index("-c:a")
        self.assertEqual(remux[copy_at:copy_at + 2], ["-c:a", "copy"])
        self.assertNotIn("-c:a", encode)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ResolveOptionsTest(TempDirTestCase):
    """The copy/move/skip decision and destination resolution, in-process.

    resolve_options() only inspects names and paths, nothing is converted,
    so empty files are enough, but check_ffmpeg() still runs inside it.
    """

    def setUp(self):
        super().setUp()
        # macOS keeps temporary directories behind a /var -> /private/var
        # symlink, and resolve_options() resolves the paths it is given, so
        # resolve ours too or none of the path assertions would compare equal.
        self.tmp = self.tmp.resolve()
        self.source = self.tmp / "music"
        self.source.mkdir()
        (self.source / "song.wav").touch()
        (self.source / "song.mp3").touch()

    def resolve(self, *cli_args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            options = aconv.resolve_options(list(cli_args))
        return options, out.getvalue()

    def test_on_existing_copy_reserves_the_kept_destination(self):
        options, _ = self.resolve(str(self.source), "mp3", "--on-existing", "copy")

        dest = self.tmp / "music_mp3"
        self.assertEqual(options.choice, 'c')
        self.assertEqual(options.keep_plan, [(self.source / "song.mp3", dest / "song.mp3")])
        self.assertEqual(options.convert_plan,
                         [(self.source / "song.wav", dest / "song_wav.mp3")])

    def test_on_existing_move_needs_no_confirmation(self):
        options, _ = self.resolve(str(self.source), "mp3", "--on-existing", "move")

        self.assertEqual(options.choice, 'm')
        self.assertEqual(options.keep_plan,
                         [(self.source / "song.mp3", self.tmp / "music_mp3" / "song.mp3")])

    def test_on_existing_skip_reserves_nothing(self):
        options, _ = self.resolve(str(self.source), "mp3", "--on-existing", "skip")

        self.assertEqual(options.choice, 's')
        self.assertEqual(options.keep_plan, [])
        self.assertEqual(options.convert_plan,
                         [(self.source / "song.wav", self.tmp / "music_mp3" / "song.mp3")])

    def test_no_input_defaults_to_skip(self):
        options, output = self.resolve(str(self.source), "mp3", "--no-input")

        self.assertEqual(options.choice, 's')
        self.assertIn("skipping files already in the target format", output)

    def test_default_destination_sits_beside_the_source(self):
        options, _ = self.resolve(str(self.source), "mp3", "--no-input")
        self.assertEqual(options.dest_dir, self.tmp / "music_mp3")

    def test_a_file_source_names_its_destination_after_the_file(self):
        track = self.tmp / "loose.wav"
        track.touch()

        options, _ = self.resolve(str(track), "mp3", "--no-input")

        self.assertEqual(options.dest_dir, self.tmp / "loose_mp3")
        self.assertEqual(options.convert_plan, [(track, self.tmp / "loose_mp3" / "loose.mp3")])

    def test_dest_flag_overrides_the_default(self):
        options, _ = self.resolve(str(self.source), "mp3",
                                  "--dest", str(self.tmp / "elsewhere"), "--no-input")
        self.assertEqual(options.dest_dir, self.tmp / "elsewhere")

    def test_skip_existing_filters_both_plans(self):
        dest = self.tmp / "music_mp3"
        dest.mkdir()
        (dest / "song.mp3").touch()

        options, output = self.resolve(str(self.source), "mp3",
                                       "--on-existing", "copy", "--skip-existing")

        self.assertEqual(options.keep_plan, [])
        self.assertEqual(options.convert_plan,
                         [(self.source / "song.wav", dest / "song_wav.mp3")])
        self.assertIn("leaving 1 existing output file(s) alone", output)


class ExecuteTest(TempDirTestCase):
    """The copy/move pass and the dry-run report, in-process.

    Plans are built by hand so no ffmpeg is needed: an empty convert plan
    makes execute() stop right after the pass under test.
    """

    def options(self, **overrides):
        base = dict(dest_dir=self.tmp / "out", target_format="mp3", extra_args=[],
                    remux_sources=set(), remux_args=[], file_args={},
                    choice='s', keep_plan=[], convert_plan=[], dry_run=False, overwrite=False,
                    workers=1, bitrate=None, quality=None, sample_rate=None,
                    progress='bar', emit=None)
        base.update(overrides)
        return argparse.Namespace(**base)

    def execute(self, options):
        out = io.StringIO()
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stdout(out):
            aconv.execute(options)
        return caught.exception.code, out.getvalue()

    def test_copy_pass_keeps_the_original(self):
        source = self.tmp / "song.mp3"
        source.write_bytes(b"original")
        options = self.options(choice='c',
                               keep_plan=[(source, self.tmp / "out" / "song.mp3")])

        code, output = self.execute(options)

        self.assertEqual(code, 0)
        self.assertIn("Copying 1 files", output)
        self.assertEqual((self.tmp / "out" / "song.mp3").read_bytes(), b"original")
        self.assertTrue(source.exists(), "copy removed the original")

    def test_move_pass_removes_the_original(self):
        source = self.tmp / "song.mp3"
        source.write_bytes(b"original")
        options = self.options(choice='m',
                               keep_plan=[(source, self.tmp / "out" / "song.mp3")])

        code, output = self.execute(options)

        self.assertEqual(code, 0)
        self.assertIn("Moving 1 files", output)
        self.assertEqual((self.tmp / "out" / "song.mp3").read_bytes(), b"original")
        self.assertFalse(source.exists(), "move left the original in place")

    def test_dry_run_writes_nothing(self):
        source = self.tmp / "song.mp3"
        source.write_bytes(b"original")
        options = self.options(choice='c', dry_run=True,
                               keep_plan=[(source, self.tmp / "out" / "song.mp3")],
                               convert_plan=[(self.tmp / "song.wav",
                                              self.tmp / "out" / "song_wav.mp3")])

        code, output = self.execute(options)

        self.assertEqual(code, 0)
        self.assertFalse((self.tmp / "out").exists(), "dry run created the destination")
        self.assertIn("1 file(s) to copy, 1 to convert.", output)


class AtomicMoveTest(TempDirTestCase):
    """The cross-filesystem branch of the move pass.

    shutil.move degrades to copy-then-delete when the destination sits on
    another filesystem, so an interrupt mid-move used to lose the file: gone
    from the source, half-written at the destination. os.replace cannot cross
    filesystems in a test, so the EXDEV refusal is injected instead.
    """

    def setUp(self):
        super().setUp()
        self.source = self.tmp / "song.mp3"
        self.source.write_bytes(b"original")
        self.dest_dir = self.tmp / "out"
        self.dest_dir.mkdir()
        self.dest = self.dest_dir / "song.mp3"

    def force_exdev(self):
        """Make the first os.replace fail the way a cross-device rename does."""
        real_replace = os.replace
        calls = []

        def cross_device_replace(src, dst):
            if not calls:
                calls.append(src)
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
            return real_replace(src, dst)

        os.replace = cross_device_replace
        self.addCleanup(setattr, os, "replace", real_replace)
        return calls

    def test_cross_filesystem_move_completes(self):
        calls = self.force_exdev()

        aconv.move_file(self.source, self.dest)

        self.assertEqual(len(calls), 1, "the EXDEV fallback was never exercised")
        self.assertEqual(self.dest.read_bytes(), b"original")
        self.assertFalse(self.source.exists(), "move left the original in place")
        self.assertEqual([p.name for p in self.dest_dir.iterdir()], ["song.mp3"],
                         "the staging file was left behind")

    def test_interrupted_copy_keeps_the_source_and_no_half_destination(self):
        self.force_exdev()

        def interrupted_copy(fsrc, fdst, length=0):
            # Write part of the data first, so that a leaked staging file
            # would be a half-file rather than an empty one.
            fdst.write(b"orig")
            raise KeyboardInterrupt

        real_copy = shutil.copyfileobj
        shutil.copyfileobj = interrupted_copy
        self.addCleanup(setattr, shutil, "copyfileobj", real_copy)

        with self.assertRaises(KeyboardInterrupt):
            aconv.move_file(self.source, self.dest)

        self.assertEqual(self.source.read_bytes(), b"original", "the source was damaged")
        self.assertFalse(self.dest.exists(), "a half-file appeared under the final name")
        self.assertEqual(list(self.dest_dir.iterdir()), [],
                         "the staging file was not cleaned up")


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ConversionTest(TempDirTestCase):
    def test_converts_a_directory(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.tmp / "music_mp3" / "a.mp3").is_file())

    def test_case_insensitive_collision_keeps_both_outputs(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "SONG.wav", frequency=440)
        make_tone(source / "song.flac", frequency=880)

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = sorted(p.name for p in (self.tmp / "music_mp3").iterdir())
        self.assertEqual(len(outputs), 2, f"one output was overwritten: {outputs}")

    def test_failed_conversion_leaves_no_output_and_exits_non_zero(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "good.wav")
        (source / "broken.flac").write_text("this is not audio at all\n")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue((self.tmp / "music_mp3" / "good.mp3").is_file())
        self.assertFalse((self.tmp / "music_mp3" / "broken.mp3").exists(),
                         "a broken conversion left an output file behind")

    def test_failure_summary_lists_exactly_the_failed_files(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "good.wav")
        (source / "bad_one.flac").write_text("this is not audio at all\n")
        (source / "bad_two.wav").write_text("nor is this\n")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 1, result.stdout)
        lines = result.stdout.splitlines()
        self.assertIn("2 file(s) failed to convert:", lines, result.stdout)
        listed = lines[lines.index("2 file(s) failed to convert:") + 1:]
        self.assertEqual(
            [line.split(": ", 1)[0] for line in listed],
            [f"  {(source / 'bad_one.flac').resolve()}",
             f"  {(source / 'bad_two.wav').resolve()}"])
        for line in listed:
            self.assertNotEqual(line.split(": ", 1)[1].strip(), "",
                                "a failure was listed without a reason")

    def test_successful_run_prints_no_failure_summary(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Conversion complete!", result.stdout)
        self.assertNotIn("failed to convert", result.stdout)

    def test_cover_art_source_converts_to_a_container_without_art(self):
        """ffmpeg picks theora for .ogg video streams, which fails; art must be dropped."""
        source = self.tmp / "music"
        source.mkdir()
        make_tone_with_art(source / "cover.m4a")

        result = run_aconv("music", "ogg", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.tmp / "music_ogg" / "cover.ogg").is_file())

    def test_cover_art_is_kept_for_mp3(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone_with_art(source / "cover.m4a")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        _, codec = probe(self.tmp / "music_mp3" / "cover.mp3",
                         "stream=codec_name:stream=codec_type")
        self.assertIn("mjpeg", codec)

    def test_metadata_is_preserved(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "tagged.flac",
                  extra=["-metadata", "title=My Song", "-metadata", "artist=Someone"])

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        _, tags = probe(self.tmp / "music_mp3" / "tagged.mp3", "format_tags")
        self.assertIn("My Song", tags)
        self.assertIn("Someone", tags)

    def test_already_in_target_format_is_skipped_without_a_tty(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "already.mp3")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipping files already in the target format", result.stdout)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class StreamCopyTest(TempDirTestCase):
    """Cross-container remuxes: FLAC inside Matroska converted to .flac."""

    def setUp(self):
        super().setUp()
        self.tmp = self.tmp.resolve()
        self.source = self.tmp / "music"
        self.source.mkdir()
        make_tone(self.source / "song.mka", extra=["-c:a", "flac"])

    def resolve(self, *cli_args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            options = aconv.resolve_options(list(cli_args))
        return options, out.getvalue()

    def test_flac_in_mka_is_remuxed_to_flac(self):
        result = run_aconv("music", "flac", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("remuxing without re-encoding", result.stdout)
        _, codec = probe(self.tmp / "music_flac" / "song.flac", "stream=codec_name")
        self.assertEqual(codec, "flac")

    def test_resolve_marks_the_matching_source_for_remux(self):
        options, _ = self.resolve(str(self.source), "flac", "--no-input")

        self.assertEqual(options.remux_sources, {self.source / "song.mka"})
        copy_at = options.remux_args.index("-c:a")
        self.assertEqual(options.remux_args[copy_at:copy_at + 2], ["-c:a", "copy"])

    def test_bitrate_forces_a_real_encode(self):
        options, _ = self.resolve(str(self.source), "flac", "--no-input",
                                  "--bitrate", "320k")
        self.assertEqual(options.remux_sources, set())

    def test_sample_rate_forces_a_real_encode(self):
        options, _ = self.resolve(str(self.source), "flac", "--no-input",
                                  "--sample-rate", "22050")
        self.assertEqual(options.remux_sources, set())

    def test_probe_failure_falls_back_to_a_normal_encode(self):
        original = aconv.probe_audio_codecs
        aconv.probe_audio_codecs = lambda path: None
        self.addCleanup(setattr, aconv, "probe_audio_codecs", original)

        options, _ = self.resolve(str(self.source), "flac", "--no-input")

        self.assertEqual(options.remux_sources, set())
        self.assertEqual(options.convert_plan,
                         [(self.source / "song.mka", self.tmp / "music_flac" / "song.flac")])

    def test_dry_run_reports_the_remux(self):
        result = run_aconv("music", "flac", "--dry-run", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("remuxing", result.stdout)
        self.assertNotIn("converting", result.stdout)
        self.assertFalse((self.tmp / "music_flac").exists(), "dry run created the destination")


class PartialNameTest(TempDirTestCase):
    def test_partial_keeps_the_extension_and_stays_short(self):
        dest = self.tmp / ("x" * 240 + ".mp3")
        partial = aconv.partial_path(dest)

        self.assertEqual(partial.suffix, ".mp3")
        self.assertEqual(partial.parent, dest.parent)
        self.assertLess(len(partial.name), 100)

    def test_the_scan_ignores_leftovers_but_not_other_hidden_files(self):
        aconv.partial_path(self.tmp / "song.mp3").touch()
        (self.tmp / ".hidden.mp3").touch()

        self.assertEqual(aconv.find_audio_files(self.tmp), [self.tmp / ".hidden.mp3"])


class CopyFileTest(TempDirTestCase):
    @unittest.skipUnless(os.name == "posix", "needs POSIX permissions")
    def test_an_interrupt_after_the_rename_leaves_a_readable_copy(self):
        source, dest = self.tmp / "in.mp3", self.tmp / "out.mp3"
        source.write_bytes(b"new")
        source.chmod(0o644)

        def interrupted(*_args, **_kwargs):
            raise KeyboardInterrupt

        original = shutil.copystat
        shutil.copystat = interrupted
        self.addCleanup(setattr, shutil, "copystat", original)

        with self.assertRaises(KeyboardInterrupt):
            aconv.copy_file(source, dest)

        self.assertEqual(dest.stat().st_mode & 0o777, 0o644)

    def test_a_failed_copy_leaves_the_destination_as_it_was(self):
        source, dest = self.tmp / "in.mp3", self.tmp / "out.mp3"
        source.write_bytes(b"new")
        dest.write_bytes(b"old")

        def disk_full(fsrc, fdst, length=0):
            fdst.write(b"n")
            raise OSError(errno.ENOSPC, "No space left on device")

        real_copy = shutil.copyfileobj
        shutil.copyfileobj = disk_full
        self.addCleanup(setattr, shutil, "copyfileobj", real_copy)

        with self.assertRaises(OSError):
            aconv.copy_file(source, dest)

        self.assertEqual(dest.read_bytes(), b"old")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["in.mp3", "out.mp3"])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ExistingFilesAreSafeTest(TempDirTestCase):
    """Nothing the user already had may be lost without --overwrite."""

    def setUp(self):
        super().setUp()
        self.source = self.tmp / "music"
        self.source.mkdir()
        make_tone(self.source / "song.wav")
        self.kept = self.source / "song.mp3"
        self.kept.write_bytes(b"the original")

    def names(self, folder):
        return sorted(p.name for p in folder.iterdir())

    def test_in_place_conversion_keeps_the_original(self):
        for extra in ([], ["--ext", "wav"], ["--on-existing", "copy"],
                      ["--on-existing", "move"]):
            with self.subTest(extra=extra):
                result = run_aconv("music", "mp3", "--dest", "music", *extra, cwd=self.tmp)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.kept.read_bytes(), b"the original")
                self.assertEqual(self.names(self.source), ["song.mp3", "song.wav"],
                                 "a repeat added a duplicate")

    def test_accents_that_look_alike_do_not_collide(self):
        """macOS treats the composed and decomposed spellings as one name."""
        for path in self.source.iterdir():
            path.unlink()
        make_tone(self.source / "cafe\u0301.wav")
        (self.source / "caf\u00e9.mp3").write_bytes(b"the original")

        result = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = list((self.tmp / "music_mp3").iterdir())
        self.assertEqual(len(outputs), 2)
        self.assertIn(b"the original", [p.read_bytes() for p in outputs])

    def test_a_failed_conversion_holds_back_the_move_it_depends_on(self):
        """Or the repeat would take song.wav for the song.mp3 already there."""
        good = (self.source / "song.wav").read_bytes()
        (self.source / "song.wav").write_bytes(b"not audio")
        (self.source / "other.mp3").write_bytes(b"unrelated")
        dest = self.tmp / "music_mp3"

        first = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)
        self.assertEqual(first.returncode, 1, first.stdout)
        self.assertTrue(self.kept.exists())
        self.assertEqual(self.names(dest), ["other.mp3"])

        (self.source / "song.wav").write_bytes(good)
        second = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(self.names(dest), ["other.mp3", "song.mp3", "song_wav.mp3"])
        self.assertEqual((dest / "song.mp3").read_bytes(), b"the original")

    def test_a_file_that_appears_during_the_run_is_left_alone(self):
        dest = self.tmp / "late.mp3"
        dest.write_bytes(b"new arrival")

        error = aconv.convert_file(self.source / "song.wav", dest)

        self.assertIn("appeared here during the run", error)
        self.assertEqual(dest.read_bytes(), b"new arrival")
        self.assertEqual(self.names(self.tmp), ["late.mp3", "music"])

    def test_a_dangling_link_counts_as_existing(self):
        dest = self.tmp / "out"
        dest.mkdir()
        try:
            (dest / "song.mp3").symlink_to(self.tmp / "unmounted" / "song.mp3")
        except OSError as exc:
            self.skipTest(f"symlinks are not available: {exc}")

        result = run_aconv("music", "mp3", "--dest", "out", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((dest / "song.mp3").is_symlink())

    def test_one_failed_copy_does_not_stop_the_rest(self):
        (self.source / "sub").mkdir()
        (self.source / "sub" / "b.mp3").write_bytes(b"blocked")
        dest = self.tmp / "out"
        dest.mkdir()
        (dest / "sub").write_bytes(b"a file where a folder is needed")

        result = run_aconv("music", "mp3", "--dest", "out", "--on-existing", "copy",
                           cwd=self.tmp)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.names(dest), ["song.mp3", "song_wav.mp3", "sub"])

    @unittest.skipUnless(hasattr(os, "chflags"), "file flags are a BSD and macOS feature")
    def test_a_locked_file_can_be_copied(self):
        import stat
        copy = self.tmp / "music_mp3" / "song.mp3"
        os.chflags(self.kept, stat.UF_IMMUTABLE)
        self.addCleanup(lambda: copy.exists() and os.chflags(copy, 0))
        self.addCleanup(os.chflags, self.kept, 0)

        result = run_aconv("music", "mp3", "--on-existing", "copy", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.names(copy.parent), ["song.mp3", "song_wav.mp3"])

    def test_a_single_file_does_not_replace_its_neighbour(self):
        result = run_aconv("music/song.wav", "mp3", "--dest", "music", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.kept.read_bytes(), b"the original")
        self.assertIn("song.mp3 (from song.wav)", result.stdout)

    def test_repeating_a_move_keeps_the_moved_original(self):
        for _ in range(2):
            result = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        dest = self.tmp / "music_mp3"
        self.assertEqual((dest / "song.mp3").read_bytes(), b"the original")

    def test_repeating_an_in_place_run_adds_nothing(self):
        self.kept.unlink()
        for _ in range(2):
            result = run_aconv("music", "mp3", "--dest", "music", cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        self.assertEqual(self.names(self.source), ["song.mp3", "song.wav"])

    def test_overwrite_replaces_and_says_so(self):
        dest = self.tmp / "out"
        dest.mkdir()
        (dest / "song.mp3").write_bytes(b"stale")

        result = run_aconv("music", "mp3", "--dest", "out", "--overwrite", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("replacing 1 existing output file(s)", result.stdout)
        self.assertEqual(probe(dest / "song.mp3", "stream=codec_name"), (0, "mp3"))
        self.assertEqual(self.names(dest), ["song.mp3"])

    def test_a_failed_overwrite_keeps_the_earlier_output(self):
        dest = self.tmp / "out"
        dest.mkdir()
        (dest / "song.mp3").write_bytes(b"earlier")

        result = run_aconv("music", "mp3", "--dest", "out", "--overwrite",
                           "--bitrate", "bogus", cwd=self.tmp)

        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual((dest / "song.mp3").read_bytes(), b"earlier")
        self.assertEqual(self.names(dest), ["song.mp3"])

    def test_overwrite_and_skip_existing_are_mutually_exclusive(self):
        result = run_aconv("music", "mp3", "--overwrite", "--skip-existing", cwd=self.tmp)
        self.assertEqual(result.returncode, 2)

    def test_the_plan_event_counts_what_was_left_alone(self):
        result = run_aconv("music", "mp3", "--dest", "music", "--progress", "jsonl",
                           cwd=self.tmp)

        plan = next(e for e in map(json.loads, result.stdout.splitlines())
                    if e["event"] == "plan")
        self.assertEqual((plan["convert"], plan["skipped"]), (0, 1))

    @unittest.skipUnless(os.name == "posix", "the umask is POSIX-only")
    def test_outputs_get_ordinary_permissions(self):
        run_aconv("music", "mp3", "--dest", "out", cwd=self.tmp)
        reference = self.tmp / "reference"
        reference.touch()
        self.assertEqual((self.tmp / "out" / "song.mp3").stat().st_mode,
                         reference.stat().st_mode)


@unittest.skipUnless(HAS_FFMPEG and os.name == "posix", "needs ffmpeg and POSIX signals")
class KilledRunTest(TempDirTestCase):
    """A run that is killed mid-encode leaves nothing that looks finished."""

    def kill_mid_encode(self, *numbers, whole_group=False, ignore_hup=False, terminal=None):
        """Signal a plain run once its encoder is writing; returns its exit code
        and the encoder's pid."""
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        # A stand-in encoder that writes some output and then never finishes,
        # so that no machine is fast enough to win the race with the signal.
        script = fake_bin / "ffmpeg"
        script.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = -version ]; then exit 0; fi\n'
            'for out in "$@"; do :; done\n'
            'echo half > "$out"\n'
            f'echo $$ > "{self.tmp}/pid.tmp"; mv "{self.tmp}/pid.tmp" "{self.tmp}/pid"\n'
            "exec sleep 60\n")
        script.chmod(0o755)
        (self.tmp / "song.wav").touch()
        env = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        process = subprocess.Popen(
            [sys.executable, ACONV, "song.wav", "mp3", "--dest", "out", "--progress", "none"],
            cwd=str(self.tmp), env=env, stdin=subprocess.DEVNULL,
            stdout=terminal or subprocess.DEVNULL, stderr=terminal or subprocess.DEVNULL,
            start_new_session=True,
            # Set either way: this suite may itself be running under nohup.
            preexec_fn=lambda: signal.signal(
                signal.SIGHUP, signal.SIG_IGN if ignore_hup else signal.SIG_DFL))

        def sweep():
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        self.addCleanup(sweep)

        pid_file = self.tmp / "pid"
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            self.assertLess(time.monotonic(), deadline, "the encoder never started")
            time.sleep(0.02)
        encoder = int(pid_file.read_text())
        for number in numbers:
            (os.killpg if whole_group else os.kill)(process.pid, number)
        if ignore_hup:
            time.sleep(0.5)
            return process.poll(), encoder
        return process.wait(timeout=30), encoder

    def assert_clean(self, code, encoder):
        self.assertEqual(code, 130)
        self.assertEqual(list((self.tmp / "out").iterdir()), [])
        with self.assertRaises(ProcessLookupError, msg="the encoder was orphaned"):
            os.kill(encoder, 0)

    def test_sigterm_stops_the_encoder_and_cleans_up(self):
        self.assert_clean(*self.kill_mid_encode(signal.SIGTERM))

    def test_a_closed_terminal_stops_the_encoder_and_cleans_up(self):
        self.assert_clean(*self.kill_mid_encode(signal.SIGHUP))

    def test_signals_arriving_together_still_clean_up(self):
        self.assert_clean(*self.kill_mid_encode(signal.SIGHUP, signal.SIGTERM, signal.SIGINT))

    @unittest.skipIf(pty is None, "needs a pty")
    def test_the_exit_status_survives_losing_the_terminal(self):
        master, slave = pty.openpty()
        closer = threading.Thread(target=self._close_when_started, args=(master,))
        closer.start()
        try:
            self.assert_clean(*self.kill_mid_encode(signal.SIGHUP, terminal=slave))
        finally:
            os.close(slave)
            closer.join()

    def _close_when_started(self, master):
        deadline = time.monotonic() + 30
        while not (self.tmp / "pid.tmp").exists() and not (self.tmp / "pid").exists():
            if time.monotonic() > deadline:
                break
            time.sleep(0.005)
        os.close(master)

    def test_nohup_is_respected(self):
        code, encoder = self.kill_mid_encode(signal.SIGHUP, ignore_hup=True)
        self.assertIsNone(code, "a run under nohup was stopped by SIGHUP")
        os.kill(encoder, 0)

    def test_sigkill_leaves_nothing_under_the_final_name(self):
        self.kill_mid_encode(signal.SIGKILL, whole_group=True)
        leftovers = list((self.tmp / "out").iterdir())
        self.assertTrue(leftovers and all(aconv.is_partial(p) for p in leftovers), leftovers)
        self.assertEqual(aconv.find_audio_files(self.tmp / "out"), [])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class OggTagsTest(TempDirTestCase):
    """Ogg keeps tags on the stream; every other container keeps them on the file."""

    def tags(self, path):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags",
             "-of", "json", str(path)], capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        found = {}
        for holder in data.get("streams", []) + [data.get("format", {})]:
            found.update({k.lower(): v for k, v in holder.get("tags", {}).items()})
        return found

    def test_tags_survive_leaving_ogg(self):
        source = self.tmp / "music"
        source.mkdir()
        for name in ("a.ogg", "b.opus", "c.oga"):
            extra = ["-metadata", "title=Song", "-metadata", "artist=Someone"]
            make_tone(source / name, extra=extra + (["-c:a", "flac"] if name != "b.opus" else []))

        for target in ("mp3", "flac", "m4a", "wav", "aiff"):
            result = run_aconv("music", target, cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for output in (self.tmp / f"music_{target}").iterdir():
                with self.subTest(output=output.name):
                    tags = self.tags(output)
                    self.assertEqual((tags.get("title"), tags.get("artist")),
                                     ("Song", "Someone"))

    def test_track_labels_do_not_leak_from_other_containers(self):
        make_tone(self.tmp / "a.m4a", extra=["-metadata", "title=Song"])

        result = run_aconv("a.m4a", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tags = self.tags(self.tmp / "a_mp3" / "a.mp3")
        self.assertEqual(tags.get("title"), "Song")
        self.assertNotIn("handler_name", tags)


def fake_tool(folder, name, body):
    """A stand-in ffmpeg or ffprobe: a shell script in `folder`."""
    folder.mkdir(exist_ok=True)
    script = folder / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return script


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ArgumentChecksTest(TempDirTestCase):
    """Mistakes that used to surface once per file, or not at all."""

    def setUp(self):
        super().setUp()
        (self.tmp / "music").mkdir()
        make_tone(self.tmp / "music" / "a.wav")

    def refused(self, *cli_args):
        result = run_aconv(*cli_args, cwd=self.tmp)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.tmp / "music_mp3").exists(), "the run started anyway")
        return result.stdout

    def test_a_bare_bitrate_is_refused_with_the_likely_meaning(self):
        self.assertIn("Did you mean 320k?", self.refused("music", "mp3", "--bitrate", "320"))

    def test_a_bitrate_that_is_not_a_number_is_refused(self):
        self.assertIn("not a bitrate", self.refused("music", "mp3", "--bitrate", "high"))

    def test_bitrates_ffmpeg_understands_are_accepted(self):
        for value in ("96k", "0.2M", "128000"):
            with self.subTest(value=value):
                result = run_aconv("music", "mp3", "--bitrate", value, "--dry-run", cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bitrates_that_come_to_nothing_are_refused(self):
        for value in ("0", "0k", "320m"):
            with self.subTest(value=value):
                self.assertIn("not a bitrate", self.refused("music", "mp3", "--bitrate", value))

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "needs POSIX permissions")
    def test_a_destination_below_a_locked_folder_is_an_ordinary_failure(self):
        locked = self.tmp / "locked"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        self.assertIn("failed to convert", self.refused("music", "mp3", "--dest", "locked/out"))

    def test_a_format_that_is_not_an_extension_is_refused(self):
        for value in (".", "mp3/x", "mp 3"):
            with self.subTest(value=value):
                self.assertIn("is not a format", self.refused("music", value))

    def test_a_destination_that_is_a_file_is_refused_once(self):
        (self.tmp / "taken").write_bytes(b"x")
        self.assertIn("is a file, not a folder", self.refused("music", "mp3", "--dest", "taken"))

    def test_an_error_reaches_a_jsonl_consumer(self):
        result = run_aconv("music", "mp3", "--bitrate", "320", "--progress", "jsonl",
                           cwd=self.tmp)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([e["event"] for e in events], ["hello", "error"])

    def test_a_tilde_is_expanded(self):
        home = self.tmp / "home"
        home.mkdir()
        result = subprocess.run(
            [sys.executable, ACONV, "music", "mp3", "--dest", "~/out", "--dry-run"],
            cwd=str(self.tmp), env=dict(os.environ, HOME=str(home), USERPROFILE=str(home)),
            stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(home.resolve() / "out" / "a.mp3"), result.stdout)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ScanTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "music"
        self.source.mkdir()

    def test_a_destination_that_contains_the_source_still_finds_it(self):
        make_tone(self.source / "a.wav")

        result = run_aconv("music", "mp3", "--dest", ".", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.tmp / "a.mp3").is_file())

    def test_metadata_companions_are_not_audio(self):
        (self.source / "a.wav").touch()
        (self.source / "._a.wav").touch()
        self.assertEqual(aconv.find_audio_files(self.source), [self.source / "a.wav"])

    def test_the_scan_is_sorted(self):
        names = ["a.wav", "b.wav", "c.flac"]
        for name in names:
            (self.source / name).touch()
        original = os.walk
        os.walk = lambda *a, **k: [(str(self.source), [], list(reversed(names)))]
        self.addCleanup(setattr, os, "walk", original)

        self.assertEqual([p.name for p in aconv.find_audio_files(self.source)], names)

    def test_an_extension_asked_for_by_name_is_scanned(self):
        (self.source / "clip.mp4").touch()
        (self.source / "a.wav").touch()

        self.assertEqual(aconv.find_audio_files(self.source), [self.source / "a.wav"])
        self.assertEqual(aconv.find_audio_files(self.source, "mp4"), [self.source / "clip.mp4"])

    def test_names_do_not_depend_on_the_extension_filter(self):
        """song.wav becomes song_wav.mp3 whether or not song.flac is converted too."""
        make_tone(self.source / "song.flac")
        make_tone(self.source / "song.wav")

        result = run_aconv("music", "mp3", "--ext", "wav", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([p.name for p in (self.tmp / "music_mp3").iterdir()], ["song_wav.mp3"])

    def test_an_extension_only_the_filter_brings_in_never_takes_a_name(self):
        make_tone(self.source / "song.mp4", extra=["-c:a", "aac"])
        make_tone(self.source / "song.wav")

        for extra in ((), ("--ext", "mp4")):
            result = run_aconv("music", "mp3", *extra, cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        self.assertEqual(sorted(p.name for p in (self.tmp / "music_mp3").iterdir()),
                         ["song.mp3", "song_mp4.mp3"])

    def test_links_to_files_that_move_too_are_moved_first(self):
        (self.source / "a.mp3").write_bytes(b"audio")
        try:
            (self.source / "b.mp3").symlink_to("a.mp3")
            (self.source / "c.mp3").symlink_to("b.mp3")
        except OSError as exc:
            self.skipTest(f"symlinks are not available: {exc}")

        result = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in (self.tmp / "music_mp3").iterdir()},
                         {"a.mp3": b"audio", "b.mp3": b"audio", "c.mp3": b"audio"})
        self.assertEqual(list(self.source.iterdir()), [])

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "needs POSIX permissions")
    def test_a_folder_that_cannot_be_read_is_reported(self):
        make_tone(self.source / "a.wav")
        locked = self.source / "locked"
        locked.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 folder(s) could not be read", result.stdout)
        self.assertIn("locked", result.stdout)

    def test_a_moved_link_still_plays(self):
        (self.tmp / "real").mkdir()
        (self.tmp / "real" / "a.mp3").write_bytes(b"audio")
        try:
            (self.source / "a.mp3").symlink_to(Path("..") / "real" / "a.mp3")
        except OSError as exc:
            self.skipTest(f"symlinks are not available: {exc}")

        result = run_aconv("music", "mp3", "--dest", "deep/er/out", "--on-existing", "move",
                           cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.tmp / "deep" / "er" / "out" / "a.mp3").read_bytes(), b"audio")
        self.assertFalse((self.source / "a.mp3").is_symlink())
        self.assertTrue((self.tmp / "real" / "a.mp3").exists())


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class FidelityTest(TempDirTestCase):
    """What ends up inside the output."""

    def codecs(self, path):
        return probe(path, "stream=codec_name")[1].split()

    def test_pcm_targets_keep_the_depth_of_a_lossless_source(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "deep.flac", extra=["-sample_fmt", "s32", "-bits_per_raw_sample", "24"])
        make_tone(source / "float.wav", extra=["-c:a", "pcm_f32le"])
        make_tone(source / "plain.flac")
        make_tone(source / "lossy.mp3")

        for target, expected in (("wav", {"deep": "pcm_s24le", "plain": "pcm_s16le",
                                          "lossy": "pcm_s16le"}),
                                 ("aiff", {"deep": "pcm_s24be", "float": "pcm_f32be",
                                           "plain": "pcm_s16be", "lossy": "pcm_s16be"})):
            result = run_aconv("music", target, cwd=self.tmp)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for stem, codec in expected.items():
                with self.subTest(target=target, source=stem):
                    self.assertEqual(self.codecs(self.tmp / f"music_{target}" / f"{stem}.{target}"),
                                     [codec])

    def test_matroska_keeps_the_audio_as_it_is(self):
        make_tone(self.tmp / "a.flac")

        result = run_aconv("a.flac", "mka", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.codecs(self.tmp / "a_mka" / "a.mka"), ["flac"])

    def test_unstated_depth_is_judged_by_the_sample_format(self):
        original = aconv.run_ffprobe
        self.addCleanup(setattr, aconv, "run_ffprobe", original)
        for raw_bits, expected in (("0", "pcm_s32le"), ("N/A", "pcm_s32le"), ("24", "pcm_s24le")):
            with self.subTest(raw_bits=raw_bits):
                aconv.run_ffprobe = lambda args, path: (
                    f"codec_name=alac\nsample_fmt=s32p\nbits_per_raw_sample={raw_bits}\n")
                self.assertEqual(aconv.pcm_codec_for(Path("a.m4a"), "wav"), expected)

    def test_a_second_picture_cannot_fail_the_file(self):
        make_tone_with_two_pictures(self.tmp / "a.mp3")

        for target in ("m4a", "flac"):
            with self.subTest(target=target):
                result = run_aconv("a.mp3", target, "--dest", "out", cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("mjpeg", self.codecs(self.tmp / "out" / f"a.{target}"))

    def test_a_file_without_audio_says_so(self):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=red:s=64x64:d=1", "-c:v", "mpeg4", str(self.tmp / "mute.mp4")],
                       check=True, stdin=subprocess.DEVNULL)

        result = run_aconv("mute.mp4", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 1)
        self.assertIn("There is no audio track in this file.", result.stdout)

    def test_a_film_gives_up_only_its_soundtrack(self):
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1",
             "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "mpeg4", "-c:a", "aac",
             "-shortest", str(self.tmp / "clip.mp4")], check=True, stdin=subprocess.DEVNULL)

        for target in ("m4a", "mp3"):
            with self.subTest(target=target):
                result = run_aconv("clip.mp4", target, "--dest", "out", cwd=self.tmp)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(probe(self.tmp / "out" / f"clip.{target}", "stream=codec_type")[1],
                                 "audio")

    def test_the_first_audio_track_is_the_one_converted(self):
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
             "-f", "lavfi", "-i", "sine=duration=1", "-map", "0:a", "-map", "1:a",
             "-ac:a:0", "1", "-ac:a:1", "2", "-c:a", "flac", str(self.tmp / "two.mka")],
            check=True, stdin=subprocess.DEVNULL)

        result = run_aconv("two.mka", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(probe(self.tmp / "two_mp3" / "two.mp3", "stream=channels")[1], "1")


@unittest.skipUnless(os.name == "posix", "the stand-in ffmpeg is a shell script")
class WarningTest(TempDirTestCase):
    """ffmpeg can exit 0 having skipped damaged audio; that must not pass in silence."""

    def setUp(self):
        super().setUp()
        tools = self.tmp / "bin"
        fake_tool(tools, "ffmpeg",
                  '[ "$1" = -version ] && exit 0\n'
                  'while [ $# -gt 0 ]; do [ "$1" = -i ] && src=$2; out=$1; shift; done\n'
                  'echo converted > "$out"\n'
                  'case "${src##*/}" in\n'
                  'bad*) echo "invalid residual" >&2;;\n'
                  'tag*) echo "Incorrect BOM value: 0x5300" >&2\n'
                  '      echo "Error reading frame TIT2, skipped" >&2;;\n'
                  'esac\n')
        self.env = dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        (self.tmp / "music").mkdir()
        (self.tmp / "music" / "bad.wav").touch()
        (self.tmp / "music" / "good.wav").touch()
        (self.tmp / "music" / "tag.wav").touch()

    def run_cli(self, *extra):
        return subprocess.run([sys.executable, ACONV, "music", "mp3", *extra], cwd=str(self.tmp),
                              env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True)

    def test_the_summary_names_the_file_and_the_run_still_succeeds(self):
        result = self.run_cli("--progress", "none")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 file(s) converted with complaints", result.stdout)
        summary = result.stdout.split("converted with complaints")[1]
        self.assertIn("bad.wav: invalid residual", summary)
        self.assertNotIn("good.wav", summary)
        self.assertNotIn("tag.wav", summary, "a remark about a tag is not about the audio")
        self.assertTrue((self.tmp / "music_mp3" / "bad.mp3").exists(), "the output was dropped")

    def test_the_stream_carries_the_warning(self):
        result = self.run_cli("--progress", "jsonl")

        events = [json.loads(line) for line in result.stdout.splitlines()]
        done = {Path(e["source"]).name: e for e in events if e["event"] == "file_done"}
        self.assertEqual(done["bad.wav"].get("warning"), "invalid residual")
        self.assertNotIn("warning", done["good.wav"])
        self.assertEqual(events[-1]["warnings"], 1)
        self.assertIn("measured", [e["event"] for e in events])


class CancelControlTest(TempDirTestCase):
    """The registry that lets a stdin-control cancel reach ffmpeg itself.

    interrupt_main() alone stops nothing that is already running: the ffmpeg
    children never see a signal through a pipe, and the pending interrupt is
    not delivered while the main thread waits untimed on a future.
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(aconv._cancel_event.clear)

    def test_the_sweep_terminates_a_registered_process(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with aconv._live_lock:
            aconv._live_processes.add(process)
        self.addCleanup(aconv._live_processes.discard, process)

        aconv.cancel_active_conversions()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("cancel_active_conversions left the process running")

    def test_convert_file_refuses_to_start_after_a_cancel(self):
        aconv._cancel_event.set()

        error = aconv.convert_file(self.tmp / "in.wav", self.tmp / "out.mp3")

        self.assertEqual(error, "cancelled before it started")
        self.assertFalse((self.tmp / "out.mp3").exists())

    def test_a_cancel_line_on_stdin_reaches_a_running_conversion(self):
        """The wiring the end-to-end tests cannot pin down.

        Whether a real encode outlives the cancel is a race against the
        machine, so the claim that a cancel reaches what is *already running*
        is made here instead, against a process that will not finish on its
        own.
        """
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with aconv._live_lock:
            aconv._live_processes.add(process)
        self.addCleanup(aconv._live_processes.discard, process)

        # interrupt_main() would raise in the test runner's own main thread;
        # the sweep is what this test is about, so stub the interrupt out.
        original_interrupt = aconv._thread.interrupt_main
        aconv._thread.interrupt_main = lambda: None
        self.addCleanup(setattr, aconv._thread, "interrupt_main", original_interrupt)
        # start_stdin_control installs handlers on the way past; leave the
        # runner's own signal disposition as it found it.
        for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"):
            number = getattr(signal, name, None)
            if number is None:
                continue
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        original_stdin = sys.stdin
        sys.stdin = io.StringIO("cancel\n")
        self.addCleanup(setattr, sys, "stdin", original_stdin)

        aconv.start_stdin_control()

        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("a cancel line on stdin never reached the running process")


class InterruptTest(TempDirTestCase):
    """Ctrl-C has to stop the batch, not just stop reporting on it.

    ThreadPoolExecutor.shutdown(wait=True) drains the queue instead of dropping
    it, so an interrupted run used to keep starting a fresh ffmpeg for every
    remaining file with the progress bar already gone.
    """

    def _plan(self, count):
        return [(self.tmp / f"in{i}.wav", self.tmp / f"out{i}.mp3") for i in range(count)]

    def test_interrupt_drops_the_queued_conversions(self):
        # 40 files at 0.05s each is ~2s of work, interrupted after ~0.15s. With
        # the queue dropped only a handful ever start; without, all 40 do.
        plan = self._plan(40)
        started = []

        def slow_convert(source_file, dest_file, extra_args=None, overwrite=False, on_warning=None):
            started.append(source_file)
            if len(started) == 1:
                # Ctrl-C arriving mid-batch, which is the case that matters.
                # It has to be delayed rather than sent from here: signalling
                # inline interrupts the main thread while it is still submitting,
                # which never reaches the code under test.
                threading.Timer(0.15, os.kill, [os.getpid(), signal.SIGINT]).start()
            time.sleep(0.05)
            return None

        original = aconv.convert_file
        aconv.convert_file = slow_convert
        self.addCleanup(setattr, aconv, "convert_file", original)

        with self.assertRaises(KeyboardInterrupt):
            aconv.run_conversions(plan, [], workers=1, weights=None)

        # The interrupt unwinds the main thread while the pool is still settling,
        # so counting immediately would pass either way. Wait for the worker
        # threads to go quiet first: that is where the queue used to drain.
        self.assertTrue(self._wait_until_quiet(started), "the pool never settled")
        self.assertLess(len(started), 15,
                        f"the batch kept converting after the interrupt: "
                        f"{len(started)} of {len(plan)} files were started")

    @staticmethod
    def _wait_until_quiet(started, settle=0.15, rounds=3, timeout=10):
        """Wait until `started` has stopped growing for `rounds` consecutive checks."""
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            before = len(started)
            time.sleep(settle)
            if len(started) == before:
                quiet += 1
                if quiet == rounds:
                    return True
            else:
                quiet = 0
        return False

    def test_interrupt_drops_the_queued_duration_probes(self):
        """The measuring pass runs its own pool, with the same drain problem."""
        probed = []

        def slow_probe(path):
            probed.append(path)
            if len(probed) == 1:
                threading.Timer(0.15, os.kill, [os.getpid(), signal.SIGINT]).start()
            time.sleep(0.05)
            return 1.0

        original = aconv.probe_duration
        aconv.probe_duration = slow_probe
        self.addCleanup(setattr, aconv, "probe_duration", original)

        files = [self.tmp / f"in{i}.wav" for i in range(40)]
        with self.assertRaises(KeyboardInterrupt):
            aconv.measure_durations(files, workers=1)

        self.assertTrue(self._wait_until_quiet(probed), "the pool never settled")
        self.assertLess(len(probed), 15,
                        f"kept probing after the interrupt: {len(probed)} of {len(files)}")

    def test_uninterrupted_runs_convert_everything(self):
        plan = self._plan(6)
        converted = []

        def fake_convert(source_file, dest_file, extra_args=None, overwrite=False, on_warning=None):
            converted.append(source_file)
            return None

        original = aconv.convert_file
        aconv.convert_file = fake_convert
        self.addCleanup(setattr, aconv, "convert_file", original)

        success, failures = aconv.run_conversions(plan, [], workers=2, weights=None)

        self.assertEqual(success, 6)
        self.assertEqual(failures, [])
        self.assertEqual(len(converted), 6)

    def test_failures_are_counted_but_do_not_stop_the_batch(self):
        plan = self._plan(4)

        def flaky_convert(source_file, dest_file, extra_args=None, overwrite=False, on_warning=None):
            if source_file.name == "in2.wav":
                return "synthetic"
            return None

        original = aconv.convert_file
        aconv.convert_file = flaky_convert
        self.addCleanup(setattr, aconv, "convert_file", original)

        success, failures = aconv.run_conversions(plan, [], workers=2, weights=None)

        self.assertEqual(success, 3)
        self.assertEqual(failures, [(self.tmp / "in2.wav", "synthetic")])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class ScriptableFlagsTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "music"
        self.source.mkdir()
        make_tone(self.source / "song.wav", frequency=440)
        make_tone(self.source / "song.mp3", frequency=660)
        self.original = (self.source / "song.mp3").read_bytes()

    def test_on_existing_copy_without_a_tty(self):
        result = run_aconv("music", "mp3", "--on-existing", "copy", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout)
        dest = self.tmp / "music_mp3"
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["song.mp3", "song_wav.mp3"])
        self.assertEqual((dest / "song.mp3").read_bytes(), self.original)

    def test_on_existing_move_needs_no_confirmation(self):
        """A script cannot answer a confirmation prompt, so the flag is the consent."""
        result = run_aconv("music", "mp3", "--on-existing", "move", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse((self.source / "song.mp3").exists())
        self.assertEqual((self.tmp / "music_mp3" / "song.mp3").read_bytes(), self.original)

    def test_dry_run_writes_nothing(self):
        result = run_aconv("music", "mp3", "--on-existing", "copy", "--dry-run", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse((self.tmp / "music_mp3").exists(), "dry run created the destination")
        self.assertIn("copying", result.stdout)
        self.assertIn("converting", result.stdout)
        self.assertIn("song_wav.mp3", result.stdout)

    def test_skip_existing_leaves_finished_outputs_alone(self):
        first = run_aconv("music", "mp3", cwd=self.tmp)
        self.assertEqual(first.returncode, 0, first.stderr)
        output = self.tmp / "music_mp3" / "song.mp3"
        output.write_bytes(b"sentinel")

        second = run_aconv("music", "mp3", "--skip-existing", cwd=self.tmp)

        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertIn("--skip-existing", second.stdout)
        self.assertEqual(output.read_bytes(), b"sentinel", "an existing output was re-encoded")

    def test_skip_existing_also_covers_copies(self):
        first = run_aconv("music", "mp3", "--on-existing", "copy", cwd=self.tmp)
        self.assertEqual(first.returncode, 0, first.stderr)
        copied = self.tmp / "music_mp3" / "song.mp3"
        copied.write_bytes(b"sentinel")

        second = run_aconv("music", "mp3", "--on-existing", "copy", "--skip-existing", cwd=self.tmp)

        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertEqual(copied.read_bytes(), b"sentinel", "an existing copy was overwritten")

    def test_skip_existing_does_not_move_onto_an_existing_destination(self):
        first = run_aconv("music", "mp3", "--on-existing", "copy", cwd=self.tmp)
        self.assertEqual(first.returncode, 0, first.stderr)

        second = run_aconv("music", "mp3", "--on-existing", "move", "--skip-existing", cwd=self.tmp)

        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertTrue((self.source / "song.mp3").exists(),
                        "the original was moved onto a destination that already existed")

    def test_no_input_requires_the_positional_arguments(self):
        result = run_aconv("--no-input", cwd=self.tmp)

        self.assertEqual(result.returncode, 1)
        self.assertIn("source is required", result.stdout)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class JsonlProtocolTest(TempDirTestCase):
    """The --progress jsonl contract: pure JSON on stdout, humans on stderr.

    The event stream is what a GUI or any other machine consumer parses, so
    these tests pin the field names and the ordering guarantees, not just
    that something JSON-shaped comes out.
    """

    def setUp(self):
        super().setUp()
        # run_aconv resolves the paths it prints, so resolve ours too or none
        # of the source/dest assertions would compare equal on macOS.
        self.tmp = self.tmp.resolve()

    def events(self, result):
        """Parse stdout as one JSON object per line; anything else fails."""
        events = []
        for line in result.stdout.splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                self.fail(f"stdout is not pure JSON: {line!r}")
        return events

    def test_full_event_stream_for_a_real_conversion(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav", frequency=440)
        make_tone(source / "b.flac", frequency=550)
        make_tone(source / "keep.mp3", frequency=660)

        result = run_aconv("music", "mp3", "--progress", "jsonl",
                           "--on-existing", "copy", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.events(result)
        self.assertEqual(events[0],
                         {"event": "hello", "protocol": 1, "version": aconv.__version__})
        kinds = [e["event"] for e in events]
        scan = events[kinds.index("scan")]
        self.assertEqual((scan["found"], scan["to_convert"], scan["already_in_format"]),
                         (3, 2, 1))
        plan = events[kinds.index("plan")]
        self.assertEqual((plan["keep"], plan["convert"], plan["remux"], plan["on_existing"]),
                         (1, 2, 0, "copy"))
        self.assertEqual(plan["dest"], str(self.tmp / "music_mp3"))
        self.assertEqual(events[kinds.index("keep_done")]["count"], 1)
        probes = [e for e in events if e["event"] == "probe"]
        self.assertEqual(probes[-1], {"event": "probe", "done": 2, "total": 2})
        done_for = [e["source"] for e in events if e["event"] == "file_done"]
        self.assertEqual(sorted(done_for),
                         sorted([str(source / "a.wav"), str(source / "b.flac")]))
        for e in events:
            if e["event"] == "file_done":
                self.assertIsInstance(e["seconds"], float)
        # Every file_start precedes its file_done.
        for src in done_for:
            start_at = next(i for i, e in enumerate(events)
                            if e["event"] == "file_start" and e["source"] == src)
            done_at = next(i for i, e in enumerate(events)
                           if e["event"] == "file_done" and e["source"] == src)
            self.assertLess(start_at, done_at)
        self.assertEqual(events[-1], {"event": "done", "converted": 2, "failed": 0, "warnings": 0})
        self.assertIn("Conversion complete!", result.stderr,
                      "the human summary did not go to stderr")

    def test_ffmpeg_failure_emits_file_failed(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "good.wav")
        (source / "broken.flac").write_text("this is not audio at all\n")

        result = run_aconv("music", "mp3", "--progress", "jsonl", cwd=self.tmp)

        self.assertEqual(result.returncode, 1, result.stderr)
        events = self.events(result)
        failed = [e for e in events if e["event"] == "file_failed"]
        self.assertEqual([e["source"] for e in failed], [str(source / "broken.flac")])
        self.assertNotEqual(failed[0]["error"].strip(), "",
                            "file_failed carried no ffmpeg stderr")
        self.assertEqual(events[-1], {"event": "done", "converted": 1, "failed": 1, "warnings": 0})

    def test_plan_counts_convert_and_remux_disjointly(self):
        # A consumer totals the batch as convert + remux, so a remuxed file
        # must not be counted under both fields.
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "song.mka", extra=["-c:a", "flac"])
        make_tone(source / "other.wav")

        result = run_aconv("music", "flac", "--progress", "jsonl", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.events(result)
        plan = next(e for e in events if e["event"] == "plan")
        self.assertEqual((plan["convert"], plan["remux"]), (1, 1))
        actions = sorted(e["action"] for e in events if e["event"] == "file_start")
        self.assertEqual(actions, ["convert", "remux"])

    def test_dry_run_emits_plan_items_and_writes_nothing(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "song.wav")
        make_tone(source / "keep.mp3")

        result = run_aconv("music", "mp3", "--progress", "jsonl", "--dry-run",
                           "--on-existing", "copy", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        items = [e for e in self.events(result) if e["event"] == "plan_item"]
        self.assertEqual(
            sorted((e["action"], e["source"], e["dest"]) for e in items),
            sorted([("copy", str(source / "keep.mp3"),
                     str(self.tmp / "music_mp3" / "keep.mp3")),
                    ("convert", str(source / "song.wav"),
                     str(self.tmp / "music_mp3" / "song.mp3"))]))
        self.assertFalse((self.tmp / "music_mp3").exists(), "dry run created the destination")

    def test_missing_source_emits_an_error_event(self):
        result = run_aconv("--progress", "jsonl", cwd=self.tmp)

        self.assertEqual(result.returncode, 1)
        events = self.events(result)
        self.assertEqual(events[0]["event"], "hello")
        self.assertEqual(events[-1]["event"], "error")
        self.assertIn("source is required", events[-1]["message"])

    def test_stdin_control_cancel_stops_the_run(self):
        source = self.tmp / "music"
        source.mkdir()
        # Long enough that the batch cannot finish before the cancel lands.
        for i in range(5):
            make_tone(source / f"tone{i}.wav", duration=20)

        process = subprocess.Popen(
            [sys.executable, ACONV, "music", "mp3", "--progress", "jsonl",
             "--stdin-control", "--workers", "1"],
            cwd=str(self.tmp), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        events = []
        try:
            for line in process.stdout:
                events.append(json.loads(line))
                if events[-1]["event"] == "file_start":
                    process.stdin.write("cancel\n")
                    process.stdin.flush()
                    break
            events.extend(json.loads(line) for line in process.stdout)
            code = process.wait(timeout=120)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            stderr = process.stderr.read()
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

        self.assertEqual(code, 130, stderr)
        kinds = [e["event"] for e in events]
        self.assertIn("interrupted", kinds)
        self.assertIn("dropped", events[kinds.index("interrupted")])
        self.assertNotIn("done", kinds, "the batch ran to completion despite the cancel")
        self.assertNotIn("file_failed", kinds, "cancelled files were reported as failures")
        self.assertEqual(kinds.count("interrupted"), 1)
        # Whatever was mid-flight when the cancel landed must have finished
        # whole or been removed, never left truncated.
        dest = self.tmp / "music_mp3"
        if dest.exists():
            for output in dest.iterdir():
                returncode, duration = probe(output, "format=duration")
                self.assertEqual(returncode, 0, f"{output.name} was left unreadable")
                self.assertAlmostEqual(float(duration), 20.0, delta=1.0,
                                       msg=f"{output.name} was left truncated")

    @unittest.skipUnless(os.name == "posix", "SIGTERM delivery is POSIX-only")
    def test_sigterm_cleans_up_like_a_cancel(self):
        # A controller that gives up on the stdin channel falls back to
        # terminating the process; that must behave like a cancel (drop the
        # batch, exit 130, leave nothing truncated) rather than kill aconv
        # and leave an orphaned encoder writing a partial file.
        #
        # A batch rather than one long file: how much of a single encode
        # survives the signal is a race against the machine, but a queue that
        # cannot drain in the signal's window makes the outcome the same
        # everywhere.
        source = self.tmp / "music"
        source.mkdir()
        for i in range(5):
            make_tone(source / f"tone{i}.wav", duration=20)

        process = subprocess.Popen(
            [sys.executable, ACONV, "music", "mp3", "--progress", "jsonl",
             "--stdin-control", "--workers", "1"],
            cwd=str(self.tmp), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        events = []
        try:
            for line in process.stdout:
                events.append(json.loads(line))
                if events[-1]["event"] == "file_start":
                    process.send_signal(signal.SIGTERM)
                    break
            events.extend(json.loads(line) for line in process.stdout)
            code = process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            stderr = process.stderr.read()
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

        self.assertEqual(code, 130, stderr)
        self.assertNotIn("done", [e["event"] for e in events],
                         "the batch ran to completion despite the SIGTERM")
        # Whatever the signal caught mid-encode is either finished whole or
        # gone; a truncated output would make a later --skip-existing resume
        # trust a broken file.
        dest = self.tmp / "music_mp3"
        if dest.exists():
            for output in dest.iterdir():
                returncode, duration = probe(output, "format=duration")
                self.assertEqual(returncode, 0, f"{output.name} was left unreadable")
                self.assertAlmostEqual(float(duration), 20.0, delta=1.0,
                                       msg=f"{output.name} was left truncated")

    @unittest.skipUnless(os.name == "posix", "preexec_fn is POSIX-only")
    def test_stdin_control_cancel_works_with_sigint_ignored(self):
        # A shell starts background jobs with SIGINT ignored, the child
        # inherits that through exec, and interrupt_main() is then a silent
        # no-op: without a restored handler the cancel channel does nothing
        # and the batch runs to completion.
        source = self.tmp / "music"
        source.mkdir()
        for i in range(3):
            make_tone(source / f"tone{i}.wav", duration=20)

        process = subprocess.Popen(
            [sys.executable, ACONV, "music", "mp3", "--progress", "jsonl",
             "--stdin-control", "--workers", "1"],
            cwd=str(self.tmp), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        events = []
        try:
            for line in process.stdout:
                events.append(json.loads(line))
                if events[-1]["event"] == "file_start":
                    process.stdin.write("cancel\n")
                    process.stdin.flush()
                    break
            events.extend(json.loads(line) for line in process.stdout)
            code = process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            stderr = process.stderr.read()
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

        self.assertEqual(code, 130, stderr)
        self.assertNotIn("done", [e["event"] for e in events],
                         "the batch ran to completion despite the cancel")

    def test_default_mode_emits_no_json_and_is_unchanged(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        result = run_aconv("music", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("{", result.stdout)
        self.assertIn("Found 1 audio files. Converting to .mp3...", result.stdout)
        self.assertIn(f"Destination: {self.tmp / 'music_mp3'}", result.stdout)
        self.assertIn("Conversion complete! 1/1 files successfully converted.",
                      result.stdout)

    def test_progress_none_keeps_the_human_output_without_a_bar(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        result = run_aconv("music", "mp3", "--progress", "none", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Conversion complete! 1/1 files successfully converted.",
                      result.stdout)
        self.assertEqual(result.stderr, "", "something other than the bar wrote to stderr")
        self.assertTrue((self.tmp / "music_mp3" / "a.mp3").is_file())

    def test_jsonl_never_imports_tqdm(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")
        script = (
            "import sys\n"
            "import aconv\n"
            "options = aconv.resolve_options([sys.argv[1], 'mp3', '--progress', 'jsonl'])\n"
            "aconv.execute(options)\n"
            "assert 'tqdm' not in sys.modules, 'a jsonl run imported tqdm'\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(source)],
            cwd=str(Path(ACONV).parent), stdin=subprocess.DEVNULL,
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
class SourceSelectionTest(TempDirTestCase):
    def test_a_named_file_converts_whatever_its_extension(self):
        """ffmpeg reads more containers than the directory scan lists."""
        make_tone(self.tmp / "book.m4b", extra=["-c:a", "aac"])

        result = run_aconv("book.m4b", "mp3", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.tmp / "book_mp3" / "book.mp3").is_file())

    def test_destination_inside_the_source_is_not_rescanned(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        first = run_aconv("music", "flac", "--dest", "music/out", cwd=self.tmp)
        second = run_aconv("music", "flac", "--dest", "music/out", cwd=self.tmp)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        produced = sorted(str(p.relative_to(self.tmp)) for p in source.rglob("*") if p.is_file())
        self.assertEqual(produced, ["music/a.wav", "music/out/a.flac"],
                         "the destination was picked up as a source")

    def test_converting_in_place_still_finds_the_sources(self):
        """--dest pointing at the source must not exclude the whole tree."""
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "a.wav")

        result = run_aconv("music", "mp3", "--dest", "music", cwd=self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((source / "a.mp3").is_file())
        self.assertTrue((source / "a.wav").is_file())

    def test_durations_measure_the_progress_bar_weights(self):
        source = self.tmp / "music"
        source.mkdir()
        make_tone(source / "short.wav", duration=1)
        make_tone(source / "long.wav", duration=3)

        durations = aconv.measure_durations(
            [source / "short.wav", source / "long.wav"], workers=2)

        self.assertIsNotNone(durations, "ffprobe is present, so durations should be available")
        self.assertAlmostEqual(durations[0], 1.0, places=1)
        self.assertAlmostEqual(durations[1], 3.0, places=1)

    def test_durations_are_all_or_nothing(self):
        (self.tmp / "broken.wav").write_text("not audio\n")
        self.assertIsNone(aconv.measure_durations([self.tmp / "broken.wav"], workers=1))


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg and ffprobe are required")
@unittest.skipUnless(pty is not None, "pty is not available on this platform")
class InteractiveExistingFilesTest(TempDirTestCase):
    """The copy and move paths for files already in the target format.

    These need a TTY, and they are where the destination collision used to
    destroy the very file the user asked to keep.
    """

    def setUp(self):
        super().setUp()
        self.source = self.tmp / "music"
        self.source.mkdir()
        make_tone(self.source / "song.wav", frequency=440)
        make_tone(self.source / "song.mp3", frequency=660)
        self.original = (self.source / "song.mp3").read_bytes()

    def test_copied_original_is_not_overwritten_by_a_conversion(self):
        # Uppercase on purpose: the answers are case-insensitive.
        code, output = run_aconv_interactive("music", "mp3", cwd=self.tmp, feed="\nC\n")

        self.assertEqual(code, 0, output)
        dest = self.tmp / "music_mp3"
        self.assertEqual(sorted(p.name for p in dest.iterdir()),
                         ["song.mp3", "song_wav.mp3"])
        self.assertEqual((dest / "song.mp3").read_bytes(), self.original,
                         "the copied original was overwritten by a conversion")

    def test_moved_original_survives(self):
        code, output = run_aconv_interactive("music", "mp3", cwd=self.tmp, feed="\nM\nYES\n")

        self.assertEqual(code, 0, output)
        dest = self.tmp / "music_mp3"
        self.assertEqual(sorted(p.name for p in dest.iterdir()),
                         ["song.mp3", "song_wav.mp3"])
        self.assertEqual((dest / "song.mp3").read_bytes(), self.original,
                         "the moved original was overwritten and is now lost")
        self.assertFalse((self.source / "song.mp3").exists(), "move left the original in place")

    def test_move_without_confirmation_falls_back_to_skip(self):
        code, output = run_aconv_interactive("music", "mp3", cwd=self.tmp, feed="\nm\nno\n")

        self.assertEqual(code, 0, output)
        self.assertIn("Move cancelled", output)
        self.assertTrue((self.source / "song.mp3").exists(), "a cancelled move removed the original")
        self.assertEqual(sorted(p.name for p in (self.tmp / "music_mp3").iterdir()), ["song.mp3"])

    def test_a_full_command_line_does_not_ask_about_the_extension_filter(self):
        code, output = run_aconv_interactive("music", "mp3", cwd=self.tmp, feed="s\n")

        self.assertEqual(code, 0, output)
        self.assertNotIn("specific source extension", output)

    def test_a_bare_invocation_still_asks_for_everything(self):
        code, output = run_aconv_interactive(cwd=self.tmp, feed="music\nmp3\n\ns\n")

        self.assertEqual(code, 0, output)
        self.assertIn("Enter the source directory", output)
        self.assertIn("specific source extension", output)
        # song.mp3 was skipped, so it reserves nothing and the conversion of
        # song.wav is free to take the plain name.
        self.assertEqual([p.name for p in (self.tmp / "music_mp3").iterdir()], ["song.mp3"])

    def test_no_input_never_prompts_on_a_tty(self):
        code, output = run_aconv_interactive("music", "mp3", "--no-input", cwd=self.tmp, feed="")

        self.assertEqual(code, 0, output)
        self.assertNotIn("Would you like to", output)
        self.assertIn("skipping files already in the target format", output)

    def test_closed_stdin_on_a_tty_does_not_traceback(self):
        # EOT at a prompt is what raised an unhandled EOFError before. One EOT
        # ends one read, so send one for each of the two prompts on this path.
        code, output = run_aconv_interactive("music", "mp3", cwd=self.tmp, feed="\x04\x04")

        self.assertNotIn("Traceback", output)
        self.assertNotIn("EOFError", output)
        self.assertEqual(code, 0, output)


class CliValidationTest(TempDirTestCase):
    def test_version_is_reported_without_needing_a_source(self):
        result = run_aconv("--version", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"aconv {aconv.__version__}")

    def test_bitrate_and_quality_are_mutually_exclusive(self):
        source = self.tmp / "music"
        source.mkdir()

        result = run_aconv("music", "mp3", "--bitrate", "320k", "--quality", "2", cwd=self.tmp)

        self.assertEqual(result.returncode, 2)
        self.assertIn("not allowed with", result.stderr)

    def test_zero_workers_is_rejected(self):
        result = run_aconv("music", "mp3", "--workers", "0", cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        self.assertIn("--workers must be a positive integer", result.stdout)

    def test_missing_source_is_reported(self):
        result = run_aconv("nope", "mp3", cwd=self.tmp)
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not exist", result.stdout)

    def test_stdin_control_requires_jsonl(self):
        result = run_aconv("music", "mp3", "--stdin-control", cwd=self.tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--stdin-control requires --progress jsonl", result.stderr)


class AsciiSourceTest(unittest.TestCase):
    """Every tracked text file stays ASCII.

    Typographic characters reach these files by being pasted rather than
    typed: an em dash from an editor, a single-character ellipsis in a label,
    a decorative arrow. They survive review because they look right, then
    turn up in a terminal that cannot render them. Cheaper to forbid the
    whole class than to argue about each one.
    """

    TEXT_SUFFIXES = {'.py', '.md', '.yml', '.yaml', '.txt', '.cfg', '.toml'}
    TEXT_NAMES = {'.gitignore', 'LICENSE'}

    def test_no_tracked_text_file_has_non_ascii(self):
        repo = Path(__file__).resolve().parent
        listing = subprocess.run(['git', 'ls-files'], cwd=str(repo),
                                 stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True)
        if listing.returncode != 0:
            self.skipTest("not a git checkout")
        offenders = {}
        for name in listing.stdout.split():
            path = repo / name
            if path.suffix not in self.TEXT_SUFFIXES and path.name not in self.TEXT_NAMES:
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError):
                continue
            found = sorted({char for char in text if ord(char) > 127})
            if found:
                offenders[name] = found
        self.assertEqual(offenders, {},
                         "non-ASCII characters in tracked text files")


if __name__ == "__main__":
    unittest.main()
