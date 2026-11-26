"""Comprehensive automated test suite for Smart Campus & Lab Resource Issue Tracker.

Covers all Part 5 test cases (T1-T14) plus Admin Seen checkbox, Max Resolution Time SLA,
Admin Camera Access, and Built-in AI Assistant (T15-T18).
"""

from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from db import get_connection
from server import create_server

# Minimal valid 1x1 PNG bytes
VALID_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7Z0XQAAAAASUVORK5CYII="
)


class SmartCampusTrackerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.tmpdir.name) / "test_campus.db"
        cls.upload_dir = Path(cls.tmpdir.name) / "uploads"
        cls.server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=cls.db_path,
            upload_dir=cls.upload_dir,
            seed=True,
            quiet=True,
        )
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        cls.rep1_token = cls._login("aarav@campus.edu", "demo123")
        cls.rep2_token = cls._login("meera@campus.edu", "demo123")
        cls.tech1_token = cls._login("priya@campus.edu", "demo123")
        cls.admin1_token = cls._login("admin@campus.edu", "admin123")
        cls.admin2_token = cls._login("opsadmin@campus.edu", "admin123")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmpdir.cleanup()

    @classmethod
    def _request(
        cls,
        method: str,
        path: str,
        token: str | None = None,
        json_body: dict | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = dict(headers or {})
        if token:
            req_headers["Authorization"] = f"Bearer {token}"
        data = raw_body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        req = Request(f"{cls.base_url}{path}", data=data, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            with err:
                return err.code, json.loads(err.read().decode("utf-8"))

    @classmethod
    def _login(cls, email: str, password: str) -> str:
        status, data = cls._request("POST", "/auth/login", json_body={"email": email, "password": password})
        assert status == 200, f"Login failed for {email}: {data}"
        return data["token"]

    def test_01_valid_ticket_and_max_time(self) -> None:
        """T1 + T16: Valid ticket creation sets Open status, unique ID, and Max Resolution Time."""
        status, data = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "GPU workstation fan rattling loudly",
                "description": "PC-09 cooling fan makes grinding sound on boot.",
                "category": "Hardware",
                "priority": "High",
                "location": "CSE AI Lab - PC-09",
                "department": "CSE (AI&ML)",
            },
        )
        self.assertEqual(status, 201)
        self.assertTrue(data["ticket_id"].startswith("TKT-"))
        self.assertEqual(data["status"], "Open")
        self.assertEqual(data["max_resolution_hours"], 12.0)
        self.assertFalse(data["admin_seen"])

    def test_02_missing_fields_rejected(self) -> None:
        """T2: Submit without title, category or location is rejected with 400."""
        status, data = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={"description": "Missing required fields"},
        )
        self.assertEqual(status, 400)
        self.assertIn("Missing required", data["error"])

    def test_03_invalid_category_rejected(self) -> None:
        """T3: Unsupported category value rejected with 400."""
        status, data = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "Weird issue",
                "description": "Something broke",
                "category": "cafeteria",
                "priority": "Low",
                "location": "Main Block",
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("Invalid category", data["error"])

    def test_04_photo_validation(self) -> None:
        """T4: Unsupported/oversized photo rejected safely; valid PNG accepted."""
        # Create a ticket first
        _, created = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "Monitor cable damaged",
                "description": "DisplayPort connector bent.",
                "category": "hardware",
                "priority": "Low",
                "location": "CSE AI Lab - PC-02",
            },
        )
        tid = created["ticket_id"]

        # Invalid extension (.exe)
        st_bad_ext, _ = self._request(
            "POST",
            f"/tickets/{tid}/attachments",
            token=self.rep1_token,
            json_body={
                "file_name": "malware.exe",
                "data_base64": base64.b64encode(b"MZfakeexe").decode(),
            },
        )
        self.assertEqual(st_bad_ext, 400)

        # Fake PNG extension with non-PNG bytes
        st_bad_magic, _ = self._request(
            "POST",
            f"/tickets/{tid}/attachments",
            token=self.rep1_token,
            json_body={
                "file_name": "spoof.png",
                "data_base64": base64.b64encode(b"not-a-real-png").decode(),
            },
        )
        self.assertEqual(st_bad_magic, 400)

        # Oversized (>5MB)
        oversized = b"\x89PNG\r\n\x1a\n" + (b"0" * (5 * 1024 * 1024 + 50))
        st_big, _ = self._request(
            "POST",
            f"/tickets/{tid}/attachments",
            token=self.rep1_token,
            json_body={
                "file_name": "huge.png",
                "data_base64": base64.b64encode(oversized).decode(),
            },
        )
        self.assertEqual(st_big, 400)

        # Valid PNG
        st_ok, att_data = self._request(
            "POST",
            f"/tickets/{tid}/attachments",
            token=self.rep1_token,
            json_body={
                "file_name": "evidence.png",
                "data_base64": base64.b64encode(VALID_PNG_BYTES).decode(),
            },
        )
        self.assertEqual(st_ok, 201)
        self.assertEqual(att_data["file_type"], "image/png")

    def test_05_duplicate_warning(self) -> None:
        """T5: Similar Open ticket at same location triggers duplicate warning without silent merge."""
        # Seeded TKT-198 is Open at "CSE AI Lab - PC-12" ("Lab PC not starting at workstation")
        status, dup = self._request(
            "GET",
            "/tickets/duplicate-check?location=CSE%20AI%20Lab%20-%20PC-12&title=Lab%20PC%20not%20booting",
            token=self.rep1_token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(dup["duplicate_warning"])
        self.assertIn("TKT-198", dup["matches"])

    def test_06_role_access_enforcement(self) -> None:
        """T6: Reporter blocked from Admin assignment endpoint and private tickets of other users."""
        status, _ = self._request(
            "PATCH",
            "/tickets/TKT-198/assign",
            token=self.rep1_token,
            json_body={"technician_id": "USR-TECH-1"},
        )
        self.assertEqual(status, 403)

        # Reporter 1 cannot view Reporter 2's ticket (TKT-199)
        st_priv, _ = self._request("GET", "/tickets/TKT-199", token=self.rep1_token)
        self.assertEqual(st_priv, 403)

    def test_07_valid_assignment_and_invalid_technician(self) -> None:
        """T7 & T8: Admin assigns Open ticket to Technician; assigning to Reporter rejected."""
        _, created = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "Projector HDMI dead",
                "description": "No signal from podium cable.",
                "category": "hardware",
                "priority": "Medium",
                "location": "Seminar Hall 1",
            },
        )
        tid = created["ticket_id"]

        # T8: Assign to Reporter -> 400
        st_bad, _ = self._request(
            "PATCH",
            f"/tickets/{tid}/assign",
            token=self.admin1_token,
            json_body={"technician_id": "USR-REP-1"},
        )
        self.assertEqual(st_bad, 400)

        # T7: Assign to Technician -> 200
        st_ok, res = self._request(
            "PATCH",
            f"/tickets/{tid}/assign",
            token=self.admin1_token,
            json_body={"technician_id": "USR-TECH-1"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(res["ticket"]["status"], "Assigned")
        self.assertEqual(res["ticket"]["technician_id"], "USR-TECH-1")

    def test_08_status_transitions_and_resolution_note(self) -> None:
        """T9, T10, T11: Assigned->In Progress->Resolved; invalid skip & missing note rejected."""
        _, created = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "Switch port down",
                "description": "Ethernet link dead in lab.",
                "category": "network",
                "priority": "Critical",
                "location": "CSE AI Lab - Rack 1",
            },
        )
        tid = created["ticket_id"]
        self.assertEqual(created["max_resolution_hours"], 4.0)

        # T10: Open directly to Resolved -> rejected
        st_skip, _ = self._request(
            "PATCH",
            f"/tickets/{tid}/status",
            token=self.tech1_token,
            json_body={"status": "Resolved", "resolution_note": "Tried skipping"},
        )
        self.assertEqual(st_skip, 400)

        # Assign to tech1
        self._request("PATCH", f"/tickets/{tid}/assign", token=self.admin1_token, json_body={"technician_id": "USR-TECH-1"})

        # T9: Assigned -> In Progress
        st_prog, res_prog = self._request(
            "PATCH",
            f"/tickets/{tid}/status",
            token=self.tech1_token,
            json_body={"status": "In Progress", "note": "Checking switch port"},
        )
        self.assertEqual(st_prog, 200)
        self.assertEqual(res_prog["ticket"]["status"], "In Progress")

        # T11: Resolve without note -> rejected
        st_no_note, _ = self._request(
            "PATCH",
            f"/tickets/{tid}/status",
            token=self.tech1_token,
            json_body={"status": "Resolved", "resolution_note": "   "},
        )
        self.assertEqual(st_no_note, 400)

        # Resolve with note -> 200
        st_res, res_done = self._request(
            "PATCH",
            f"/tickets/{tid}/status",
            token=self.tech1_token,
            json_body={"status": "Resolved", "resolution_note": "Replaced patch cord and verified gigabit link."},
        )
        self.assertEqual(st_res, 200)
        self.assertEqual(res_done["ticket"]["status"], "Resolved")
        self.assertIsNotNone(res_done["ticket"]["resolution"])

    def test_09_metrics_calculation(self) -> None:
        """T12: Dashboard metrics match database open count, avg resolution time, and max time."""
        # Insert controlled resolution timing directly in DB to verify exact arithmetic
        conn = get_connection(self.db_path)
        try:
            open_cnt_db = conn.execute("SELECT COUNT(*) AS c FROM tickets WHERE status != 'Resolved'").fetchone()["c"]
            res_rows = conn.execute(
                """
                SELECT t.created_at, r.resolved_at
                FROM tickets t JOIN resolutions r ON r.ticket_id = t.ticket_id
                WHERE t.status = 'Resolved'
                """
            ).fetchall()
            durations = [
                max(0.0, (datetime.fromisoformat(r["resolved_at"]) - datetime.fromisoformat(r["created_at"])).total_seconds() / 3600.0)
                for r in res_rows
            ]
            expected_avg = round(sum(durations) / len(durations), 2)
            expected_max = round(max(durations), 2)
        finally:
            conn.close()

        st, m = self._request("GET", "/dashboard/metrics", token=self.admin1_token)
        self.assertEqual(st, 200)
        self.assertEqual(m["open_ticket_count"], open_cnt_db)
        self.assertAlmostEqual(m["average_resolution_hours"], expected_avg, places=2)
        self.assertAlmostEqual(m["max_resolution_hours_observed"], expected_max, places=2)

    def test_10_unknown_id_returns_404(self) -> None:
        """T13: Unknown ticket ID returns clean 404."""
        st, data = self._request("GET", "/tickets/TKT-99999", token=self.admin1_token)
        self.assertEqual(st, 404)
        self.assertIn("not found", data["error"].lower())

    def test_11_concurrent_assignment_atomic(self) -> None:
        """T14: Two admins assign the same Open ticket simultaneously; only one succeeds."""
        _, created = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            json_body={
                "title": "Race condition test workstation",
                "description": "Testing concurrent admin assignment.",
                "category": "hardware",
                "priority": "High",
                "location": "CSE AI Lab - PC-20",
            },
        )
        tid = created["ticket_id"]

        results: list[int] = []
        barrier = threading.Barrier(2)

        def worker(token: str, tech_id: str) -> None:
            barrier.wait()
            code, _ = self._request(
                "PATCH",
                f"/tickets/{tid}/assign",
                token=token,
                json_body={"technician_id": tech_id},
            )
            results.append(code)

        t1 = threading.Thread(target=worker, args=(self.admin1_token, "USR-TECH-1"))
        t2 = threading.Thread(target=worker, args=(self.admin2_token, "USR-TECH-2"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sorted(results), [200, 409])
        _, detail = self._request("GET", f"/tickets/{tid}", token=self.admin1_token)
        assign_events = [h for h in detail["ticket"]["history"] if h["new_status"] == "Assigned"]
        self.assertEqual(len(assign_events), 1)

    def test_12_admin_seen_checkbox_and_permissions(self) -> None:
        """T15: Admin can toggle Admin Seen checkbox; non-admins get 403 Forbidden."""
        # Non-admin blocked
        st_forb, _ = self._request(
            "PATCH",
            "/tickets/TKT-198/seen",
            token=self.rep1_token,
            json_body={"admin_seen": True},
        )
        self.assertEqual(st_forb, 403)

        # Admin checks Seen
        st_on, res_on = self._request(
            "PATCH",
            "/tickets/TKT-198/seen",
            token=self.admin1_token,
            json_body={"admin_seen": True},
        )
        self.assertEqual(st_on, 200)
        self.assertTrue(res_on["ticket"]["admin_seen"])

        # Admin unchecks Seen
        st_off, res_off = self._request(
            "PATCH",
            "/tickets/TKT-198/seen",
            token=self.admin1_token,
            json_body={"admin_seen": False},
        )
        self.assertEqual(st_off, 200)
        self.assertFalse(res_off["ticket"]["admin_seen"])

    def test_13_admin_camera_access_and_snapshot(self) -> None:
        """T17: Admin-only camera feed access and snapshot attachment to ticket."""
        # Reporter blocked from camera endpoints
        st_rep, _ = self._request("GET", "/cameras", token=self.rep1_token)
        self.assertEqual(st_rep, 403)

        st_tech_snap, _ = self._request(
            "POST",
            "/tickets/TKT-198/camera-snapshot",
            token=self.tech1_token,
            json_body={"camera_id": "CAM-CSE-AI-01", "image_base64": base64.b64encode(VALID_PNG_BYTES).decode()},
        )
        self.assertEqual(st_tech_snap, 403)

        # Admin accesses camera list & attaches snapshot
        st_cams, cams_data = self._request("GET", "/cameras", token=self.admin1_token)
        self.assertEqual(st_cams, 200)
        self.assertTrue(any(c["camera_id"] == "CAM-DEVICE-LOCAL" for c in cams_data["cameras"]))

        st_snap, snap_data = self._request(
            "POST",
            "/tickets/TKT-198/camera-snapshot",
            token=self.admin1_token,
            json_body={
                "camera_id": "CAM-CSE-AI-01",
                "image_base64": f"data:image/png;base64,{base64.b64encode(VALID_PNG_BYTES).decode()}",
                "note": "Verified PC-12 power indicator off via camera",
            },
        )
        self.assertEqual(st_snap, 201)
        self.assertIn("attachment_id", snap_data)

    def test_14_builtin_ai_triage_and_assistant(self) -> None:
        """T18: Built-in AI model predicts category, recommends technician, and answers Admin queries."""
        # Non-admin blocked
        st_forb, _ = self._request("POST", "/ai/assistant", token=self.rep1_token, json_body={"query": "who to assign"})
        self.assertEqual(st_forb, 403)

        # AI triage for TKT-198
        st_triage, triage = self._request("GET", "/ai/triage/TKT-198", token=self.admin1_token)
        self.assertEqual(st_triage, 200)
        self.assertEqual(triage["category_analysis"]["predicted_category"], "hardware")
        self.assertIsNotNone(triage["top_recommendation"])

        # AI assistant Q&A
        st_chat, chat = self._request(
            "POST",
            "/ai/assistant",
            token=self.admin1_token,
            json_body={"query": "Which issues are unseen by admin?"},
        )
        self.assertEqual(st_chat, 200)
        self.assertIn("TKT-198", chat["answer"])

    def test_15_static_ui_and_multipart_upload(self) -> None:
        """Verify UI assets, health endpoint, and multipart/form-data ticket upload."""
        for path, expected in (
            ("/health", b'"status": "ok"'),
            ("/", b"Smart Campus &amp; Lab Resource Issue Tracker"),
            ("/static/app.js", b"openDeviceWebcam"),
            ("/static/styles.css", b".camera-stage"),
        ):
            with urlopen(f"{self.base_url}{path}", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(expected, resp.read())

        boundary = "----CampusBoundary7MA4YWxkTrZu0gW"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nMultipart photo test\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"description\"\r\n\r\nTesting multipart photo upload.\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"category\"\r\n\r\nhardware\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"priority\"\r\n\r\nMedium\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"location\"\r\n\r\nCSE AI Lab - PC-15\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"lab.png\"\r\nContent-Type: image/png\r\n\r\n".encode()
            + VALID_PNG_BYTES
            + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        body = b"".join(parts)
        st, data = self._request(
            "POST",
            "/tickets",
            token=self.rep1_token,
            raw_body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(st, 201)
        _, detail = self._request("GET", f"/tickets/{data['ticket_id']}", token=self.rep1_token)
        self.assertEqual(len(detail["ticket"]["attachments"]), 1)


if __name__ == "__main__":
    unittest.main()
