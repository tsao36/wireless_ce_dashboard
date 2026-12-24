import threading
import unittest

import loading_dashboard as ld


class ApiPayloadCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        with ld.API_PAYLOAD_LOCK:
            self._previous_cache = dict(ld.API_PAYLOAD_CACHE)
            ld.API_PAYLOAD_CACHE.clear()

    def tearDown(self) -> None:
        with ld.API_PAYLOAD_LOCK:
            ld.API_PAYLOAD_CACHE.clear()
            ld.API_PAYLOAD_CACHE.update(self._previous_cache)

    def test_invalidate_forces_fresh_payload_without_returning_stale_cache(self) -> None:
        state = {"category": "RF"}
        calls = []

        def loader() -> dict:
            calls.append(state["category"])
            return {"category": state["category"]}

        first = ld._cached_api_payload(("loading-v2",), loader, force=False)
        self.assertEqual(first["category"], "RF")
        self.assertEqual(calls, ["RF"])

        state["category"] = "Connectivity"
        ld._invalidate_api_payloads()

        second = ld._cached_api_payload(("loading-v2",), loader, force=False)
        self.assertEqual(second["category"], "Connectivity")
        self.assertEqual(calls, ["RF", "Connectivity"])

    def test_in_flight_stale_refresh_does_not_overwrite_after_invalidation(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls = []

        def stale_loader() -> dict:
            calls.append("stale")
            started.set()
            release.wait(timeout=5)
            return {"category": "RF"}

        def fresh_loader() -> dict:
            calls.append("fresh")
            return {"category": "Connectivity"}

        thread = threading.Thread(
            target=ld._cached_api_payload,
            args=(("loading-v2",), stale_loader, False),
        )
        thread.start()
        self.assertTrue(started.wait(timeout=5))

        ld._invalidate_api_payloads()
        release.set()
        thread.join(timeout=5)

        result = ld._cached_api_payload(("loading-v2",), fresh_loader, force=False)
        self.assertEqual(result["category"], "Connectivity")
        self.assertEqual(calls, ["stale", "fresh"])


if __name__ == "__main__":
    unittest.main()
