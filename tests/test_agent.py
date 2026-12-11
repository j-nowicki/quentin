import http.client
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
import film_tools
import reader
import run


class RestrictedToolTests(unittest.TestCase):
    def test_only_registered_tools_can_dispatch(self):
        calls = [SimpleNamespace(function=SimpleNamespace(name=name)) for name in film_tools.SCHEMAS]
        run.check_call_names(calls)
        with self.assertRaises(ValueError):
            run.check_call_names(calls + [SimpleNamespace(function=SimpleNamespace(name="terminal"))])

    def test_browser_origins_and_content(self):
        self.assertEqual(reader.destination("https://apibay.org/q.php?q=example"),
                         ("apibay.org", "/q.php?q=example"))
        for url in ("file:///etc/hosts", "http://apibay.org/", "https://127.0.0.1/",
                    "https://apibay.org@localhost/", "https://apibay.org:8080/", "https://apibay.org/\n"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                reader.destination(url)
        page = reader.PageText("https://1337x.to/")
        page.feed('<style>.a {}</style><script>hidden</script><a href="/detail">Example</a>')
        self.assertEqual(page.parts, ["[https://1337x.to/detail]", "Example"])

    def test_browser_rejects_mixed_public_and_private_answers(self):
        records = [(None, None, None, "", (ip, 443)) for ip in ("1.1.1.1", "127.0.0.1")]
        with patch.object(reader.socket, "getaddrinfo", return_value=records), self.assertRaises(ValueError):
            reader.public_addresses("apibay.org")

    def test_cross_origin_redirect_validated_before_second_connection(self):
        with patch.object(reader, "PublicHTTPS") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://127.0.0.1/secret"
            with self.assertRaises(ValueError):
                reader.read_page("https://apibay.org/q.php")
            connection.assert_called_once()

    def test_requester_is_transport_owned(self):
        job_id = "1" * 40
        with patch.object(film_tools, "LocalConnection") as ctor:
            conn = ctor.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"id": job_id, "state": "queued"}).encode()
            status = film_tools.invoke("movie_status", {"id": job_id}, "slack:DEMO")
            self.assertEqual(status["state"], "queued")
            conn.request.assert_called_once_with("GET", "/status/" + job_id, body=None,
                                                 headers={"X-Quentin-Requester": "slack:DEMO"})
            with self.assertRaises(ValueError):
                film_tools.invoke("movie_status", {"id": job_id, "requester": "slack:OTHER"}, "slack:DEMO")
            with self.assertRaises(ValueError):
                film_tools.invoke("movie_status", {"id": "../submit"}, "slack:DEMO")

    def test_submit_error_does_not_report_acceptance(self):
        handlers = {}

        class Registry:
            def register(self, name, handler, **kwargs):
                handlers[name] = handler

        film_tools.register_tools(Registry(), "slack:DEMO")
        with patch.object(film_tools, "broker", side_effect=http.client.RemoteDisconnected()):
            outcome = json.loads(handlers["submit_movie"]({"title": "Example", "magnet": "magnet:test"}))
            self.assertIn("could not be confirmed", outcome["error"])
            self.assertNotIn("state", outcome)

    def test_only_direct_catalog_art_can_be_submitted(self):
        args = {"title": "Example", "magnet": "magnet:?xt=urn:btih:" + "1" * 40}
        with patch.object(film_tools, "broker") as transport:
            for url in ("https://impawards.com/a/page.html", "https://127.0.0.1/poster.jpg",
                        "https://impawards.com/a/../b.jpg"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    film_tools.invoke("submit_movie", {**args, "poster_url": url}, "slack:DEMO")
            transport.assert_not_called()
            payload = {**args, "poster_url": "https://www.impawards.com/2020/posters/example.jpg"}
            film_tools.invoke("submit_movie", payload, "slack:DEMO")
            transport.assert_called_once_with("POST", "/submit", "slack:DEMO", payload)

    def test_recent_jobs_accept_only_receipt_references(self):
        item = {"id": "a" * 40, "title": "Example (2020)"}
        self.assertEqual(run.recent_jobs(json.dumps([item])), [item])
        for records in ([{**item, "requester": "slack:OTHER"}], [item] * 25, [{"title": "unknown"}]):
            with self.assertRaises(ValueError):
                run.recent_jobs(json.dumps(records))

    def test_candidate_selection_has_no_broker_access(self):
        state = film_tools.Submissions(recovery_title="Example (2020)")
        args = {"title": "Example (2020)", "magnet": "magnet:?xt=urn:btih:" + "1" * 40}
        with patch.object(film_tools, "broker") as transport:
            wrong = film_tools.invoke("submit_movie", {**args, "title": "Other"}, "slack:DEMO", state)
            self.assertIn("error", wrong)
            result = film_tools.invoke("submit_movie", args, "slack:DEMO", state)
            self.assertEqual(result, {"selected": True, "submitted": False})
            retry = film_tools.invoke("submit_movie", args, "slack:DEMO", state)
            self.assertIn("error", retry)
            self.assertEqual(state.candidate, args)
            transport.assert_not_called()

    def test_receipt_file_uses_accepted_broker_id(self):
        args = {"title": "Example (2020)", "magnet": "magnet:?xt=urn:btih:" + "1" * 40}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "receipts.json"
            state = film_tools.Submissions(receipt_path=path)
            with patch.object(film_tools, "broker", return_value={"error": "declined"}):
                film_tools.invoke("submit_movie", args, "slack:DEMO", state)
            self.assertFalse(path.exists())
            with patch.object(film_tools, "broker", return_value={"id": "1" * 40, "state": "queued"}):
                film_tools.invoke("submit_movie", args, "slack:DEMO", state)
                film_tools.invoke("submit_movie", args, "slack:DEMO", state)
            self.assertEqual(json.loads(path.read_text()), [{"id": "1" * 40, "title": "Example (2020)"}])


if __name__ == "__main__":
    unittest.main()
