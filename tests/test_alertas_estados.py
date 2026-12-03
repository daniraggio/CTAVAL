import copy
import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

import xlrd

SPEC = importlib.util.spec_from_file_location("alertas", Path(__file__).parents[1] / "scripts" / "alertas_estados.py")
alerts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(alerts)
alerts.RECIPIENT = "operations@example.test"
alerts.SENDER = "alerts@example.test"


class MemoryState:
    def __init__(self):
        self.state = {}
        self.saves = 0

    def load(self):
        return copy.deepcopy(self.state)

    def save(self, state):
        self.state = copy.deepcopy(state)
        self.saves += 1


class FakeSheet:
    name = "AVALTG22-ESTADO_OPE"
    ncols = 27

    def __init__(self, rows):
        self.rows = [["titulo"] + [""] * 26, ["variable"] + [""] * 26,
                     ["Fecha", "Dow", *range(1, 25), "avg"], *rows]
        self.nrows = len(self.rows)

    def cell_value(self, row, col):
        return self.rows[row][col]

    def cell_type(self, row, col):
        return xlrd.XL_CELL_DATE if col == 0 and isinstance(self.rows[row][col], (int, float)) else xlrd.XL_CELL_TEXT


def row(day, hours):
    serial = (day - date(1899, 12, 30)).days
    return [serial, "día", *hours, ""]


def report():
    return {"cutoff": "2026-12-01", "snapshot": "snapshot-1", "warnings": [],
            "alerts": [{"unit": "AVALTV12", "start": 0, "end": 24, "code": "i-i", "sources": ["ESTADO_OPE"]}]}


class StateAlertsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 8, tzinfo=alerts.ARG)

    def test_only_indisponibilities(self):
        self.assertEqual(alerts.intervals(["lib", "", "===", "cop", "arr"]), [])
        self.assertFalse(alerts.unavailable(0))

    def test_groups_hours_and_does_not_join_distinct_codes(self):
        self.assertEqual(alerts.intervals(["lib", "i-i", "i-i", "i-s", "lib"]),
                         [{"start": 1, "end": 3, "code": "i-i"}, {"start": 3, "end": 4, "code": "i-s"}])

    def test_normalizes_source_codes(self):
        self.assertTrue(alerts.unavailable(" I–S "))

    def test_dates_future_blanks_and_last_hour(self):
        sheet = FakeSheet([row(date(2026, 12, 1), ["lib"] * 23 + ["i-i"]),
                           row(date(2026, 12, 2), [""] * 24), row(date(2026, 12, 3), ["i-i"] * 24)])
        result = alerts.read_sheet(sheet, 0, 2026, 12, date(2026, 12, 3))
        self.assertEqual(list(result), [date(2026, 12, 1)])
        self.assertEqual(alerts.intervals(result[date(2026, 12, 1)])[0]["end"], 24)

    def test_wrong_month_rejected(self):
        with self.assertRaisesRegex(ValueError, "fuera del período"):
            alerts.read_sheet(FakeSheet([row(date(2026, 11, 30), ["i-i"] * 24)]), 0, 2026, 12, self.now.date())

    def test_wrong_hour_header_rejected(self):
        sheet = FakeSheet([])
        sheet.rows[2][2] = "Promedio"
        with self.assertRaisesRegex(ValueError, "horaria"):
            alerts.read_sheet(sheet, 0, 2026, 12, self.now.date())

    def test_duplicate_dates_rejected(self):
        item = row(date(2026, 12, 1), ["lib"] * 24)
        with self.assertRaisesRegex(ValueError, "duplicada"):
            alerts.read_sheet(FakeSheet([item, item]), 0, 2026, 12, self.now.date())

    def test_message_recipient_cutoff_and_no_realtime_claim(self):
        message = alerts.build_message(report(), self.now)
        self.assertEqual(message["To"], "operations@example.test")
        self.assertEqual(message["From"], "alerts@example.test")
        self.assertIn("00:00 a 24:00", message.get_content())
        self.assertIn("no el estado en tiempo real", message.get_content())

    def test_deduplicates_retry_but_repeats_next_day(self):
        store, sent = MemoryState(), []
        self.assertEqual(alerts.deliver(report(), self.now, store, sent.append), "enviado")
        self.assertEqual(alerts.deliver(report(), self.now, store, sent.append), "ya_enviado")
        self.assertEqual(alerts.deliver(report(), self.now + timedelta(days=1), store, sent.append), "enviado")
        self.assertEqual(len(sent), 2)

    def test_no_mail_without_outages(self):
        sample = report()
        sample["alerts"] = []
        store, sent = MemoryState(), []
        self.assertEqual(alerts.deliver(sample, self.now, store, sent.append), "sin_indisponibilidades")
        self.assertEqual(store.saves, 0)
        self.assertFalse(sent)

    def test_ambiguous_smtp_does_not_resend(self):
        store = MemoryState()
        with self.assertRaises(TimeoutError):
            alerts.deliver(report(), self.now, store, lambda message: (_ for _ in ()).throw(TimeoutError()))
        sent = []
        with self.assertRaisesRegex(RuntimeError, "incierto"):
            alerts.deliver(report(), self.now, store, sent.append)
        self.assertFalse(sent)

    def test_state_reservation_failure_prevents_smtp(self):
        store, sent = MemoryState(), []
        with patch.object(store, "save", side_effect=RuntimeError("GitHub falló")):
            with self.assertRaises(RuntimeError):
                alerts.deliver(report(), self.now, store, sent.append)
        self.assertFalse(sent)

    def test_workflow_order_and_failed_alert_preserves_old_summary(self):
        import yaml
        data = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/update_aval.yml").read_text())
        steps = data["jobs"]["descargar-planillas"]["steps"]
        publish = next(i for i, step in enumerate(steps) if step.get("id") == "publicar-planillas")
        check = next(i for i, step in enumerate(steps) if "alertas_estados.py --send" in step.get("run", ""))
        old = next(i for i, step in enumerate(steps) if "send_resumen.py" in step.get("run", ""))
        self.assertLess(publish, check)
        self.assertLess(check, old)
        self.assertNotIn("if", steps[check])
        self.assertIn("publicar-planillas.outcome == 'success'", steps[old]["if"])
        self.assertFalse(data["concurrency"]["cancel-in-progress"])


if __name__ == "__main__":
    unittest.main()
