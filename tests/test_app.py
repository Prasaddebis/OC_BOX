from __future__ import annotations

import unittest
from unittest.mock import patch

import app


class WebServiceTests(unittest.TestCase):
    def test_health_request_starts_only_one_provisioning_worker(self) -> None:
        original_thread = app._worker_thread
        original_state = dict(app._state)
        app._worker_thread = None
        app._state.update({
            "state": "not_started",
            "message": "Waiting for the first web request.",
            "start_time": app.time.time(),
            "attempts": 0,
            "fails": 0,
            "false_starts": 0,
            "success": 0,
            "details": {},
            "micro_state": "not_started",
            "micro_attempts": 0,
            "micro_fails": 0,
            "micro_success": 0,
            "micro_details": {},
            "logs": [],
        })
        try:
            def finish_service(_env, progress_fn):
                progress_fn(
                    "micro_complete",
                    "Micro is ready.",
                    {"instance_id": "ocid1.instance.microtest123456",
                     "public_ip": "129.153.10.20"},
                )
                progress_fn("complete", "VM is ready.", {"instance_id": "ocid1.instance.test"})

            with patch("app.run_provisioning_service", side_effect=finish_service) as run_service:
                client = app.app.test_client()
                page_response = client.get("/")
                health_response = client.get("/healthz")
                worker = app._worker_thread
                if worker is None:
                    self.fail("Health request did not start the provisioning worker.")
                worker.join(timeout=2)
                status_response = client.get("/api/state")

                self.assertEqual(page_response.status_code, 200)
                self.assertIn(b"Live activity", page_response.data)
                self.assertEqual(health_response.status_code, 200)
                self.assertEqual(status_response.status_code, 200)
                self.assertEqual(run_service.call_count, 1)
                self.assertEqual(status_response.json["state"], "complete")
                self.assertEqual(status_response.json["success"], 1)
                self.assertEqual(status_response.json["micro_state"], "complete")
                self.assertEqual(status_response.json["micro_success"], 1)
                # Public dashboard must not expose the Micro IP.
                self.assertNotIn(
                    "129.153.10.20",
                    str(status_response.json["micro_details"]),
                )
        finally:
            app._worker_thread = original_thread
            app._state.clear()
            app._state.update(original_state)


if __name__ == "__main__":
    unittest.main()
