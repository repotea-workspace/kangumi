import io
import json
import unittest
import urllib.error

import main as select_runner_mod


class FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SelectRunnerTests(unittest.TestCase):
    def test_online_mode_selects_self_hosted_even_when_busy(self):
        def opener(req, timeout=15):
            return FakeResponse({
                "total_count": 2,
                "runners": [
                    {
                        "name": "tch-fern-01",
                        "status": "online",
                        "busy": True,
                        "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ARM64"}, {"name": "fern"}],
                    },
                    {
                        "name": "tch-fern-02",
                        "status": "offline",
                        "busy": False,
                        "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ARM64"}, {"name": "fern"}],
                    },
                ],
            })

        res = select_runner_mod.select_runner(
            org="open-prtmax",
            token="ghp_test",
            prefer_raw='["self-hosted","macos","arm64","fern"]',
            fallback_raw="macos-latest",
            mode="online",
            opener=opener,
        )
        self.assertEqual(res["selected"], "self-hosted")
        self.assertEqual(res["use-self-hosted"], "true")
        self.assertEqual(res["runs-on"], '["self-hosted","macos","arm64","fern"]')
        self.assertEqual(res["online-count"], "1")
        self.assertEqual(res["idle-count"], "0")

    def test_idle_mode_falls_back_when_all_busy(self):
        def opener(req, timeout=15):
            return FakeResponse({
                "total_count": 1,
                "runners": [
                    {
                        "name": "tch-fern-01",
                        "status": "online",
                        "busy": True,
                        "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ARM64"}, {"name": "fern"}],
                    },
                ],
            })

        res = select_runner_mod.select_runner(
            org="open-prtmax",
            token="ghp_test",
            prefer_raw='["self-hosted","macOS","ARM64","fern"]',
            fallback_raw="macos-latest",
            mode="idle",
            opener=opener,
        )
        self.assertEqual(res["selected"], "fallback")
        self.assertEqual(res["use-self-hosted"], "false")
        self.assertEqual(res["runs-on"], '"macos-latest"')

    def test_falls_back_when_offline(self):
        def opener(req, timeout=15):
            return FakeResponse({
                "total_count": 1,
                "runners": [
                    {
                        "name": "tch-fern-01",
                        "status": "offline",
                        "busy": False,
                        "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ARM64"}, {"name": "fern"}],
                    },
                ],
            })

        res = select_runner_mod.select_runner(
            org="open-prtmax",
            token="ghp_test",
            prefer_raw='["self-hosted","macOS","ARM64","fern"]',
            fallback_raw="xcode-27",
            mode="online",
            opener=opener,
        )
        self.assertEqual(res["selected"], "fallback")
        self.assertEqual(res["runs-on"], '"xcode-27"')

    def test_falls_back_gracefully_on_missing_token_or_http_error(self):
        res_empty = select_runner_mod.select_runner(
            org="open-prtmax",
            token="",
            prefer_raw='["self-hosted","macOS","ARM64","fern"]',
            fallback_raw="macos-latest",
        )
        self.assertEqual(res_empty["selected"], "fallback")
        self.assertEqual(res_empty["use-self-hosted"], "false")

        def failing_opener(req, timeout=15):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

        res_err = select_runner_mod.select_runner(
            org="open-prtmax",
            token="ghp_bad",
            prefer_raw='["self-hosted","macOS","ARM64","fern"]',
            fallback_raw="macos-15",
            opener=failing_opener,
        )
        self.assertEqual(res_err["selected"], "fallback")
        self.assertEqual(res_err["runs-on"], '"macos-15"')

    def test_pagination(self):
        pages = []

        def opener(req, timeout=15):
            pages.append(req.full_url)
            if "&page=1" in req.full_url:
                return FakeResponse({
                    "total_count": 101,
                    "runners": [{"name": f"other-{i}", "status": "online", "busy": False, "labels": []} for i in range(100)],
                })
            return FakeResponse({
                "total_count": 101,
                "runners": [
                    {
                        "name": "tch-fern-03",
                        "status": "online",
                        "busy": False,
                        "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ARM64"}, {"name": "fern"}],
                    }
                ],
            })

        res = select_runner_mod.select_runner(
            org="open-prtmax",
            token="ghp_ok",
            prefer_raw="self-hosted,macOS,ARM64,fern",
            fallback_raw="macos-latest",
            opener=opener,
        )
        self.assertEqual(len(pages), 2)
        self.assertEqual(res["selected"], "self-hosted")
        self.assertEqual(res["idle-count"], "1")


if __name__ == "__main__":
    unittest.main()
