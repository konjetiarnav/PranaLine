"""Phase 2 verification tests for FastAPI endpoints, WebSocket streaming, LiveKit tokens, and Pillow Journey Cards."""

from __future__ import annotations

import io
import unittest

from fastapi.testclient import TestClient
from PIL import Image

from backend.database import seed_db
from backend.main import app


class Phase2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        seed_db(force=True)
        cls.client = TestClient(app)

    def test_health_config_and_analytics(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        cfg = self.client.get("/api/config")
        self.assertEqual(cfg.status_code, 200)
        data = cfg.json()
        self.assertEqual(len(data["doctors"]), 12)
        self.assertIn("ai_boundary", data)

        analytics = self.client.get("/api/analytics")
        self.assertEqual(analytics.status_code, 200)
        a_json = analytics.json()
        self.assertIn("autonomous_ratio_pct", a_json)
        self.assertIn("latency", a_json)

    def test_pillow_journey_card_and_recap_audio(self) -> None:
        card_resp = self.client.get("/api/appointments/APT-5001/card.png")
        self.assertEqual(card_resp.status_code, 200)
        self.assertEqual(card_resp.headers["content-type"], "image/png")

        img = Image.open(io.BytesIO(card_resp.content))
        self.assertEqual(img.size, (480, 680))

        meta = self.client.get("/api/appointments/APT-5001/recap-meta")
        self.assertEqual(meta.status_code, 200)
        self.assertIn("CD-102", meta.json()["recap_text"])

        wav = self.client.get("/api/appointments/APT-5001/recap.wav")
        self.assertEqual(wav.status_code, 200)
        self.assertEqual(wav.headers["content-type"], "audio/wav")
        self.assertTrue(wav.content.startswith(b"RIFF"))

    def test_simulate_failure_toggle_and_callbacks(self) -> None:
        r_on = self.client.post("/api/settings/simulate-failure", json={"enabled": True})
        self.assertEqual(r_on.status_code, 200)
        self.assertTrue(r_on.json()["simulate_hms_failure"])

        r_off = self.client.post("/api/settings/simulate-failure", json={"enabled": False})
        self.assertEqual(r_off.status_code, 200)
        self.assertFalse(r_off.json()["simulate_hms_failure"])

        cbs = self.client.get("/api/callbacks").json()["tickets"]
        self.assertGreaterEqual(len(cbs), 3)
        tid = cbs[0]["ticket_id"]
        upd = self.client.patch(f"/api/callbacks/{tid}", json={"status": "READY_TO_CALL"})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["status"], "READY_TO_CALL")

    def test_livekit_token_takeover_and_websocket_stream(self) -> None:
        tok = self.client.post(
            "/api/livekit/token",
            json={"room_name": "test-room-01", "participant_name": "Ramesh", "role": "patient", "language": "hi-IN"},
        )
        self.assertEqual(tok.status_code, 200)
        tok_data = tok.json()
        self.assertEqual(tok_data["room_name"], "test-room-01")
        self.assertTrue(len(tok_data["token"]) > 20)

        with self.client.websocket_connect("/ws/dashboard") as ws:
            snap = ws.receive_json()
            self.assertEqual(snap["type"], "snapshot")
            self.assertIn("patients", snap["data"])

            # Publish a PII-containing transcript and verify masking on WS stream
            pub = self.client.post(
                "/api/events/publish",
                json={
                    "event_type": "transcript",
                    "session_id": "test-room-01",
                    "patient_id": "PT-1001",
                    "data": {"speaker": "CALLER", "text": "My phone is 9845012345", "tier": "GREEN"},
                },
            )
            self.assertEqual(pub.status_code, 200)
            evt = ws.receive_json()
            self.assertEqual(evt["type"], "transcript")
            self.assertNotIn("9845012345", evt["data"]["text"])
            self.assertIn("+91-XXXX-XX2345", evt["data"]["text"])

            # Trigger 1-click Takeover and verify WS broadcast + session state
            tk = self.client.post("/api/sessions/test-room-01/takeover")
            self.assertEqual(tk.status_code, 200)
            tk_evt = ws.receive_json()
            self.assertEqual(tk_evt["type"], "takeover_status")
            self.assertTrue(tk_evt["data"]["human_taken_over"])

    def test_demo_simulate_turn_red_escalation(self) -> None:
        res = self.client.post(
            "/api/demo/simulate-turn",
            json={"text": "Seene mein tez dard hai aur saans nahi aa rahi", "session_id": "demo-red", "distress_score": 82.0},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["tier"], "RED")
        self.assertTrue(body["hard_lock_llm"])
        self.assertIsNotNone(body["sbar"])
        self.assertEqual(body["sbar"]["urgency"], "RED")


if __name__ == "__main__":
    unittest.main()
