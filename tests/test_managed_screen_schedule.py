"""Managed desktop sharing caps all automatic capture triggers together."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from companion_v2.execution.models import stamp
from companion_v2.execution.service import Outcome
from companion_v2.foundation.refs import ScopeKind
from companion_v2.proactive.preferences import ContactPreferences
from companion_v2.proactive.screen_events import ScreenContactEvents
from companion_v2.screen.interpretation import interpretation_task_id
from companion_v2.screen.peek import ScreenPeekService
from companion_v2.screen.share import MANAGED_PEEK_PREFIX


class ManagedScreenScheduleTests(unittest.TestCase):
    def setUp(self):
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        self.addCleanup(database.close)
        database.executescript("""
            CREATE TABLE execution_tasks (task_id TEXT PRIMARY KEY, origin_key TEXT, kind TEXT,
                                          created_at TEXT, updated_at TEXT, state TEXT, record_json TEXT);
            CREATE TABLE proactive_contacts (origin_key TEXT, contact_id TEXT, task_id TEXT,
                                             record_json TEXT, created_at TEXT);
            CREATE TABLE background_deliveries (task_id TEXT, state TEXT, delivered_at TEXT);
        """)
        self.database = database
        self.events = ScreenContactEvents.__new__(ScreenContactEvents)
        self.events.runtime = NS(read_one=lambda query, args: database.execute(query, args).fetchone())
        self.events._share_probes = {}
        self.events._user_spoke_after = Mock(return_value=False)
        self.context = NS(key="private-owner", actor=NS(subject=object()),
                          scope=NS(kind=ScopeKind.PRIVATE, key="owner-window"))
        self.started = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
        self.share = NS(session_id="a" * 32, started_at=self.started)
        self.share_state = Mock(return_value=(True, self.share))
        self.values = {"automatic_enabled": True, "enabled": True, "screen.enabled": True,
                       "pause_until": "", "screen.pause_until": "", "quiet_enabled": False,
                       "quiet_timezone": "Asia/Singapore", "quiet_start": "00:00", "quiet_end": "08:30",
                       "screen_glance_enabled": True, "screen_glance_goodnight_enabled": False,
                       "screen_glance_followup_enabled": False, "screen_glance_followup_after_minutes": 45}
        core = patch("companion_v2.proactive.screen_events.is_core", return_value=True)
        core.start()
        self.addCleanup(core.stop)

    def due(self, at):
        return self.events.peek_due(self.context, ContactPreferences(None, self.values, at), at,
                                    share_state=self.share_state)

    def record(self, task_id, created_at, updated_at=None, *, kind="screen.peek", state="succeeded", effect="committed"):
        self.database.execute("INSERT INTO execution_tasks VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (task_id, self.context.key, kind, stamp(created_at), stamp(updated_at or created_at),
                               state, json.dumps({"effect": effect})))

    def test_warmup_quiet_hours_and_closed_share_prevent_automatic_capture(self):
        now = self.started + timedelta(minutes=30)
        self.assertIsNone(self.due(now - timedelta(microseconds=1)))
        first = self.due(now)
        self.assertEqual(first["purpose"], "share_timer")
        self.assertTrue(first["task_id"].startswith(MANAGED_PEEK_PREFIX + self.share.session_id + ":"))
        self.assertEqual(first, self.due(now + timedelta(minutes=1)))

        self.share_state.return_value = (True, None)
        self.assertIsNone(self.due(now + timedelta(minutes=2)))
        self.share_state.reset_mock()
        self.values.update(quiet_enabled=True, quiet_start="15:00", quiet_end="16:00")
        self.assertIsNone(self.due(now))
        self.share_state.assert_not_called()

    def test_managed_scheduler_throttles_online_and_offline_health_probes(self):
        at = self.started + timedelta(minutes=30)
        self.assertEqual(self.due(at)["purpose"], "share_timer")
        self.share_state.return_value = (True, None)
        self.due(at + timedelta(seconds=29))
        self.assertEqual(self.share_state.call_count, 1)
        self.assertIsNone(self.due(at + timedelta(seconds=30)))
        self.assertIsNone(self.due(at + timedelta(seconds=59)))
        self.assertEqual(self.share_state.call_count, 2)
        self.share_state.return_value = (True, self.share)
        self.assertEqual(self.due(at + timedelta(seconds=60))["purpose"], "share_timer")
        self.assertEqual(self.share_state.call_count, 3)

    def test_timed_observations_continue_but_share_the_daily_limit_across_reopens(self):
        first_at = self.started + timedelta(minutes=30)
        first = self.due(first_at)
        finished = first_at + timedelta(minutes=1)
        self.record(first["task_id"], first_at, finished)
        self.assertIsNone(self.due(finished + timedelta(minutes=89)))

        second_at = finished + timedelta(minutes=90)
        second = self.due(second_at)
        self.assertEqual(second["purpose"], "share_timer")
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.record(second["task_id"], second_at)

        self.share.session_id = "b" * 32
        self.share.started_at = second_at + timedelta(hours=1)
        self.assertIsNone(self.due(second_at + timedelta(hours=2)))
        next_day = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
        self.assertTrue(self.due(next_day)["task_id"].startswith(MANAGED_PEEK_PREFIX + "b" * 32 + ":"))

    def test_local_midnight_keeps_cooldown_and_ignores_nonmanaged_captures(self):
        midnight = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
        self.record(MANAGED_PEEK_PREFIX + "a" * 32 + ":previous", midnight - timedelta(minutes=45))
        self.assertIsNone(self.due(midnight))
        ready = midnight + timedelta(minutes=45)
        self.record("screen-peek-diagnostic:manual", ready)
        self.record(MANAGED_PEEK_PREFIX + "a" * 32 + ":diagnostic:managed-manual", ready)
        self.record("manual-capture", ready, kind="screen.capture")
        self.assertEqual(self.due(ready)["purpose"], "share_timer")

    def test_followup_from_same_share_uses_the_same_quota_as_timer(self):
        self.values["screen_glance_followup_enabled"] = True
        self.database.execute("INSERT INTO proactive_contacts VALUES (?, 'hello', 'ordinary', '{\"purpose\":\"chat\"}', ?)",
                              (self.context.key, stamp(self.started)))
        self.database.execute("INSERT INTO background_deliveries VALUES ('ordinary', 'delivered', ?)",
                              (stamp(self.started + timedelta(minutes=1)),))
        at = self.started + timedelta(minutes=46)
        followup = self.due(at)
        self.assertEqual(followup["purpose"], "followup")
        self.record(followup["task_id"], at)
        self.assertIsNone(self.due(at + timedelta(minutes=89)))
        timer_at = at + timedelta(minutes=90)
        timer = self.due(timer_at)
        self.assertEqual(timer["purpose"], "share_timer")
        self.record(timer["task_id"], timer_at)
        self.assertIsNone(self.due(timer_at + timedelta(minutes=90)))

    def test_goodnight_cannot_trigger_for_a_message_from_before_the_share(self):
        self.values.update(screen_glance_goodnight_enabled=True, screen_glance_goodnight_delay_minutes=10)
        self.events.contacts = NS(history=None)
        delivered = {"part_id": "goodnight", "text": "晚安", "delivered_at": stamp(self.started - timedelta(minutes=1))}
        self.events.runtime.read_all = lambda query, args: [delivered]
        at = self.started + timedelta(minutes=30)
        self.assertEqual(self.due(at)["purpose"], "share_timer")
        delivered["delivered_at"] = stamp(self.started + timedelta(minutes=1))
        self.assertEqual(self.due(at)["purpose"], "goodnight")

    def test_confirmed_refusal_never_repeats_in_slot_and_does_not_spend_quota(self):
        at = self.started + timedelta(minutes=30)
        declined = self.due(at)
        self.record(declined["task_id"], at, state="failed", effect="not_committed")
        self.assertIsNone(self.due(at + timedelta(minutes=1)))
        possible_at = at + timedelta(minutes=90)
        possible = self.due(possible_at)
        self.record(possible["task_id"], possible_at, state="uncertain", effect="unknown")
        self.assertIsNone(self.due(possible_at + timedelta(minutes=89)))
        second_at = possible_at + timedelta(minutes=90)
        second = self.due(second_at)
        self.record(second["task_id"], second_at, state="created", effect="none")
        self.assertIsNone(self.due(second_at + timedelta(minutes=90)))

    def test_unmanaged_provider_retains_event_only_scheduler(self):
        self.share_state.return_value = (False, None)
        self.assertIsNone(self.due(self.started + timedelta(hours=6)))

    def test_managed_diagnostic_capture_is_excluded_from_natural_contacts(self):
        at = self.started + timedelta(minutes=30)
        self.values.update(screen_glance_daily_limit=2, screen_glance_cooldown_minutes=90)
        scope = self.context.scope
        scope.installation_id, scope.platform, scope.native_scope_id = "install", "onebot", "owner"
        reference = NS(source=NS(expires_at=at + timedelta(minutes=5)))
        self.events.screens = NS(published_reference=Mock(return_value=Outcome.success(reference)))
        self.events.contacts = NS(task_id=lambda context, opportunity: "ordinary-" + opportunity.opportunity_id)
        self.events._material = Mock()
        self.events._project = Mock(return_value="candidate")
        self.events.runtime.read_all = Mock(return_value=[
            {"feedback_id": "managed", "capture_id": "capture-test", "created_at": stamp(at)},
            {"feedback_id": "legacy", "capture_id": "capture-legacy", "created_at": stamp(at)},
        ])
        for task_id, capture in ((MANAGED_PEEK_PREFIX + "a" * 32 + ":diagnostic:test", "capture-test"),
                                 ("screen-peek-diagnostic:legacy", "capture-legacy")):
            self.record(task_id, at)
            result = interpretation_task_id(self.context, capture, "glance")
            self.database.execute("UPDATE execution_tasks SET record_json=? WHERE task_id=?",
                                  (json.dumps({"effect": "committed", "result_ref": result}), task_id))

        preferences = ContactPreferences(None, self.values, at)
        self.assertEqual(self.events.select(self.context, preferences, at), "candidate")
        self.events._project.assert_called_once_with(self.context, "legacy", "capture-legacy", at)


class ManagedScreenPeekTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.peek = ScreenPeekService(None)
        self.peek._settings = Mock(return_value={"interpretation_enabled": True})
        self.context = NS(key="private-owner")
        self.task = NS(task_id=MANAGED_PEEK_PREFIX + "a" * 32 + ":timer", context=self.context)
        self.peek.pending[self.task.task_id] = {"context": self.context, "decision": {"purpose": "share_timer"},
                                                "role_instruction": ""}
        self.at = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
        self.peek.tasks = NS(now=lambda: self.at)

    def test_queued_peek_still_obeys_quiet_hours_at_execution(self):
        values = {"automatic_enabled": True, "enabled": True, "screen.enabled": True,
                  "pause_until": "", "screen.pause_until": "", "quiet_enabled": True,
                  "quiet_timezone": "Asia/Singapore", "quiet_start": "00:00", "quiet_end": "08:30",
                  "screen_glance_enabled": True}
        self.peek.app = NS(proactive=NS(preferences=NS(read=lambda context, observed_at:
            Outcome.success(ContactPreferences(None, values, observed_at)))))
        self.assertTrue(self.peek.validate(self.task, self.at - timedelta(seconds=1)).is_success)
        self.assertEqual(self.peek.validate(self.task, self.at).failure.code, "proactive_quiet_hours")

    async def test_native_known_rejection_stays_a_known_no_capture(self):
        route = NS(check_model_route=Mock(), submit=Mock())
        self.peek.app = NS(screen_interpretation=route)
        self.peek._dispatch = AsyncMock(return_value=(None, NS(receipt_ref="no-capture", operation_id="operation")))
        result = await self.peek.generate(NS(task=self.task))
        self.assertEqual((result.status, result.effect, result.receipt_ref), ("failed", "not_committed", "no-capture"))
        route.submit.assert_not_called()
