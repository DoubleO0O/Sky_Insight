import unittest

from pressure_reference import (
    CALIBRATION,
    SAMPLES,
    calibrate,
    compare,
    observed,
    summarize,
)


def reading(step):
    # Two PSI seconds every ten seconds, and two swap pages per second.
    values = {
        "load_1": 1.0,
        "load_5": 2.0,
        "load_15": 3.0,
        "uptime": 900.0 + step,
        "swap_in_pages": 2 * step,
        "swap_out_pages": 0,
    }
    for resource in ("cpu", "memory", "io"):
        values[resource + ".some_us"] = 200000 * step
        values[resource + ".full_us"] = 0
        values[resource + ".some_avg10"] = 19.72
        values[resource + ".full_avg10"] = 0.0
    actual = dict(values, swap_in_bps=8192.0, swap_out_bps=0.0)
    for resource in ("cpu", "memory", "io"):
        actual[resource + ".stalled"] = 20.0
    at = step * 1_000_000_000
    return {
        "before": {"begin_ns": at, "end_ns": at + 1000, "counters": values.copy()},
        "after": {"begin_ns": at + 1500000, "end_ns": at + 2000000, "counters": values.copy()},
        "reported": {"counters": actual, "window_ms": 1000, "sequence": step},
    }


class PressureReferenceTests(unittest.TestCase):
    def setUp(self):
        self.rows = [reading(i) for i in range(CALIBRATION + 1 + SAMPLES)]
        self.limits = calibrate(self.rows[: CALIBRATION + 1], 4096)

    def test_calibration_is_excluded_and_zero_uses_absolute_error(self):
        self.rows[1]["reported"]["counters"]["cpu.stalled"] = 999
        diffs, results = summarize(self.rows, self.limits)
        self.assertEqual((len(results), len(diffs)), (23, 30))
        self.assertTrue(all(r["passed"] for r in results.values()))
        self.assertEqual(results["swap_out_bps"]["abs_p95"], 0.0)
        self.assertIsNone(results["swap_out_bps"]["rel_p95"])
        self.assertEqual(results["swap_in_bps"]["relative_samples"], SAMPLES)

    def test_counter_envelope_does_not_excuse_a_wrong_denominator_or_page_size(self):
        current = self.rows[-1]
        current["before"]["counters"]["cpu.some_us"] -= 50000
        current["after"]["counters"]["cpu.some_us"] += 50000
        current["reported"]["counters"]["cpu.stalled"] = 19.72
        current["reported"]["counters"]["swap_in_bps"] = 2048
        data = compare(self.rows[-2], current, self.limits)
        self.assertLess(data["cpu.stalled"]["minimum"], 19.72)
        self.assertGreater(data["cpu.stalled"]["maximum"], 19.72)
        self.assertFalse(data["cpu.stalled"]["passed"])
        self.assertFalse(data["swap_in_bps"]["passed"])
        self.assertTrue(data["io.stalled"]["passed"])

    def test_missing_samples_clock_skew_and_counter_reversals_cannot_pass(self):
        for field, value in (("sequence", 1), ("window_ms", 900)):
            with self.subTest(field=field):
                bad = reading(10)
                bad["reported"][field] = value
                with self.assertRaises(ValueError):
                    compare(reading(9), bad, self.limits)
        bad = reading(10)
        bad["before"]["counters"]["io.some_us"] = 0
        with self.assertRaisesRegex(ValueError, "counter reset"):
            compare(reading(9), bad, self.limits)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            summarize(self.rows[:-1], self.limits)
        with self.assertRaisesRegex(ValueError, "changed limits"):
            summarize(self.rows, dict(self.limits, max_bracket_ms=99))

    def test_late_read_rejects_the_run_even_if_numeric_values_match(self):
        self.rows[-1]["after"]["end_ns"] += 101_000_000
        _, results = summarize(self.rows, self.limits)
        self.assertFalse(any(r["passed"] for r in results.values()))

    def test_incomplete_reference_cannot_pass_as_a_smaller_field_set(self):
        for row in self.rows:
            for source in ("reported", "before", "after"):
                del row[source]["counters"]["memory.full_us"]
        with self.assertRaisesRegex(ValueError, "reference fields"):
            summarize(self.rows, self.limits)

    def test_clock_order_and_resolution_are_validated_even_during_calibration(self):
        for side, key, value in (
            ("after", "begin_ns", 0),
            ("before", "end_ns", -1),
            ("reported", "window_ms", 1000.5),
        ):
            with self.subTest(side=side, key=key):
                calibration = [reading(i) for i in range(CALIBRATION + 1)]
                calibration[1][side][key] = value
                with self.assertRaisesRegex(ValueError, "clock"):
                    calibrate(calibration, 4096)

    def test_first_measured_rate_requires_a_verified_previous_counter(self):
        self.rows[CALIBRATION]["reported"]["counters"]["swap_in_pages"] += 1
        self.rows[CALIBRATION + 1]["reported"]["counters"]["swap_in_bps"] = 4096
        self.rows[CALIBRATION + 1]["before"]["counters"]["swap_in_pages"] -= 1
        with self.assertRaisesRegex(ValueError, "baseline"):
            summarize(self.rows, self.limits)

    def test_absent_field_and_suspend_are_not_treated_as_zero(self):
        bad = reading(10)
        bad["reported"]["counters"]["memory.stalled"] = None
        with self.assertRaisesRegex(ValueError, "missing"):
            compare(reading(9), bad, self.limits)
        with self.assertRaisesRegex(ValueError, "suspension"):
            observed({"schema": 1, "dropped": 0, "suspended_ms": 5000})
        with self.assertRaisesRegex(ValueError, "complete"):
            observed({"schema": 1, "dropped": 1})
