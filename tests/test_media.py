import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from protection_container import media


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.input = self.root / "source.mkv"
        self.output = self.root / "output"
        self.output.mkdir()

    def test_isolation_and_cleanup_on_decoder_error(self):
        self.input.write_bytes(b"fixture")
        with patch.object(media, "run_bounded") as run:
            run.side_effect = [(1, b"", b"Invalid data found"), (0, b"")]
            with self.assertRaises(media.MediaError) as caught:
                media._container(self.input, "local-image", 1000, 1000, "input-probe",
                                 "/usr/bin/ffprobe", [], 10, source_errors=True)
        self.assertEqual(caught.exception.error_code, "source_media")
        launch = run.call_args_list[0].args[0]
        for flag in ("--rm", "--network=none", "--read-only", "--cap-drop=ALL",
                     "--security-opt=no-new-privileges", "--pull=never"):
            self.assertIn(flag, launch)
        self.assertEqual(launch[launch.index("--user") + 1], "1000:1000")
        self.assertEqual(launch.count("--mount"), 1)
        self.assertIn(f"type=bind,source={self.input},target=/input,readonly", launch)
        name = launch[launch.index("--name") + 1]
        self.assertEqual(run.call_args_list[1].args[0], [media.DOCKER, "rm", "--force", name])

    def test_unexpected_files_and_hardlinks_block_publication(self):
        movie = self.output / "movie.mp4"
        movie.write_bytes(b"fixture")
        another = self.output / "unexpected.txt"
        another.write_text("fixture")
        with self.assertRaisesRegex(media.MediaError, "unexpected output"):
            media.verify(movie, "local-image", 1000, 1000)
        another.unlink()
        os.link(movie, self.root / "outside")
        with self.assertRaisesRegex(media.MediaError, "single-link"):
            media.verify(movie, "local-image", 1000, 1000)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "requires local FFmpeg to exercise codecs on synthetic inputs")
    def test_transcode_and_full_decode_of_generated_clip(self):
        # All input for this test is generated here. No host codec reads user media.
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "color=c=blue:s=128x72:r=10", "-f", "lavfi", "-i",
            "anullsrc=r=44100:cl=mono", "-t", "1", "-c:v", "mpeg4",
            "-c:a", "pcm_s16le", "-metadata", "title=private source metadata", str(self.input)
        ], check=True, timeout=30)
        phases = []

        def run_fixture(path, image, uid, gid, phase, program, args, timeout, output_dir=None, **options):
            phases.append(phase)
            host_args = []
            for arg in args:
                if arg == "/input":
                    arg = str(path)
                elif arg.startswith("/output/"):
                    arg = str(output_dir / Path(arg).name)
                host_args.append(arg)
            return subprocess.run([Path(program).name, *host_args], capture_output=True,
                                  check=True, timeout=min(timeout, 30)).stdout

        with patch.object(media, "_container", side_effect=run_fixture):
            movie, timing = media.encode(self.input, self.output, "local-image", 1000, 1000)
            media.verify(movie, "local-image", 1000, 1000, source=timing)
        self.assertEqual(movie, self.output / "movie.mp4")
        self.assertEqual(phases[-2:], ["output-probe", "decode-check"])
        self.assertIn("encode", phases)
        tags = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                                        "format_tags=title", "-of", "json", str(movie)], timeout=15)
        self.assertNotIn(b"private source metadata", tags)


if __name__ == "__main__":
    unittest.main()
