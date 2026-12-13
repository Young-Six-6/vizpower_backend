"""Offline MP4 -> WRF regressions; no course data, server or external fixtures.

Run from the repository root:
    python -m unittest discover -s tests -p test_wrf_ffmpeg_regression.py -v

The mock suite requires only Python. The integration suite requires an FFmpeg
build with lavfi, libx264, AAC and libopus; set WRF_TEST_FFMPEG to its path if
it is not on PATH. Integration tests are skipped if FFmpeg cannot be found.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from backend import wrf_gen as wrf


# Deliberately synthetic parser inputs (not claimed to be decodable media).
# Two AUD-delimited AUs, the first with an IDR; above the ES size guard.
_ANNEXB = (b"\x00\x00\x01\x09\x10\x00\x00\x01\x65" + b"\x88" * 600
           + b"\x00\x00\x01\x09\x30\x00\x00\x01\x41" + b"\x99" * 600)
_PACKETS = [b"\x78\x01\x02", b"\xf8\xff\xfe"]


def _ogg_page(*packets):
    # The production parser reads the page lacing table, not the checksum.
    assert all(0 < len(packet) < 255 for packet in packets)
    return (b"OggS" + bytes(22) + bytes([len(packets)])
            + bytes(map(len, packets)) + b"".join(packets))


_OGG = _ogg_page(b"OpusHead", b"OpusTags", *_PACKETS)
_AUDIO_ERROR = b"Unknown encoder 'libopus' (offline injected error)"


def _completed(cmd, code=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(cmd, code, stdout, stderr)


def _probe_stderr(has_audio):
    # ffmpeg -i without an output normally returns 1, including on valid input.
    result = (b"Duration: 00:00:01.20, start: 0.000000\n"
              b"Stream #0:0: Video: h264, yuv420p, 160x120, 10 fps\n")
    if has_audio:
        result += b"Stream #0:1: Audio: aac, 48000 Hz, mono\n"
    return result


class _ConversionAssertions:
    def assert_valid_wrf(self, path, info, *, has_audio):
        self.assertTrue(path.is_file())
        self.assertTrue(info["video"])
        self.assertEqual(info["audio"], has_audio)
        self.assertEqual(info["audio_packets"] > 0, has_audio)
        self.assertEqual(bool(info["header"]["attrib"] & wrf.REC_ATTRIB_AUDIO),
                         has_audio)
        result = wrf.verify_wrf(str(path))
        self.assertTrue(result["ok"], result["errors"])
        checkpoints = wrf.verify_native_video_checkpoints(str(path))
        self.assertTrue(checkpoints["ok"], checkpoints["errors"])
        self.assertTrue(checkpoints["checkpoints"])
        events = [ev for _, ev, _ in result["elements"]]
        self.assertIn(wrf.REC_VIDEO_IFRAME2, events)
        self.assertIn(wrf.REC_VIDEO2, events)
        count = events.count(wrf.REC_AUDIO) + events.count(wrf.REC_AUDIO_MUTE)
        self.assertEqual(count, info["audio_packets"])
        self.assertEqual(count > 0, has_audio)
        self.assertEqual(events.count(wrf.REC_AUDIO_MUTE), info["audio_mute_packets"])
        self.assertEqual(events[-1], wrf.REC_FILE_END)
        timestamps = [t for t, _, _ in result["elements"]]
        self.assertEqual(timestamps, sorted(timestamps))
        # Check the audio bit in the on-disk header, not only the returned dict.
        self.assertEqual(bool(wrf.wrf_meta(str(path))["attrib"] & wrf.REC_ATTRIB_AUDIO),
                         has_audio)

    def convert(self, output, source, ffmpeg, **kwargs):
        return wrf.build_wrf_from_mp4(
            str(output), str(source), ffmpeg=str(ffmpeg), width=160, height=120,
            start_time=100000, target_fps=10, video_threads=1,
            opening_mode="native", **kwargs)


class OfflineUnitTests(_ConversionAssertions, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wrf-regression-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "synthetic.mp4"
        self.output = self.root / "synthetic.wrf"

    def _fake_run(self, *, has_audio=True, audio_failure=False):
        def run(cmd, **kwargs):
            if "-c:a" in cmd:
                if not has_audio:
                    self.fail("Opus encoder invoked for video without audio")
                if audio_failure:
                    return _completed(cmd, 1, stderr=_AUDIO_ERROR)
                return _completed(cmd, stdout=_OGG)
            if "-c:v" in cmd:
                self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
                return _completed(cmd, stdout=_ANNEXB)
            self.assertEqual(cmd[1:3], ["-hide_banner", "-i"])
            return _completed(cmd, 1, stderr=_probe_stderr(has_audio))
        return run

    def test_normal_conversion_mocked(self):
        with mock.patch.object(wrf.subprocess, "run", side_effect=self._fake_run()) as run:
            info = self.convert(self.output, self.source, "ffmpeg-stub")
        self.assertEqual(run.call_count, 3)  # probe + video + audio (parallel)
        self.assert_valid_wrf(self.output, info, has_audio=True)
        self.assertEqual(info["audio_packets"], 2)
        self.assertEqual(info["audio_mute_packets"], 1)

    def test_missing_ffmpeg(self):
        # A nonexistent absolute path is deterministic even when FFmpeg is installed.
        missing = self.root / "missing-ffmpeg.exe"
        with self.assertRaises(FileNotFoundError):
            self.convert(self.output, self.source, missing)
        self.assertFalse(self.output.exists())
        with self.assertRaises(FileNotFoundError):
            wrf._ffmpeg_opus_packets(str(missing), str(self.source),
                                     sample_rate=48000, bit_rate=32000)

    def test_audio_failure_preserves_stderr_no_video_fallback(self):
        with mock.patch.object(wrf.subprocess, "run", return_value=_completed(
                [], 1, stderr=_AUDIO_ERROR)) as run, mock.patch.object(
                wrf, "_ffmpeg_annexb_with_aud") as video:
            with self.assertRaises(RuntimeError) as exc:
                wrf._ffmpeg_opus_packets("ffmpeg-stub", str(self.source),
                                         sample_rate=48000, bit_rate=32000)
        self.assertIn("ffmpeg Opus", str(exc.exception))
        self.assertIn(_AUDIO_ERROR.decode(), str(exc.exception))
        run.assert_called_once()
        self.assertIn("libopus", run.call_args.args[0])
        video.assert_not_called()

    def test_audio_failure_propagates_from_worker(self):
        with mock.patch.object(wrf.subprocess, "run", side_effect=self._fake_run(
                audio_failure=True)) as run:
            with self.assertRaises(RuntimeError) as exc:
                self.convert(self.output, self.source, "ffmpeg-stub")
        self.assertIn("ffmpeg Opus", str(exc.exception))
        self.assertIn(_AUDIO_ERROR.decode(), str(exc.exception))
        self.assertFalse(self.output.exists())
        self.assertEqual(run.call_count, 3)

    def test_no_audio_track_skips_opus(self):
        with mock.patch.object(wrf.subprocess, "run", side_effect=self._fake_run(
                has_audio=False)) as run, mock.patch.object(wrf, "_ffmpeg_opus_packets") as opus:
            info = self.convert(self.output, self.source, "ffmpeg-stub")
        opus.assert_not_called()
        self.assertEqual(run.call_count, 2)
        self.assert_valid_wrf(self.output, info, has_audio=False)
        self.assertEqual(info["audio_mute_packets"], 0)

    def test_gpu_failure_falls_back_to_cpu_once(self):
        for encoder in ("nvenc", "qsv", "amf"):
            with self.subTest(encoder=encoder), mock.patch.object(
                    wrf.subprocess, "run", side_effect=[
                        _completed([], 1, stderr=b"GPU unavailable"),
                        _completed([], stdout=_ANNEXB)]) as run, self.assertLogs(
                            wrf.log, level="WARNING") as logs:
                result = wrf._ffmpeg_annexb_with_aud(
                    "ffmpeg-stub", str(self.source), scale=True, width=160, height=120,
                    fps=10, crf=21, gop_frames=10, duration_s=1, encoder=encoder, threads=1)
                self.assertEqual(result, _ANNEXB)
                self.assertEqual(run.call_count, 2)
                gpu, cpu = [call.args[0] for call in run.call_args_list]
                self.assertEqual(gpu[gpu.index("-c:v") + 1], "h264_" + encoder)
                self.assertEqual(cpu[cpu.index("-c:v") + 1], "libx264")
                for flag, expected in (("-t", "1"), ("-r", "10"), ("-g", "10"),
                                       ("-crf", "21"), ("-threads", "1")):
                    self.assertEqual(cpu[cpu.index(flag) + 1], expected)
                self.assertEqual(gpu[gpu.index("-vf") + 1], cpu[cpu.index("-vf") + 1])
                self.assertIn("GPU unavailable", "\n".join(logs.output))

    def test_cpu_failure_after_gpu_is_not_retried(self):
        with mock.patch.object(wrf.subprocess, "run", side_effect=[
                _completed([], 1, stderr=b"GPU unavailable"),
                _completed([], 1, stderr=b"CPU failed")]) as run, self.assertLogs(
                    wrf.log, level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg H264.*CPU failed"):
                wrf._ffmpeg_annexb_with_aud("ffmpeg-stub", str(self.source), scale=True,
                                             encoder="nvenc")
        self.assertEqual(run.call_count, 2)

    def test_copy_failure_does_not_retry_cpu(self):
        with mock.patch.object(wrf.subprocess, "run", return_value=_completed(
                [], 1, stderr=b"copy failed")) as run:
            with self.assertRaisesRegex(RuntimeError, "ffmpeg H264.*copy failed"):
                wrf._ffmpeg_annexb_with_aud("ffmpeg-stub", str(self.source), scale=False,
                                             encoder="nvenc")
        run.assert_called_once()
        self.assertIn("copy", run.call_args.args[0])


class RealFFmpegTests(_ConversionAssertions, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured = os.environ.get("WRF_TEST_FFMPEG")
        cls.ffmpeg = shutil.which(configured or "ffmpeg")
        if cls.ffmpeg is None:
            if configured:
                raise RuntimeError("WRF_TEST_FFMPEG does not identify an executable: " + configured)
            raise unittest.SkipTest("FFmpeg not installed; mock tests still run")
        cls.tmp = tempfile.TemporaryDirectory(prefix="wrf-lavfi-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.av = cls.root / "synthetic-av.mp4"
        cls.silent = cls.root / "synthetic-video-only.mp4"
        for path, audio in ((cls.av, True), (cls.silent, False)):
            cmd = [cls.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                   "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10"]
            if audio:
                cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                        "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac"]
            else:
                cmd += ["-map", "0:v:0", "-an"]
            cmd += ["-t", "2", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(path)]
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            if p.returncode:
                raise RuntimeError("Synthetic MP4 generation failed: " + p.stderr.decode(errors="replace"))

    def test_real_av_conversion(self):
        output = self.root / "av.wrf"
        info = self.convert(output, self.av, self.ffmpeg)
        self.assert_valid_wrf(output, info, has_audio=True)
        self.assertGreater(info["audio_packets"], 50)

    def test_real_video_without_audio(self):
        output = self.root / "silent.wrf"
        with mock.patch.object(wrf, "_ffmpeg_opus_packets", wraps=wrf._ffmpeg_opus_packets) as opus:
            info = self.convert(output, self.silent, self.ffmpeg)
        opus.assert_not_called()
        self.assert_valid_wrf(output, info, has_audio=False)

    def test_real_ffmpeg_audio_encoder_error(self):
        output = self.root / "failed.wrf"
        real_run = subprocess.run
        bad_encoder = "__wrf_test_nonexistent_audio_encoder__"
        failures = []

        def run(cmd, **kwargs):
            cmd = list(cmd)
            if "-c:a" in cmd:
                cmd[cmd.index("-c:a") + 1] = bad_encoder
                p = real_run(cmd, timeout=30, **kwargs)
                failures.append(p)
                return p
            return real_run(cmd, timeout=30, **kwargs)

        with mock.patch.object(wrf.subprocess, "run", side_effect=run) as patched:
            with self.assertRaises(RuntimeError) as exc:
                self.convert(output, self.av, self.ffmpeg)
        self.assertEqual(len(failures), 1)
        self.assertNotEqual(failures[0].returncode, 0)
        detail = failures[0].stderr.decode(errors="ignore")[-400:]
        self.assertIn(bad_encoder, detail)
        self.assertIn("ffmpeg Opus", str(exc.exception))
        self.assertIn(detail, str(exc.exception))
        self.assertFalse(output.exists())
        self.assertEqual(patched.call_count, 3)


if __name__ == "__main__":
    unittest.main()
