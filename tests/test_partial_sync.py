"""Synthetic partial pulls through the real refresh + render pipeline; no Google calls."""
from __future__ import annotations

import json
import shutil
import re
import subprocess
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import pull
import render
import serve
import sync_state
from sources import google_health as gh


TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
STAMP = "2026-01-01T12:00:00+00:00"


def rec(day, value, **extra):
    return {"date": day.isoformat(), "value": value, "source": "fitbit_air", **extra}


def sleep(day, minutes):
    return {"date": day.isoformat(), "start": f"{day.isoformat()}T00:00:00",
            "end": f"{day.isoformat()}T07:00:00", "main": True, "nap": False,
            "minutes_asleep": minutes, "minutes_in_bed": minutes + 20,
            "efficiency": 95, "stages": {"deep": 90, "rem": 80}, "source": "fitbit_air"}


def exercise(day):
    return {"id": "synthetic", "source": "fitbit_air", "type": "WALKING",
            "start": f"{day.isoformat()}T14:00:00", "end": f"{day.isoformat()}T14:20:00",
            "duration_min": 20, "calories": 100, "avg_hr": 100, "distance_km": 1.0}


def workout(day):
    return {"id": "synthetic-workout", "title": "Synthetic", "start": f"{day.isoformat()}T18:00:00",
            "end": f"{day.isoformat()}T19:00:00", "duration_min": 60, "volume": 0,
            "working_sets": 0, "exercises": []}


def fixture(**overrides):
    values = {k: [] for k in sync_state.DAILY}
    values.update(profile={"age": 30}, steps=[rec(YESTERDAY, 6200)],
                  hrv=[rec(YESTERDAY, 40)], sleep=[sleep(YESTERDAY, 400)],
                  exercise=[exercise(YESTERDAY)], weight=[rec(YESTERDAY, 70)])
    return {**values, **overrides}


