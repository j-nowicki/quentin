import concurrent.futures
import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from protection_container import worker
from protection_container.queue import Queue


FIRST = "a" * 40
SECOND = "c" * 40


def magnet(job_id):
    return "magnet:?xt=urn:btih:" + job_id


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.library = root / "library"
        self.library.mkdir()
        self.queue = Queue(root / "state")
        self.worker = worker.Worker(self.queue, self.library, "movie-downloads")

    def test_concurrent_duplicate_and_title_collision(self):
        def submit(_):
            return self.queue.submit("Example Movie (2010)", magnet(FIRST))
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            rows = list(pool.map(submit, range(10)))
        self.assertTrue(all(row["id"] == FIRST and row["state"] == "queued" for row in rows))
        with self.assertRaises(ValueError):
            self.queue.submit("example MOVIE (2010)", magnet(SECOND))
        with self.assertRaises(ValueError):
            self.queue.submit("../outside", magnet(SECOND))
        with self.assertRaises(ValueError):
            self.queue.submit("Invalid", magnet("bad"))

    def test_restart_requeues_only_interrupted_phases(self):
        self.queue.submit("First", magnet(FIRST))
        self.queue.submit("Second", magnet(SECOND))
        self.queue.claim("queued", "downloading")
        self.queue.claim("queued", "downloading")
        self.queue.transition(SECOND, "transcoding")
        reopened = Queue(self.queue.root)
        reopened.recover()
        self.assertEqual(reopened.status(FIRST)["state"], "queued")
        self.assertEqual(reopened.status(SECOND)["state"], "downloaded")
        reopened.transition(FIRST, "failed")
        self.assertEqual(reopened.retry_failed(FIRST)["state"], "queued")

    def test_requester_only_sees_owned_submissions(self):
        original = "https://images.example/poster.jpg"
        self.queue.submit("Example", magnet(FIRST), requester="alice", poster_url=original)
        self.queue.submit("Another", magnet(SECOND), requester="bob")
        self.assertEqual([row["id"] for row in self.queue.for_requester("alice")], [FIRST])
        with self.assertRaises(KeyError):
            self.queue.for_requester("alice", SECOND)
        with self.assertRaises(ValueError):
            self.queue.submit("Other title", magnet(FIRST), requester="bob")
        with self.assertRaises(KeyError):
            self.queue.for_requester("bob", FIRST)
        self.queue.submit("example", magnet(FIRST), requester="bob", poster_url="https://images.example/other")
        self.assertEqual(self.queue.for_requester("bob", FIRST)["id"], FIRST)
        self.assertEqual(self.queue.claim("queued", "downloading")["poster_url"], original)

    def test_unhealthy_vpn_waits_without_starting_downloader(self):
        self.queue.submit("First", magnet(FIRST))
        job = self.queue.claim("queued", "downloading")
        vpn_worker = worker.Worker(self.queue, self.library, None, "vpn-gateway")
        with patch.object(vpn_worker, "vpn_identity", return_value=None), patch.object(worker.subprocess, "Popen") as run:
            vpn_worker.process(job, vpn_worker.download)
        run.assert_not_called()
        self.assertEqual(self.queue.status(FIRST)["state"], "waiting_vpn")
        self.queue.network_available(True)
        self.assertEqual(self.queue.status(FIRST)["state"], "queued")

    def test_vpn_loss_stops_container_and_retains_partial_files(self):
        self.queue.submit("First", magnet(FIRST))
        job = self.queue.claim("queued", "downloading")
        vpn_worker = worker.Worker(self.queue, self.library, None, "vpn-gateway")
        work = vpn_worker.jobs / FIRST / "download"
        work.mkdir(parents=True)
        (work / "partial").write_bytes(b"partial")
        identity = ("b" * 64, "10.1.1.1")
        with (patch.object(vpn_worker, "vpn_identity", side_effect=[identity, None]),
              patch.object(worker.subprocess, "Popen") as start,
              patch.object(worker.media, "_remove") as cleanup):
            proc = start.return_value
            proc.poll.return_value = None
            vpn_worker.process(job, vpn_worker.download)
        command = start.call_args.args[0]
        self.assertIn("container:" + identity[0], command)
        self.assertIn("--bind-address", command)
        self.assertIn("--read-only", command)
        self.assertIn("--cap-drop=ALL", command)
        self.assertNotIn(str(self.library), " ".join(command))
        self.assertNotIn("docker.sock", " ".join(command))
        proc.kill.assert_called_once()
        cleanup.assert_called_once()
        self.assertEqual(self.queue.status(FIRST)["state"], "waiting_vpn")
        self.assertTrue((work / "partial").is_file())

    def prepare_publication(self):
        self.queue.submit("Example (2020)", magnet(FIRST))
        job = self.queue.claim("queued", "downloading")
        scratch = self.worker.jobs / FIRST / "download"
        scratch.mkdir(parents=True)
        (scratch / "video.mkv").write_bytes(b"test data")
        (scratch / "subtitle.en.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        result = {"ok": True, "info_hash": FIRST, "video": "video.mkv",
                  "subtitles": {"en": "subtitle.en.srt"}}
        (scratch / "result.json").write_text(json.dumps(result))

        def encode(source, output, *args):
            movie = output / "movie.mp4"
            movie.write_bytes(b"verified test output")
            return movie, "source timing"

        with patch.object(worker.media, "encode", side_effect=encode), patch.object(worker.media, "verify") as verify:
            self.worker.transcode(job)
        verify.assert_called_once()
        self.assertEqual(self.queue.status(FIRST)["state"], "publishing")
        return self.queue.recover()[0]

    def test_publication_recovers_after_atomic_rename(self):
        job = self.prepare_publication()
        dest = self.library / job["title"]
        worker.rename_new(self.worker.staging / FIRST, dest)
        self.worker.publish(job)
        published = self.queue.status(FIRST)
        self.assertEqual(published["state"], "published")
        self.assertEqual(published["subtitles"], ["en"])
        self.assertFalse(published["poster"])
        self.assertEqual((dest / "Example (2020).mp4").read_bytes(), b"verified test output")
        self.assertIn("Hello", (dest / "Example (2020).en.srt").read_text())
        self.assertFalse((self.worker.jobs / FIRST).exists())

    def test_existing_empty_directory_is_never_replaced(self):
        job = self.prepare_publication()
        dest = self.library / job["title"]
        dest.mkdir()
        with self.assertRaises(OSError) as caught:
            self.worker.publish(job)
        self.assertIn(caught.exception.errno, (errno.EEXIST, errno.ENOTEMPTY))
        self.assertEqual(list(dest.iterdir()), [])
        self.assertEqual(self.queue.status(FIRST)["state"], "publishing")
        self.assertTrue((self.worker.staging / FIRST).exists())

    def test_downloader_cannot_select_an_arbitrary_path(self):
        scratch = self.worker.jobs
        data = {"ok": True, "info_hash": FIRST, "video": "../private.mp4", "subtitles": {}}
        (scratch / "result.json").write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            worker.inspect_download(scratch, FIRST, ["en"])

    def test_only_typed_source_media_error_allows_source_replacement(self):
        self.queue.submit("Movie", magnet(FIRST), requester="viewer")
        for error, expected in ((worker.media.MediaError("unusable input", "source_media"), "source_media"),
                                (RuntimeError("source_media"), None)):
            job = self.queue.claim("queued", "transcoding")
            with patch.object(worker, "inspect_download", side_effect=error), self.assertLogs("quentin.worker"):
                self.worker.process(job, self.worker.transcode)
            self.assertEqual(self.queue.for_requester("viewer", FIRST).get("error_code"), expected)
            self.queue.retry_failed(FIRST)


if __name__ == "__main__":
    unittest.main()
