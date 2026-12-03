import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import event_research as research
import configure_event_cron as installer


class EventResearchTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "task.json"
        self.patch = patch.object(research, "state_path", return_value=self.path)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.task = dict(status="research_required", research_id=str(uuid4()), session_id=str(uuid4()),
                         expires_at=(datetime.now(timezone.utc)+timedelta(minutes=4)).isoformat(),
                         localities=["Auckland"], local_day="2026-12-01", evidence={},
                         search_calls=0, extract_calls=0, searched_localities=[], errors=0)
        research.save(self.task)
        self.backend = patch.object(research, "backend", side_effect=lambda sid, action="", payload=None:
                                    {"status": "ready" if action == "/complete" else "research_required"})
        self.call = self.backend.start()
        self.addCleanup(self.backend.stop)

    def args(self, **kwargs):
        return {"research_id": self.task["research_id"], **kwargs}

    def search(self):
        response = {"success": True, "data": {"web": [
            {"title": "Original title", "url": "https://organiser.example/event", "description": "Evidence"},
            {"title": "Unsafe", "url": "javascript:alert(1)", "description": "Bad"},
        ]}}
        with patch.object(research, "native_search", return_value=response) as search:
            result = research.operate("search_event_sources", self.args(locality_index=0, category="events"))
        return result, search

    def test_publishing_uses_captured_evidence_not_model_prose(self):
        result, search = self.search()
        self.assertEqual(len(result["sources"]), 1)
        source_id = result["sources"][0]["source_id"]
        result = research.operate("publish_event_sources", self.args(
            source_ids=[source_id], title="Invented", sources=[{"url": "https://invented.example"}]))
        self.assertEqual(result, {"status": "ready"})
        payload = self.call.call_args.args[2]
        self.assertEqual(payload["sources"], [{"title": "Original title", "url": "https://organiser.example/event",
                                             "excerpt": "Evidence", "locality": "Auckland"}])
        self.assertEqual(search.call_args.args[0], "Top events in Auckland on 2026-12-01 official event dates")
        self.assertEqual(research.operate("publish_event_sources", self.args(source_ids=[source_id])),
                         {"status": "no_active_research"})

    def test_budget_survives_reloading_journal_and_failure_is_not_empty_success(self):
        with patch.object(research, "native_search", return_value={"success": False, "error": "secret"}) as search:
            for _ in range(3):
                self.assertEqual(research.operate("search_event_sources", self.args()), {"status": "provider_failed"})
            self.assertEqual(research.operate("search_event_sources", self.args()), {"status": "search_limit"})
        self.assertEqual(search.call_count, 3)
        self.assertNotIn("secret", self.path.read_text())
        self.assertEqual(research.operate("publish_event_sources", self.args(source_ids=[])),
                         {"status": "search_all_localities_first"})

    def test_unknown_source_and_task_cannot_trigger_network_or_publish(self):
        with patch.object(research, "native_extract") as extract:
            self.assertEqual(research.operate("inspect_event_source", self.args(source_id="invented")),
                             {"status": "unknown_source"})
            extract.assert_not_called()
        self.assertEqual(research.operate("publish_event_sources", self.args(source_ids=["invented"])),
                         {"status": "invalid_selection"})
        self.assertEqual(research.operate("search_event_sources", {"research_id": str(uuid4())}),
                         {"status": "no_active_research"})

    def test_live_consent_check_precedes_every_provider_call(self):
        self.call.side_effect = None
        self.call.return_value = {"status": "context_changed"}
        with patch.object(research, "native_search") as search:
            self.assertEqual(research.operate("search_event_sources", self.args()), {"status": "context_changed"})
            search.assert_not_called()

    def test_extraction_is_bounded_and_does_not_rewrite_source_evidence(self):
        result, _ = self.search()
        source_id = result["sources"][0]["source_id"]
        response = {"results": [{"url": "https://organiser.example/event", "content": "x"*9000}]}
        with patch.object(research, "native_extract", return_value=response):
            for _ in range(3):
                page = research.operate("inspect_event_source", self.args(source_id=source_id))
                self.assertEqual(len(page["content"]), 7000)
                self.assertTrue(page["content_may_be_truncated"])
            self.assertEqual(research.operate("inspect_event_source", self.args(source_id=source_id)),
                             {"status": "extract_limit"})
        self.assertEqual(json.loads(self.path.read_text())["evidence"][source_id]["excerpt"], "Evidence")

    def test_preflight_resumes_claim_without_reclaiming_or_searching(self):
        with patch.object(research, "recent_sessions") as sessions:
            result = research.preflight()
        self.assertTrue(result["wakeAgent"])
        self.assertNotIn("session_id", result)
        sessions.assert_not_called()
        self.call.assert_called_once_with(self.task["session_id"], "/check",
                                          {"research_id": self.task["research_id"]})

    def test_empty_preflight_does_not_wake_model(self):
        self.task["status"] = "ready"
        research.save(self.task)
        with patch.object(research, "recent_sessions", return_value=[]):
            self.assertEqual(research.preflight(), {"wakeAgent": False, "status": "nothing_due"})

    def test_journal_lock_excludes_competing_worker_and_releases_on_exception(self):
        with research.journal():
            with self.assertRaises(OSError):
                with research.journal():
                    pass
        with research.journal() as state:
            self.assertEqual(state["research_id"], self.task["research_id"])

    def test_live_room_cannot_use_host_research_tools(self):
        import asyncio
        context = Mock()
        research.register_tools(context)
        handlers = [call.kwargs["handler"] for call in context.register_tool.call_args_list]
        self.assertEqual(len(handlers), 4)
        with patch("gateway.session_context.get_session_env", return_value="livekit"), \
                patch.object(research, "operate") as operation:
            for handler in handlers:
                self.assertEqual(json.loads(asyncio.run(handler(self.args()))),
                                 {"status": "scheduled_research_only"})
            operation.assert_not_called()

    def test_installer_is_idempotent_paused_and_local_only(self):
        class Jobs:
            records = []
            def list_jobs(self, **kwargs): return self.records
            def create_job(self, **kwargs):
                self.records.append({"id": "test", **kwargs})
                return self.records[-1]
            def update_job(self, job_id, updates):
                self.records[0].update(updates)
                return self.records[0]
        jobs = Jobs()
        home = Path(self.directory.name)
        installer.install(home, jobs=jobs)
        installer.install(home, jobs=jobs)
        self.assertEqual(len(jobs.records), 1)
        self.assertFalse(jobs.records[0]["enabled"])
        self.assertEqual(jobs.records[0]["deliver"], "local")
        self.assertEqual(jobs.records[0]["enabled_toolsets"], ["mira-event-research"])
        script = (home/"scripts"/installer.SCRIPT_NAME).read_text()
        self.assertIn("importlib.import_module", script)
        self.assertNotIn("sys.path.insert", script)


class NativeExtractionCompatibilityTests(TestCase):
    def test_installed_extractor_signature_accepts_bounded_raw_request(self):
        import inspect
        from tools.web_tools import web_extract_tool
        expected = {}
        parameters = inspect.signature(web_extract_tool).parameters
        if "use_llm_processing" in parameters:
            expected["use_llm_processing"] = False
        if "char_limit" in parameters:
            expected["char_limit"] = 7000
        with patch("tools.web_tools.web_extract_tool", autospec=True,
                   return_value='{"results": []}') as extract:
            self.assertEqual(research.native_extract("https://example.com/events"), {"results": []})
        extract.assert_awaited_once_with(["https://example.com/events"], **expected)

    def test_legacy_extractor_never_enables_model_processing(self):
        async def legacy(urls, use_llm_processing=True):
            self.assertFalse(use_llm_processing)
            return '{"results": []}'
        with patch("tools.web_tools.web_extract_tool", legacy):
            self.assertEqual(research.native_extract("https://example.com/events"), {"results": []})
