"""Tests for revisor.py (run: python3 -m unittest). Only a local HTTP server is called."""
import http.server, json, tempfile, threading, unittest
from pathlib import Path
from unittest import mock
import revisor

KEY = "sk-test-SECRET"

class Handler(http.server.BaseHTTPRequestHandler):
    """Fake Responses API that records the Authorization header it receives."""
    seen = []
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        Handler.seen.append(self.headers["Authorization"])
        body = json.dumps({"output": [{"content": [
            {"type": "output_text", "text": "fixed"}]}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass

class RevisorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "log"
        for name, value in (("LOG_FILE", self.log), ("API_KEY", KEY)):
            p = mock.patch.object(revisor, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_key_sent_but_absent_from_argv_NF_SECURITY(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with mock.patch.object(revisor, "API_BASE", f"http://127.0.0.1:{srv.server_port}"), \
             mock.patch.object(revisor.subprocess, "run", wraps=revisor.subprocess.run) as run:
            self.assertEqual(revisor.ask_llm("p", "t"), "fixed")
        self.assertEqual(Handler.seen[-1], f"Bearer {KEY}")
        self.assertNotIn(KEY, " ".join(run.call_args.args[0]))

    def test_curl_failure_never_logs_key_NF_SECURITY_E_CURL_FAIL(self):
        with mock.patch.object(revisor, "API_BASE", "http://127.0.0.1:1"):
            self.assertEqual(revisor.ask_llm("p", "t"), "")
        self.assertIn("NONZERO EXIT", self.log.read_text())
        self.assertNotIn(KEY, self.log.read_text())

    def test_log_redacts_key_NF_SECURITY(self):
        revisor.log(f"oops {KEY}")
        self.assertNotIn(KEY, self.log.read_text())

    def run_main(self, reply):
        with mock.patch.object(revisor, "capture", return_value="source"), \
             mock.patch.object(revisor, "ask_llm", return_value=reply), \
             mock.patch.object(revisor, "notify_i3bar") as notify, \
             mock.patch.object(revisor, "paste") as paste:
            revisor.main()
        return notify.call_args.args[0], paste.call_args.args[0]

    def test_failure_notified_and_source_kept_P_FALLBACK(self):
        self.assertEqual(self.run_main(""), (False, "source"))

    def test_success_notified_and_pasted_P_PASTE(self):
        self.assertEqual(self.run_main("better"), (True, "better"))

if __name__ == "__main__":
    unittest.main()
