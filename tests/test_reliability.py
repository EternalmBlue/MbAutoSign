from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from datetime import datetime, time
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import psutil
from playwright._impl._driver import compute_driver_executable
from playwright._impl._errors import TargetClosedError
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from mbautosign import cli as signin
from mbautosign import cloak_runtime as cloak
from mbautosign import runlog, scheduler
from mbautosign.settings import ROOT, Settings, load_settings


def config(root: Path, **overrides) -> Settings:
    return Settings(**({"profile": root / "profile", "headless": True, "timeout_ms": 2000,
                       "enabled": True, "scheduled_time": time(9), "timezone": ZoneInfo("Asia/Shanghai")}
                      | overrides))


def tar_payload(name: str) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        member = tarfile.TarInfo(name)
        contents = b"offline fixture"
        member.mode = 0o755
        member.size = len(contents)
        tar.addfile(member, io.BytesIO(contents))
    return output.getvalue()


class DownloadResponse(io.BytesIO):
    def geturl(self):
        return "https://example.invalid/fixture"


def inline_transfer(target, args, _deadline):
    try:
        target(*args)
    except SystemExit as exc:
        return exc.code
    return 0


def stalled_then_healthy_source(source, url, asset, path, log, deadline):
    if source == "official":
        path.write_bytes(b"unfinished transfer")
        path.with_suffix(".pid").write_text(str(os.getpid()), encoding="ascii")
        sleep(60)
    with patch.object(cloak, "urlopen", return_value=DownloadResponse(b"verified fixture")):
        cloak.transfer_worker(source, url, asset, path, log, deadline)


class ReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = Mock(spec=runlog.RunLog)

    def test_entrypoint_uses_config_only_and_never_creates_missing_config(self):
        cfg = config(self.root)
        with (patch.object(sys, "argv", ["signin.py"]),
              patch.dict(os.environ, {scheduler.RUN_ID_ENV: "", scheduler.RUN_DAY_ENV: ""}),
              patch.object(signin, "RunLog", return_value=self.log),
              patch.object(signin, "run_once", return_value=0) as single,
              patch.object(signin, "watch", return_value=0) as auto,
              patch.object(signin, "load_settings",
                           side_effect=[FileNotFoundError, config(self.root, enabled=False), cfg])):
            self.assertEqual(signin.main(), 2)
            self.assertEqual(self.log.event.call_args.args[0], "configuration_file_missing")
            self.assertIn("config.toml", self.log.event.call_args.kwargs["action"])
            single.assert_not_called()
            auto.assert_not_called()
            self.assertEqual(signin.main(), 0)
            single.assert_called_once()
            auto.assert_not_called()
            self.assertEqual(signin.main(), 0)
            auto.assert_called_once_with(cfg)

    def test_old_executable_is_ignored_and_old_schedule_key_is_compatible(self):
        path = self.root / "config.toml"
        defaults = (ROOT / "packaging" / "config.toml").read_text(encoding="utf-8")
        path.write_text(defaults.replace("enable = true", "enabled = true", 1).replace(
            "[browser]", '[browser]\nexecutable = "/untrusted/chrome"'), encoding="utf-8")
        cfg = load_settings(path)
        self.assertTrue(cfg.enabled)
        self.assertFalse(hasattr(cfg, "executable"))

    def test_debug_is_opt_in_and_requires_a_boolean(self):
        path = self.root / "config.toml"
        defaults = (ROOT / "packaging" / "config.toml").read_text(encoding="utf-8")
        path.write_text(defaults.split("\n", 1)[1], encoding="utf-8")
        self.assertFalse(load_settings(path).debug)
        path.write_text(defaults.replace("debug = false", "debug = true", 1), encoding="utf-8")
        self.assertTrue(load_settings(path).debug)
        path.write_text(defaults.replace("debug = false", 'debug = "true"', 1), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "debug"):
            load_settings(path)

    def test_old_page_timeout_is_preserved_without_shortening_browser_launch(self):
        path = self.root / "config.toml"
        defaults = (ROOT / "packaging" / "config.toml").read_text(encoding="utf-8")
        old = "\n".join(line for line in defaults.splitlines() if not line.startswith("launch_timeout_ms"))
        path.write_text(old, encoding="utf-8")
        cfg = load_settings(path)
        self.assertEqual((cfg.timeout_ms, cfg.launch_timeout_ms), (20000, 90000))
        path.write_text(old.replace("timeout_ms = 20000", "timeout_ms = 120000"), encoding="utf-8")
        cfg = load_settings(path)
        self.assertEqual((cfg.timeout_ms, cfg.launch_timeout_ms), (120000, 120000))

    def test_scheduler_retries_worker_exception_then_accepts_completion(self):
        cfg = config(self.root, retry_delay_seconds=15)
        clock = iter(datetime(2026, 1, day, hour, tzinfo=cfg.timezone) for day, hour in
                     [(1, 8), (1, 9), (1, 10), (2, 9)])
        elapsed = iter((0, 15))
        directory = self.root / "schedule"
        stopping = Event()
        attempted = []

        def worker(_cfg, _log, stop, day):
            attempted.append(day)
            if len(attempted) == 1:
                raise OSError("fixture spawn failure")
            scheduler.mark_completed(directory, day)
            if day == "2026-01-02":
                stop.set()

        with patch.object(scheduler, "POLL_SECONDS", 0):
            scheduler.daily_loop(cfg, self.log, stopping, now=lambda: next(clock), worker=worker,
                                 elapsed=lambda: next(elapsed), completions=directory)
        self.assertEqual(attempted, ["2026-01-01", "2026-01-01", "2026-01-02"])
        self.assertEqual(self.log.exception.call_args.args[0], "worker_execution_failed")
        self.assertFalse(any(call.args[0] == "schedule_retry_exhausted" for call in self.log.event.call_args_list))

    def test_restart_ignores_legacy_dispatch_marker_and_skips_only_confirmed_day(self):
        cfg = config(self.root)
        directory = self.root / "schedule"
        day = "2026-01-01"
        now = datetime(2026, 1, 1, 9, tzinfo=cfg.timezone)
        scheduler.claim_day(directory, day)  # Older versions wrote this before launching the worker.
        attempts = []

        def fail(_cfg, _log, stop, attempt_day):
            attempts.append(attempt_day)
            stop.set()
            return 1

        for _ in range(2):
            scheduler.daily_loop(cfg, self.log, Event(), now=lambda: now, worker=fail, completions=directory)
            self.assertFalse(scheduler.completion_file(directory, day).exists())
        self.assertEqual(attempts, [day, day])

        scheduler.mark_completed(directory, day)
        stopped = Event()
        moments = iter([now, None])

        def final_clock():
            moment = next(moments)
            if moment is None:
                stopped.set()
            return moment or now

        with patch.object(scheduler, "POLL_SECONDS", 0):
            scheduler.daily_loop(cfg, self.log, stopped, now=final_clock, worker=fail, completions=directory)
        self.assertEqual(attempts, [day, day])
        self.log.event.assert_called_with("schedule_day_already_completed", day=day)

    def test_timed_out_process_is_reaped_and_a_later_worker_runs(self):
        cfg = config(self.root, job_timeout_seconds=2)
        marker = self.root / "child.pid"
        launch = ("import subprocess,sys,time; from pathlib import Path; "
                  "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                  "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)")
        scheduler.run_worker(cfg, self.log, Event(), "2026-01-01", command=[sys.executable, "-c", launch, str(marker)])
        try:
            descendant = psutil.Process(int(marker.read_text()))
        except psutil.NoSuchProcess:
            pass
        else:
            try:
                try:
                    self.assertEqual(descendant.status(), psutil.STATUS_ZOMBIE)
                except psutil.NoSuchProcess:
                    pass
            finally:
                try:
                    descendant.kill()
                except psutil.NoSuchProcess:
                    pass
        names = [call.args[0] for call in self.log.event.call_args_list]
        self.assertIn("worker_timeout", names)
        self.assertIn("worker_cleanup", names)
        self.assertFalse(self.log.event.call_args.kwargs["cleanup_failed"])
        scheduler.run_worker(cfg, self.log, Event(), "2026-01-02", command=[sys.executable, "-c", "pass"])
        self.assertEqual(self.log.event.call_args.kwargs["exit_code"], 0)

    def test_scheduler_retries_nonzero_timeout_and_unconfirmed_zero_exit_within_limit(self):
        cfg = config(self.root, retry_count=2, retry_delay_seconds=15)
        stop = Event()
        attempts = []
        instants = iter([(1, 0), (1, 14), (1, 15), (1, 30), (1, 45), (2, 0)])
        ticks = 0

        def now():
            nonlocal ticks
            instant = next(instants, None)
            if instant is None:
                stop.set()
                return datetime(2026, 1, 2, 9, tzinfo=cfg.timezone)
            day, ticks = instant
            return datetime(2026, 1, day, 9, 0, ticks, tzinfo=cfg.timezone)

        def worker(_config, _log, stopping, day):
            attempts.append((day, ticks))
            if day == "2026-01-02":
                stopping.set()
                return 0
            return {0: -11, 15: None, 30: 0}[ticks]

        with patch.object(scheduler, "POLL_SECONDS", 0):
            scheduler.daily_loop(cfg, self.log, stop, now=now, elapsed=lambda: ticks,
                                 worker=worker, completions=self.root / "schedule")
        self.assertEqual(attempts, [("2026-01-01", 0), ("2026-01-01", 15),
                                    ("2026-01-01", 30), ("2026-01-02", 0)])
        self.assertIn("schedule_retry_exhausted", [call.args[0] for call in self.log.event.call_args_list])

    def test_scheduler_rechecks_reserved_day_but_never_retries_across_midnight(self):
        cfg = config(self.root, retry_delay_seconds=15)
        for reserved in (True, False):
            with self.subTest(reserved=reserved):
                log = Mock(spec=runlog.RunLog)
                stop = Event()
                attempts = []
                logs = self.root / str(reserved)
                times = [(1, 9, 0), (1, 9, 40), (2, 9, 0)] if reserved else [(1, 23, 0), (2, 9, 0)]
                clock = iter(datetime(2026, 1, day, hour, 0, sec, tzinfo=cfg.timezone) for day, hour, sec in times)
                elapsed = iter((0, 20))

                def now():
                    current = next(clock, None)
                    if current is not None:
                        return current
                    stop.set()
                    return datetime(2026, 1, 2, 9, tzinfo=cfg.timezone)

                def worker(_cfg, _log, stopping, day):
                    attempts.append(day)
                    if day == "2026-01-02":
                        stopping.set()
                        return 0
                    if reserved:
                        scheduler.claim_day(logs / "attempts", day)
                        if len(attempts) == 2:
                            scheduler.mark_completed(logs / "schedule", day)
                    return 1

                with patch.object(scheduler, "POLL_SECONDS", 0):
                    scheduler.daily_loop(cfg, log, stop, now=now, elapsed=lambda: next(elapsed),
                                         worker=worker, completions=logs / "schedule")
                expected = ["2026-01-01"] * (2 if reserved else 1) + ["2026-01-02"]
                self.assertEqual(attempts, expected)
                event = "schedule_retry_started" if reserved else "schedule_retry_expired"
                self.assertIn(event, [call.args[0] for call in log.event.call_args_list])

    def test_truncated_download_uses_verified_fallback_and_then_reuses_cache(self):
        payload = tar_payload("chrome")
        asset = cloak.Asset("146.0.7680.177.5", "fixture.tar.gz", len(payload), hashlib.sha256(payload).hexdigest())
        cache = self.root / ".cloak-bin"
        incomplete = cache / "linux-x64" / f"chromium-{asset.version}"
        incomplete.mkdir(parents=True)
        (incomplete / "previous-file").touch()
        other_browser = self.root / "local-install" / "chromium-999.0.0.0" / "chrome"
        other_browser.parent.mkdir(parents=True)
        other_browser.write_bytes(b"not cloak")
        other_browser.chmod(0o755)

        with (patch.object(cloak, "platform_key", return_value=("Linux", "x64")),
              patch.dict(cloak.ASSETS, {("Linux", "x64"): asset}),
              patch.object(cloak, "bounded_transfer", side_effect=inline_transfer),
              patch.object(cloak, "urlopen", side_effect=[DownloadResponse(payload[:-1]),
                                                        DownloadResponse(payload)]) as fetch):
            first = cloak.resolve_cloak(self.log, cache=cache, home_cache=other_browser.parent.parent)
            second = cloak.resolve_cloak(self.log, cache=cache, home_cache=other_browser.parent.parent)
            self.assertEqual(first, second)
            self.assertEqual(first, (incomplete / "chrome").resolve())
            self.assertEqual(fetch.call_count, 2)
            failure = next(call.kwargs for call in self.log.event.call_args_list
                           if call.args[0] == "cloak_download_source_failed")
            self.assertEqual((failure["source"], failure["reason"]), ("official", "incomplete_download"))
            self.assertTrue(list(incomplete.parent.glob(".invalid-*/previous-file")))

    def test_tampered_download_never_installs(self):
        payload = tar_payload("chrome")
        asset = cloak.Asset("146.0.7680.177.5", "fixture.tar.gz", len(payload), "0" * 64)
        cache = self.root / ".cloak-bin"
        with (patch.object(cloak, "platform_key", return_value=("Linux", "x64")),
              patch.dict(cloak.ASSETS, {("Linux", "x64"): asset}),
              patch.object(cloak, "bounded_transfer", side_effect=inline_transfer),
              patch.object(cloak, "urlopen", side_effect=lambda *_a, **_kw: DownloadResponse(payload)) as fetch):
            with self.assertRaisesRegex(cloak.CloakError, "were rejected"):
                cloak.resolve_cloak(self.log, cache=cache, home_cache=self.root / "missing")
            self.assertEqual(fetch.call_count, 2)
            slot = cache / "linux-x64"
            self.assertEqual(list(slot.glob("chromium-*")), [])
            self.assertEqual(list(slot.glob(".download-*")), [])

    def test_offline_sources_log_both_failures_and_never_launch_browser(self):
        cache = self.root / ".cloak-bin"
        cfg = config(self.root)
        with (patch.object(cloak, "platform_key", return_value=("Linux", "x64")),
              patch.object(cloak, "bounded_transfer", side_effect=inline_transfer),
              patch.object(cloak, "urlopen", side_effect=[URLError(socket.gaierror("private DNS detail")),
                  HTTPError("https://example.invalid/?secret", 503, "unavailable", {}, None)]),
              patch.object(signin, "resolve_cloak", side_effect=lambda log: cloak.resolve_cloak(
                  log, cache=cache, home_cache=self.root / "missing")),
              patch.object(signin, "sync_playwright") as driver):
            code = signin.run_once(cfg, log=self.log, scheduled_day="2026-01-01")
            self.assertEqual(code, 1)
            driver.assert_not_called()
        failures = [call.kwargs for call in self.log.event.call_args_list
                    if call.args[0] == "cloak_download_source_failed"]
        self.assertEqual([(row["source"], row["reason"], row["http_status"]) for row in failures],
                         [("official", "dns", None), ("github", "http_status", 503)])
        self.assertEqual(self.log.event.call_args.kwargs["result"], "cloak_unavailable")
        self.assertNotIn("secret", str(self.log.mock_calls))
        self.assertEqual(list((cache / "linux-x64").glob(".download-*")), [])
        self.assertEqual(list((cache / "linux-x64").glob("chromium-*")), [])

    def test_stalled_transfer_is_killed_before_healthy_fallback_writes(self):
        archive = self.root / "fixture.tar"
        payload = b"verified fixture"
        asset = cloak.Asset("146.0.7680.177.5", archive.name, len(payload), hashlib.sha256(payload).hexdigest())
        log = runlog.RunLog("test", path=self.root / "events.jsonl", debug=True)
        # Cold process startup can exceed a few seconds on Windows. Allow time for the
        # fixture to write its PID, while still requiring cleanup before its 60-second sleep ends.
        with (patch.object(cloak, "DOWNLOAD_TIMEOUT_SECONDS", 20),
              patch.object(cloak, "transfer_worker", stalled_then_healthy_source),
              patch.object(runlog, "emit_console")):
            started = monotonic()
            cloak.download(asset, archive, log)
        self.assertLess(monotonic() - started, 25)
        self.assertEqual(archive.read_bytes(), payload)
        pid = int(archive.with_suffix(".pid").read_text(encoding="ascii"))
        self.assertFalse(psutil.pid_exists(pid))
        rows = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        self.assertIn(("official", "timeout"),
                      [(row.get("source"), row.get("reason")) for row in rows])

    def test_archive_cannot_write_outside_staging(self):
        archive = self.root / "archive.tar.gz"
        archive.write_bytes(tar_payload("../out"))
        staging = self.root / "staging"
        staging.mkdir()
        with self.assertRaises(cloak.CloakError):
            cloak.extract(archive, staging, is_zip=False)
        self.assertFalse((self.root / "out").exists())

    def test_windows_package_layout_is_supported(self):
        archive = self.root / "fixture.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("chrome-win64/chrome.exe", "fixture")
            bundle.writestr("chrome-win64/locales/en-US.pak", "fixture resource")
        intermediate = self.root / "intermediate"
        intermediate.mkdir()
        staging = intermediate / ".." / "staging"
        staging.mkdir()
        cloak.extract(archive, staging, is_zip=True)
        exe = staging / "chrome-win64" / "chrome.exe"
        exe.chmod(0o755)
        self.assertEqual(cloak.binary_in(staging, "Windows"), exe.resolve())

    def test_log_rotates_and_records_safe_location_instead_of_exception_text(self):
        log_path = self.root / "events.jsonl"
        log = runlog.RunLog("test", path=log_path, debug=True)
        with patch.object(runlog, "LOG_MAX_BYTES", 500), patch.object(runlog, "emit_console"):
            log.event("first", fixture_padding="x" * 380)
            try:
                raise ValueError("fixture secret must not be logged")
            except ValueError as exc:
                log.exception("second", exc)
        old = json.loads(log_path.with_name("events.jsonl.1").read_text(encoding="utf-8"))
        current = log_path.read_text(encoding="utf-8")
        self.assertEqual(old["event"], "first")
        self.assertEqual(json.loads(current)["error_type"], "ValueError")
        self.assertNotIn("fixture secret", current)

    def test_normal_and_debug_logs_use_separate_formats(self):
        plain_path, debug_path = self.root / "checkins.log", self.root / "checkins.jsonl"
        with (patch.object(runlog, "LOG_PATH", plain_path), patch.object(runlog, "DEBUG_LOG_PATH", debug_path),
              patch.object(runlog, "emit_console") as output):
            for debug in (False, True):
                log = runlog.RunLog("single", debug=debug)
                log.event("phase_started", phase="launch_browser")
                log.event("run_finished", result="signed", post_count=1)
        lines = plain_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("签到成功", lines[0])
        self.assertNotIn("post_count", lines[0])
        self.assertEqual(output.call_args_list[0].args, (lines[0],))
        rows = [json.loads(line) for line in debug_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["event"] for row in rows], ["phase_started", "run_finished"])
        self.assertEqual(rows[-1]["post_count"], 1)

    def test_checkin_uses_all_enabled_currency_fields_in_both_guards(self):
        page = Mock()
        signin.page_state(page)
        page_script, page_args = page.evaluate.call_args.args
        page.locator.return_value.evaluate.side_effect = RuntimeError("capture the browser callback")
        with patch.object(signin, "claim_day", return_value=True):
            signin.submit_checkin(page, Mock(), config(self.root), signin.CheckFlow(self.log),
                                  {"session_state": "signed_in"})
        post_script, post_args = page.locator.return_value.evaluate.call_args.args

        # Execute the actual browser callbacks with a fake DOM and fetch, using Playwright's bundled Node.
        node, _ = compute_driver_executable()
        result = subprocess.run([node, "-e", """
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const {pageScript, pageArgs, postScript, postArgs} = JSON.parse(fs.readFileSync(0, 'utf8'));
            const field = (name, value, disabled = false, type = 'hidden') =>
                ({name, value, type, matches: selector => selector === ':disabled' && disabled});
            const currency = value => field('currency_ids[]', value);
            const token = field('_xfToken', 'fixture-token');
            const cases = [
                ['one currency', [token, currency('one+1')], ['one+1']],
                ['two currencies', [token, currency('1'), currency('2')], ['1', '2']],
                ['three currencies', [token, currency('3'), currency('1'), currency('2')], ['3', '1', '2']],
                ['missing currency', [token], null],
                ['empty currency', [token, currency('1'), currency(' ')], null],
                ['missing token', [currency('1')], null],
                ['duplicate token', [token, token, currency('1')], null],
            ];
            (async () => {
                for (const [label, inputs, expected] of cases) {
                    const form = {action: postArgs.clock, method: 'post', enctype: 'application/x-www-form-urlencoded',
                        elements: [...inputs, field('currency_ids[]', 'disabled', true),
                            field('currency_ids[]', 'not-hidden', false, 'text'), field('unrelated', 'ignored')]};
                    const requests = [];
                    const scope = {URLSearchParams, AbortSignal, location: {href: pageArgs.home},
                        document: {querySelector: () => null, querySelectorAll: selector =>
                            selector === pageArgs.selector ? [form] : [{textContent: '今日尚未签到'}]},
                        fetch: async (url, {method, body}) => {
                            requests.push([url, method, [...body]]);
                            return {status: 303};
                        }};
                    const check = vm.runInNewContext(pageScript, scope);
                    const submit = vm.runInNewContext(postScript, scope);
                    assert.equal(check(pageArgs), expected ? 'ready' : 'missing_fields', label);
                    if (expected) {
                        assert.equal(await submit(form, postArgs), 303, label);
                        assert.deepEqual(requests, [[postArgs.clock, 'POST', [['_xfToken', token.value],
                            ...expected.map(value => ['currency_ids[]', value])]]], label);
                    } else {
                        await assert.rejects(submit(form, postArgs), /The fields changed/, label);
                        assert.deepEqual(requests, [], label);
                    }
                }
            })().catch(error => { console.error(error); process.exitCode = 1; });
        """], input=json.dumps({"pageScript": page_script, "pageArgs": page_args,
                                "postScript": post_script, "postArgs": post_args}),
            encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_expected_redirect_verifies_once_and_cross_site_redirect_is_not_followed(self):
        cases = [(303, "/", "signed_in", "signed"), (303, "/", "unknown", "confirmation_missing"),
                 (307, "https://example.invalid/", "signed_in", "unexpected_post_response")]
        for status, location, session, outcome in cases:
            with self.subTest(status=status, session=session):
                cfg = config(self.root)
                flow = signin.CheckFlow(self.log)
                page, cdp = Mock(), Mock()
                handlers = {}
                cdp.on.side_effect = lambda name, handler: handlers.update({name: handler})

                def fetch(*_args):
                    flow.posts += 1
                    sent = handlers["Network.requestWillBeSent"]
                    sent({"requestId": "fixture", "request": {"method": "POST", "url": signin.CLOCK}})
                    sent({"requestId": "fixture", "request": {"method": "GET", "url": signin.HOME},
                          "redirectResponse": {"url": signin.CLOCK, "status": status, "headers": {"location": location}}})
                    return 0

                page.locator.return_value.evaluate.side_effect = fetch
                with (patch.object(signin, "claim_day", return_value=True),
                      patch.object(signin, "inspect_home", return_value={"home_status": 200,
                                   "result": "already_signed", "session_state": session}) as verify):
                    result = signin.submit_checkin(page, cdp, cfg, flow, {"session_state": "signed_in"})
                self.assertEqual(result["result"], outcome)
                self.assertEqual(result["post_count"], 1)
                self.assertEqual(verify.call_count, int(status == 303))
                self.assertFalse(flow.armed)

    def test_checkin_waits_for_security_page_then_stops_when_already_signed(self):
        cfg = config(self.root, challenge_wait_seconds=10)
        context = Mock(pages=[Mock()])
        blocked = {"home_status": 468, "session_state": "unknown", "result": "security_check", "post_count": 0}
        recovered = {"home_status": 200, "session_state": "signed_in", "result": "already_signed", "post_count": 0}
        with (patch.object(signin, "LOG_DIR", self.root),
              patch.object(signin, "browser_session", return_value=nullcontext(context)),
              patch.object(signin, "inspect_home", side_effect=[blocked.copy(), recovered.copy()]),
              patch.object(signin, "restore_login", return_value={"login_result": "already_logged_in"}) as login):
            self.assertEqual(signin.run_once(cfg, log=self.log), 0)
            login.assert_called_once()
            self.assertEqual(login.call_args.kwargs["challenge_wait_ms"], 10000)
            self.assertEqual(self.log.event.call_args.kwargs["post_count"], 0)

    def test_completion_records_only_verified_result_for_the_current_day(self):
        cfg = config(self.root)
        day = datetime.now(cfg.timezone).date().isoformat()
        cases = [
            ("ready", "signed_in", "signed", day, True, 0),
            ("already_signed", "signed_in", None, day, True, 0),
            ("already_signed", "unknown", None, day, False, 1),
            ("ready", "signed_in", "confirmation_missing", day, False, 1),
            ("ready", "signed_in", "attempt_already_reserved", day, False, 1),
            ("already_signed", "signed_in", None, "2020-01-01", False, 0),
        ]
        for index, (state, session, submission, scheduled_day, completed, exit_code) in enumerate(cases):
            with self.subTest(state=state, session=session, submission=submission, day=scheduled_day):
                logs = self.root / str(index)
                home = {"result": state, "session_state": session, "home_status": 200, "post_count": 0}
                context = Mock(pages=[Mock()])
                with (patch.object(signin, "LOG_DIR", logs),
                      patch.object(signin, "browser_session", return_value=nullcontext(context)),
                      patch.object(signin, "inspect_home", return_value=home),
                      patch.object(signin, "submit_checkin", return_value={"result": submission}) as submit):
                    self.assertEqual(signin.run_once(cfg, log=self.log, scheduled_day=scheduled_day), exit_code)
                    self.assertEqual(submit.call_count, int(state == "ready"))
                self.assertEqual([path.name for path in (logs / "schedule").glob("*.done")],
                                 [f"{day}.done"] if completed else [])

    def test_failed_browser_start_never_navigates_and_logs_only_safe_exit_details(self):
        defaults = (ROOT / "packaging" / "config.toml").read_text(encoding="utf-8")
        path = self.root / "config.toml"
        path.write_text(defaults.replace("launch_timeout_ms = 90000", "launch_timeout_ms = 105000"),
                        encoding="utf-8")
        cfg = load_settings(path)
        for exc, result, diagnostics in (
            (BrowserTimeout("fixture launch timed out"), "browser_launch_timeout", {}),
            (BrowserError("user data directory is already in use"), "profile_in_use", {}),
            (TargetClosedError("<process did exit: exitCode=21, signal=null>"), "profile_in_use",
             {"browser_exit_code": 21}),
            (BrowserError("<process did exit: exitCode=127, signal=null>"), "browser_launch_failed",
             {"browser_exit_code": 127}),
            (TargetClosedError("private-stderr\n[pid=100] <process did exit: exitCode=null, signal=SIGSEGV>"),
             "browser_closed_during_launch", {"browser_exit_signal": "SIGSEGV"}),
        ):
            with self.subTest(result=result):
                driver = Mock()
                launch = driver.chromium.launch_persistent_context
                launch.side_effect = exc
                with (patch.object(signin, "resolve_cloak", return_value=self.root / "fixture-cloak"),
                      patch.object(signin, "sync_playwright", return_value=nullcontext(driver)),
                      patch.object(signin, "inspect_home") as home, patch.object(signin, "restore_login") as login,
                      patch.object(signin, "claim_day") as reserve):
                    code = signin.run_once(cfg, log=self.log, scheduled_day="2026-01-01")
                    self.assertEqual(code, 1)
                    home.assert_not_called()
                    login.assert_not_called()
                    reserve.assert_not_called()
                self.assertEqual(launch.call_args.kwargs["timeout"], 105000)
                row = self.log.event.call_args.kwargs
                self.assertEqual(row["result"], result)
                self.assertEqual(row["post_count"], 0)
                self.assertEqual({k: v for k, v in row.items() if k.startswith("browser_exit_")}, diagnostics)
                self.assertNotIn("private-stderr", str(row))

    def test_home_outages_have_safe_diagnostics_without_login_or_submission(self):
        cfg = config(self.root)
        cases = [
            (503, None, "homepage_failed", None),
            (429, None, "homepage_failed", None),
            (None, BrowserError("net::ERR_NAME_NOT_RESOLVED at https://example.invalid/?secret"),
             "homepage_unreachable", "dns"),
            (None, BrowserError("net::ERR_INTERNET_DISCONNECTED"), "homepage_unreachable", "offline"),
            (None, BrowserError("net::ERR_CONNECTION_REFUSED"), "homepage_unreachable", "connection"),
            (None, BrowserError("net::ERR_TIMED_OUT"), "operation_timed_out", "timeout"),
            (None, BrowserTimeout("navigation timeout"), "operation_timed_out", "timeout"),
            (None, BrowserError("net::ERR_CERT_AUTHORITY_INVALID"), "homepage_unreachable", "tls"),
        ]
        for status, error, outcome, network in cases:
            with self.subTest(status=status, network=network):
                log = runlog.RunLog("test", path=self.root / "events.jsonl", debug=True)
                page = Mock()
                page.goto.return_value.status = status
                page.goto.side_effect = error
                with (patch.object(signin, "browser_session", return_value=nullcontext(Mock(pages=[page]))),
                      patch.object(signin, "restore_login") as login, patch.object(signin, "submit_checkin") as post,
                      patch.object(runlog, "emit_console")):
                    code = signin.run_once(cfg, log=log, scheduled_day="2026-01-01")
                    self.assertEqual(code, 1)
                    login.assert_not_called()
                    post.assert_not_called()
                    page.evaluate.assert_not_called()
                recorded = log.path.read_text(encoding="utf-8")
                row = json.loads(recorded.splitlines()[-1])
                self.assertEqual(row["result"], outcome)
                self.assertEqual(row.get("home_status"), status)
                self.assertEqual(row.get("network_error"), network)
                self.assertEqual(row["post_count"], 0)
                self.assertNotIn("secret", recorded)

    def test_login_home_and_post_login_verification_report_network_failure(self):
        cfg = config(self.root)
        page = Mock()
        page.goto.return_value.status = 468
        context = Mock(pages=[page])
        context.new_page.return_value.goto.side_effect = BrowserError("net::ERR_CONNECTION_RESET")
        with patch.object(signin, "browser_session", return_value=nullcontext(context)):
            code = signin.run_once(cfg, log=self.log, scheduled_day="2026-01-01")
        self.assertEqual(code, 1)
        self.assertEqual(self.log.event.call_args.kwargs["network_error"], "connection")
        context.new_page.return_value.close.assert_called_once()

        page.goto.side_effect = [Mock(status=200), BrowserError("net::ERR_CONNECTION_RESET")]
        with (patch.object(signin, "browser_session", return_value=nullcontext(context)),
              patch.object(signin, "session_state", return_value="signed_out"),
              patch.object(signin, "page_state", return_value="ready"),
              patch.object(signin, "restore_login", return_value={"login_result": "submitted", "login_post_count": 1})):
            cfg = config(self.root, username="fixture-user", password="fixture-password")
            code = signin.run_once(cfg, log=self.log, scheduled_day="2026-01-01")
        self.assertEqual(code, 1)
        self.assertEqual(self.log.event.call_args.kwargs["network_error"], "connection")
        self.assertEqual(self.log.event.call_args.kwargs["login_post_count"], 1)

    def test_expired_scheduled_date_does_not_reserve_or_submit_next_day(self):
        flow = signin.CheckFlow(self.log, scheduled_day="1900-01-01")
        page, cdp = Mock(), Mock()
        with patch.object(signin, "claim_day") as reserve:
            result = signin.submit_checkin(page, cdp, config(self.root), flow, {"session_state": "signed_in"})
        self.assertEqual(result["result"], "scheduled_day_expired")
        reserve.assert_not_called()
        page.locator.assert_not_called()

    def test_failed_post_can_be_rechecked_without_submitting_twice(self):
        cfg = config(self.root)
        day = datetime.now(cfg.timezone).date().isoformat()
        page = Mock()
        post = page.locator.return_value.evaluate
        post.side_effect = TimeoutError
        ready = {"result": "ready", "session_state": "signed_in", "home_status": 200, "post_count": 0}
        confirmed = {**ready, "result": "already_signed"}
        completion = scheduler.completion_file(self.root / "schedule", day)
        with (patch.object(signin, "LOG_DIR", self.root),
              patch.object(signin, "browser_session", return_value=nullcontext(Mock(pages=[page]))),
              patch.object(signin, "inspect_home", side_effect=[ready, ready, confirmed])):
            for result in ("submission_outcome_unknown", "attempt_already_reserved"):
                self.assertEqual(signin.run_once(cfg, log=self.log, scheduled_day=day), 1)
                self.assertEqual(self.log.event.call_args.kwargs["result"], result)
                self.assertFalse(completion.exists())
            self.assertEqual(signin.run_once(cfg, log=self.log, scheduled_day=day), 0)
        self.assertTrue(completion.is_file())
        self.assertTrue((self.root / "attempts" / f"{day}.lock").is_file())
        post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