class PullIntegration(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        shutil.copyfile(render.TEMPLATE, self.root / "index.html")
        for module in (pull, render):
            self.stack.enter_context(patch.object(module, "ROOT", self.root))
        self.stack.enter_context(patch.object(render, "TEMPLATE", self.root / "index.html"))
        self.stack.enter_context(patch.object(render, "PAGE", self.root / "build" / "index.html"))
        self.stack.enter_context(patch.object(serve, "ROOT", self.root))
        self.stack.enter_context(patch.object(serve, "REMOTE", False))
        self.stack.enter_context(patch.object(serve, "_state", {"last_try": 0.0, "last": None}))
        self.stack.enter_context(redirect_stdout(StringIO()))
        self.hevy = self.stack.enter_context(patch.object(pull.hevy_csv, "load",
            return_value={"status": "no_export", "workouts": []}))
        # Exercise the actual HTTP endpoints used by browsers and widgets.
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.stack.callback(self.server.server_close)
        self.stack.callback(thread.join, 3)
        self.stack.callback(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def api(self, path, method="GET"):
        with urlopen(Request(self.url + path, method=method), timeout=3) as response:
            return json.load(response)

    def refresh(self, values, errors=(), hr=None):
        serve._state["last_try"] = 0  # start a fresh fetch without waiting a minute
        with patch.object(pull, "pull_google", return_value=(values, list(errors), object())), \
             patch.object(gh, "heart_rate_window", side_effect=hr if isinstance(hr, Exception) else None,
                          return_value=hr):
            return self.api("/api/refresh", "POST")

    def stored(self):
        return json.loads((self.root / "data.json").read_text())

    def dashboard(self):
        return json.loads((self.root / "dashboard_data.json").read_text())

    def test_partial_keeps_only_failed_metrics_and_recovery_replaces_them(self):
        first = self.refresh(fixture())
        self.assertEqual(first["status"], "ok")
        initial = self.stored()
        stamp = initial["metric_sync"]["steps"]["last_success"]
        second = self.refresh(fixture(steps=None, hrv=[], sleep=None, exercise=None,
                                      weight="unavailable", active_minutes=[rec(TODAY, 25, light=120)]),
                              ["steps: API failed", "sleep: API failed", "exercise: API failed"])
        self.assertEqual(second["status"], "partial")
        data = self.stored()
        self.assertEqual(data["sources"]["fitbit_air"]["status"], "partial")
        self.assertEqual(data["metric_sync"]["steps"], {"status": "stale", "last_success": stamp})
        self.assertEqual(data["metric_sync"]["sleep"]["status"], "stale")
        self.assertEqual(data["metric_sync"]["exercise"]["status"], "stale")
        self.assertEqual(data["metric_sync"]["hrv"]["status"], "empty")
        self.assertEqual(data["metric_sync"]["weight"]["status"], "unavailable")
        self.assertEqual(data["daily"][0]["steps"], 6200)
        self.assertNotIn("hrv", data["daily"][0])
        self.assertEqual(data["daily"][-1]["active_minutes"], 25)
        self.assertEqual(data["sleep"], initial["sleep"])
        self.assertEqual(data["sessions"], initial["sessions"])
        self.assertEqual(data["weight"], [])
        self.assertIn("Steps: stale", "\n".join(data["warnings"]))
        page = self.dashboard()
        self.assertEqual(page["metric_sync"], data["metric_sync"])
        self.assertNotIn("google_cache", page)
        self.assertNotIn("workout_hr_cache", page)
        self.assertIn("Steps: stale", "\n".join(page["warnings"]))
        widget = self.api("/api/widget")
        self.assertEqual(widget["steps"]["value"], 6200)
        self.assertEqual(widget["metric_sync"]["steps"]["last_success"], stamp)
        self.assertNotIn("google_cache", widget)
        with urlopen(self.url + "/", timeout=3) as response:
            html = response.read().decode()
        self.assertIn('"status":"stale"', html)
        self.assertIn("Partial sync.", html)
        self.assertIn("Google Health sync by metric", html)

        result = self.refresh(fixture(steps=[], hrv=[rec(TODAY, 45)],
                                      sleep=[sleep(TODAY, 430)], exercise=[], weight=[]))
        self.assertEqual(result["status"], "ok")
        data = self.stored()
        self.assertEqual(data["metric_sync"]["steps"]["status"], "empty")
        self.assertNotIn("steps", data["baselines"])
        self.assertEqual(data["sleep"][0]["minutes_asleep"], 430)
        self.assertEqual(data["sessions"], [])
        self.assertEqual(data["metric_sync"]["sleep"]["status"], "ok")
        self.assertNotEqual(data["metric_sync"]["sleep"]["last_success"], stamp)
        self.assertFalse(sync_state.issues(data["metric_sync"]))

    def test_first_failure_has_no_invented_value_or_timestamp(self):
        result = self.refresh(fixture(steps=None), ["steps: no response"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["metric_sync"]["steps"], {"status": "error", "last_success": None})
        self.assertNotIn("steps", self.stored()["baselines"])

    def test_workout_heart_rate_retained_then_cleared_by_empty_success(self):
        self.hevy.return_value = {"status": "ok", "workouts": [workout(YESTERDAY)],
                                  "export_date": YESTERDAY.isoformat(), "export_file": "synthetic.csv"}
        first = self.refresh(fixture(exercise=[]), hr={"avg_hr": 120, "max_hr": 155, "samples": 20})
        self.assertEqual(first["status"], "ok")
        stamp = first["metric_sync"]["workout_hr"]["last_success"]
        result = self.refresh(fixture(exercise=[]), hr=RuntimeError("temporary failure"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.stored()["sessions"][0]["max_hr"], 155)
        self.assertEqual(result["metric_sync"]["workout_hr"]["last_success"], stamp)
        self.assertEqual(result["metric_sync"]["workout_hr"]["cached_windows"], 1)
        result = self.refresh(fixture(exercise=[]), hr=None)
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(self.stored()["sessions"][0]["max_hr"])
        self.assertEqual(result["metric_sync"]["workout_hr"]["status"], "empty")

    def test_no_google_and_total_failure_do_not_destroy_last_known_records(self):
        self.refresh(fixture())
        old = self.stored()
        self.assertEqual(pull.run(no_google=True)["status"], "ok")
        self.assertEqual(self.stored()["google_cache"], old["google_cache"])
        self.assertEqual(self.stored()["metric_sync"], {})
        with patch.object(pull, "pull_google", side_effect=gh.SignInRequired("expired")):
            result = pull.run(interactive=False)
        self.assertEqual(result["status"], "signin_needed")
        self.assertEqual(self.stored()["google_cache"], old["google_cache"])
        result = self.refresh(fixture(steps=None), ["steps: timeout"])
        self.assertEqual(result["metric_sync"]["steps"]["status"], "stale")
        self.assertEqual(self.stored()["daily"][0]["steps"], 6200)


class TemplateSyntaxTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js not installed")
    def test_inline_scripts_and_widget_syntax(self):
        root = Path(__file__).resolve().parents[1]
        # The dashboard declares its data in one script and the implementation
        # in the next. Parse them as a single script to also catch name clashes.
        scripts = re.findall(r"<script>(.*?)</script>", (root / "index.html").read_text(), re.S)
        self.assertGreaterEqual(len(scripts), 2)
        subprocess.run(["node", "--check", "-"], input="\n".join(scripts), text=True, check=True)
        subprocess.run(["node", "--check", "--input-type=module"], input=(root / "widget.js").read_text(),
                       text=True, check=True)


class CacheTest(unittest.TestCase):
    def test_legacy_migration_and_rolling_window(self):
        old_date = TODAY - timedelta(days=91)
        legacy = {"pulled_at": STAMP, "sources": {"fitbit_air": {"status": "ok"}},
                  "daily": [{"date": old_date.isoformat(), "steps": 500},
                            {"date": YESTERDAY.isoformat(), "steps": 4000}],
                  "sleep": [sleep(old_date, 300), sleep(YESTERDAY, 430)],
                  "sessions": [exercise(old_date), {**exercise(YESTERDAY), "sources": ["fitbit_air"]}],
                  "weight": [rec(old_date, 75), rec(YESTERDAY, 70)]}
        g, cache, states = sync_state.retain_metrics(
            {"steps": None, "sleep": None, "exercise": None, "weight": None}, legacy,
            TODAY - timedelta(days=90), TODAY, "later")
        self.assertEqual([r["value"] for r in g["steps"]], [4000])
        self.assertEqual(len(g["sleep"]), 1)
        self.assertEqual(len(g["exercise"]), 1)
        self.assertEqual(len(g["weight"]), 1)
        self.assertEqual(states["steps"], {"status": "stale", "last_success": STAMP})
        self.assertEqual(cache["steps"]["value"], g["steps"])
        g, _, states = sync_state.retain_metrics({"steps": None}, {"google_cache": cache},
                                                 TODAY, TODAY, "next")
        self.assertEqual(g["steps"], [])
        self.assertEqual(states["steps"]["last_success"], STAMP)

    def test_successful_empty_replaces_old_cache_even_on_later_failure(self):
        old = {"google_cache": {"steps": {"value": [rec(YESTERDAY, 10)], "last_success": STAMP}}}
        g, cache, states = sync_state.retain_metrics({"steps": []}, old, YESTERDAY, TODAY, "second")
        self.assertEqual(g["steps"], [])
        self.assertEqual(states["steps"], {"status": "empty", "last_success": "second"})
        g, _, states = sync_state.retain_metrics({"steps": None}, {"google_cache": cache},
                                                YESTERDAY, TODAY, "third")
        self.assertEqual(g["steps"], [])
        self.assertEqual(states["steps"]["last_success"], "second")

    def test_optional_unsupported_not_a_partial_failure(self):
        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(StringIO()))
            stack.enter_context(patch.object(gh, "authorized_session", return_value=object()))
            for name in ("fetch_profile", "fetch_daily_rollup", "fetch_daily_type",
                         "fetch_sleep", "fetch_exercise"):
                stack.enter_context(patch.object(gh, name, return_value=[]))
            stack.enter_context(patch.object(gh, "fetch_samples", side_effect=gh.ApiError(404, "not supported", "synthetic")))
            values, errors, _ = pull.pull_google(90, debug=False, interactive=False)
        self.assertEqual(values["weight"], "unavailable")
        self.assertEqual(errors, [])
        _, _, states = sync_state.retain_metrics(values, {}, YESTERDAY, TODAY, STAMP)
        self.assertEqual(states["weight"]["status"], "unavailable")
        self.assertFalse(sync_state.issues(states))


if __name__ == "__main__":
    unittest.main()
