"""Version observations use the running checkout and never replace job polling."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collector.run import Collector
from update_queue.protocol import REPO
from update_queue.worker import runtime_software


class SoftwareTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.report = dict(branch="release", commit="a"*40, version="1.0", agnos="20.8")
        self.transport = Mock()
        self.receive = Mock()
        self.software = Mock(return_value=self.report)
        self.collector = Collector(self.root/"collector.db", self.transport, accept_update=self.receive, software=self.software)
        self.addCleanup(self.collector.state.db.close)

    @patch("update_queue.worker.git")
    def test_runtime_requires_manager_and_trusted_checkout_to_agree(self, git):
        version = self.root/"VERSION"
        version.write_text("20.8\n")
        params = dict(GitBranch=b"release", GitCommit=b"a"*40, Version=b"1.0", UpdaterTargetBranch="other")
        for ref, branch, origin in [("b"*40, "release", REPO), ("a"*40, "other", REPO), ("a"*40, "release", "elsewhere")]:
            git.side_effect = [ref, branch, origin]
            self.assertIsNone(runtime_software("active", params, version))
        git.side_effect = ["a"*40, "release", REPO]
        self.assertEqual(runtime_software("active", params, version), self.report)
        self.assertEqual(git.call_args_list[-3:], [call("active", "rev-parse", "HEAD"),
            call("active", "branch", "--show-current"), call("active", "remote", "get-url", "origin")])
        self.assertIsNone(runtime_software("active", {}, version))

    def test_reports_even_without_an_update(self):
        self.transport.post.return_value = {"job": None, "pending_update": None}
        self.collector.check_in()
        self.transport.post.assert_called_once_with("jobs/lease", {"include_update": True, "software": self.report})
        self.receive.assert_not_called()

    def test_startup_or_older_server_still_delivers_updates(self):
        self.software.side_effect = OSError("Params unavailable")
        self.transport.post.return_value = {"pending_update": {"fixture": 1}}
        self.collector.check_in()
        self.transport.post.assert_called_once_with("jobs/lease", {"include_update": True})
        self.receive.assert_called_once_with({"fixture": 1})
        self.software.side_effect = None
        self.transport.post.side_effect = [HTTPError("fixture", 400, "old schema", {}, None), {"pending_update": {"fixture": 2}}]
        self.collector.check_in()
        self.assertEqual(self.transport.post.call_args_list[-2:], [
            call("jobs/lease", {"include_update": True, "software": self.report}), call("jobs/lease", {"include_update": True})])
        self.receive.assert_called_with({"fixture": 2})
        self.transport.post.side_effect = HTTPError("fixture", 403, "denied", {}, None)
        with self.assertRaises(HTTPError):
            self.collector.check_in()
        self.assertEqual(self.transport.post.call_count, 4)
