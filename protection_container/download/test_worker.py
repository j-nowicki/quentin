"""Offline regression tests for the disposable download worker."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys
import types


spec = importlib.util.spec_from_file_location("download_worker", Path(__file__).with_name("worker.py"))
worker = importlib.util.module_from_spec(spec)
flags = types.SimpleNamespace(flag_executable=1, flag_symlink=2, flag_pad_file=4)
with patch.dict(sys.modules, {"libtorrent": types.SimpleNamespace(file_storage=flags)}):
    spec.loader.exec_module(worker)

HASH = "a" * 40
SRT = b"1\r\n00:00:00,000 --> 00:00:01,000\r\n<i>Hi</i>\r\n"


class Torrent:
    def __init__(self, names):
        self.entries = names

    def files(self):
        return self

    def num_files(self):
        return len(self.entries)

    def file_flags(self, index):
        return 0

    def file_path(self, index):
        return self.entries[index][0]

    def file_size(self, index):
        return self.entries[index][1]

    def total_size(self):
        return sum(size for _, size in self.entries)


class DownloadWorker(unittest.TestCase):
    def test_request_extracts_only_the_hash_from_a_magnet(self):
        uri = "magnet:?xt=urn:btih:" + HASH + "&tr=udp://example.invalid:80/announce"
        self.assertEqual(worker.load_request(io.BytesIO(json.dumps({"magnet": uri}).encode())), (HASH, None))
        with self.assertRaises(ValueError):
            worker.magnet_hash(uri + "&xt=urn:btih:" + HASH)

    def test_storage_and_subtitle_selection(self):
        torrent = Torrent([("Film/Film.mkv", 10), ("Film/English.srt", 10),
                           ("Film/Subs/pl.srt", 20), ("Film/English.large.srt", worker.MAX_SUBTITLE + 1)])
        self.assertEqual(worker.select_video(torrent), (0, "Film/Film.mkv", 10))
        self.assertEqual(worker.select_subtitles(torrent, ["en"]), {"en": ("Film/English.srt", 1, 10)})
        variants = [("Film/a.txt", "Film/A.txt"), ("Film/f.txt", "Film/f.txt/n.srt")]
        for first, second in variants:
            with self.assertRaises(ValueError):
                worker.select_video(Torrent([("Film.mkv", 2), (first, 1), (second, 2)]))

    def test_untrusted_partial_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            scratch, _ = worker.validate_workspace(work, HASH)
            (scratch / "file.mkv").symlink_to("/dev/null")
            with self.assertRaises(ValueError):
                worker.validate_partial(scratch, Torrent([("file.mkv", 10)]), HASH)
            with self.assertRaises(ValueError):
                worker.validate_workspace(work, "b" * 40)

    def test_cues_rebuilt_and_unsafe_markup_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "in.srt"
            path.write_bytes(SRT)
            self.assertEqual(worker.plain_subtitle(path), "1\n00:00:00,000 --> 00:00:01,000\nHi\n")
            path.write_bytes(SRT.replace(b"<i>Hi</i>", b"<script>Hi"))
            self.assertIsNone(worker.plain_subtitle(path))

    def test_failed_attempt_retained_then_resumed_in_clean_process_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            torrent = Torrent([("Film.mkv", 5), ("English.srt", len(SRT))])
            def interrupted(torrent, wanted, scratch, addr):
                (scratch / "Film.mkv").write_bytes(b"12")
                raise TimeoutError("interrupted")

            def completed(torrent, wanted, scratch, addr):
                self.assertEqual((scratch / "Film.mkv").read_bytes(), b"12")
                (scratch / "Film.mkv").write_bytes(b"12345")
                (scratch / "English.srt").write_bytes(SRT)

            def metadata(expected, data, cache, addr):
                cache.write_bytes(b"mocked")
                return torrent

            with patch.object(sys, "argv", ["worker", "--work", str(work)]), \
                 patch.object(worker, "load_request", return_value=(HASH, None)), \
                 patch.object(worker, "prepare_torrent", side_effect=metadata), \
                 patch.object(worker.shutil, "disk_usage", return_value=types.SimpleNamespace(free=2**40)), \
                 patch.object(sys, "stdout", new_callable=io.StringIO):
                with patch.object(worker, "fetch", side_effect=interrupted), self.assertRaises(TimeoutError):
                    worker.run()
                self.assertFalse((work / "result.json").exists())
                with patch.object(worker, "fetch", side_effect=completed):
                    worker.run()
            self.assertEqual(sorted(p.name for p in work.iterdir()), ["result.json", "subtitle.en.srt", "video.mkv"])
            result = json.loads((work / "result.json").read_text())
            self.assertEqual(result, {"ok": True, "info_hash": HASH, "video": "video.mkv",
                                      "subtitles": {"en": "subtitle.en.srt"}})
            self.assertEqual((work / "video.mkv").read_bytes(), b"12345")


if __name__ == "__main__":
    unittest.main()
