import os
import tempfile
import unittest
from unittest.mock import patch


class State(unittest.TestCase):
    def test_clock_and_expiry(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, DATABASE_URL="", VERCEL="0", DATABASE=tmp + "/time.db", STEP_SECONDS="20"),
        ):
            import commerce as c
            import server as s

            s.evaluate(c.Profile(city="Bengaluru"))
            token = c.uid.set(1)
            self.addCleanup(c.uid.reset, token)
            with patch("time.time", return_value=1000) as clock:
                s.add_to_cart("D0001")
                key = s.preview_order().confirmation_id
                clock.return_value = 1300
                with self.assertRaises(ValueError):
                    s.place_order(key)
                key = s.preview_order().confirmation_id
                oid = s.place_order(key).order.order_id
                for i, status in enumerate(
                    ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
                ):
                    clock.return_value = 1300 + 20 * i
                    self.assertEqual(s.track_order(oid).status, status)
                with self.assertRaises(ValueError):
                    s.cancel_order(oid)
