"""Offline provider contract tests. Never call the API or require a real key."""
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from services.business_events.openai_responses import invoke


class TestOpenAIResponses(TestCase):
    def test_role_selection_suitable_and_bounded(self):
        from services.business_events import ai_specialists as ai
        event = {"facts": {"review_scope": "portfolio",
                            "review_roles": ["pricing", "engineering", "sales"]}}
        self.assertEqual(ai.select_model_roles(event, {}, ai.ROLES),
                         ["pricing", "engineering"])
        for kind, expected in [
            ("supplier", ["procurement", "operations"]),
            ("customer", ["sales", "finance"]),
            ("internal", ["pmo", "knowledge"]),
        ]:
            with self.subTest(kind=kind):
                context = {"health": "read_ok", "decisions": [], "capacity_state": "unknown",
                           "marketing_paused": True, "actions": [{"kind": kind,
                           "disposition": "actionable", "due_date": "2026-12-15"}]}
                selected = ai.select_model_roles({"source": "scheduled_management"},
                                                 context, ai.ROLES)
                self.assertEqual(selected, expected)
                self.assertNotIn("marketing", selected)

    def test_explicit_requested_role_has_a_model_route(self):
        from services.business_events import ai_specialists as ai
        for role in ai.ROLES:
            with self.subTest(role=role):
                self.assertEqual(ai.select_model_roles(
                    {"facts": {"review_roles": [role]}}, {}, ai.ROLES)[0], role)

    def test_key_required_before_client_creation(self):
        factory = Mock()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "", "ASHBEL_OPENAI_SPECIALIST_MODEL": "synthetic"}):
            with self.assertRaisesRegex(RuntimeError, "not_configured"):
                invoke("specialist_review", "system", "{}", max_tokens=360, timeout=7,
                       client_factory=factory)
        factory.assert_not_called()

    def test_strict_output_bounded_request_and_actual_usage(self):
        factory = Mock()
        client = Mock()
        factory.return_value.__enter__ = Mock(return_value=client)
        factory.return_value.__exit__ = Mock(return_value=False)
        client.responses.create.return_value = SimpleNamespace(
            status="completed", output_text='{"passed":true,"reason":"verified"}',
            model="actual-model", id="resp-synthetic",
            usage=SimpleNamespace(input_tokens=20, output_tokens=5, total_tokens=25,
                                  input_tokens_details=SimpleNamespace(cached_tokens=10)))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-key",
                                     "ASHBEL_OPENAI_QA_MODEL": "configured-qa"}):
            answer = invoke("independent_qa", "system", "{}", max_tokens=190,
                            timeout=6, client_factory=factory)
        args = client.responses.create.call_args.kwargs
        self.assertEqual(args["model"], "configured-qa")
        self.assertFalse(args["store"])
        self.assertTrue(args["text"]["format"]["strict"])
        self.assertNotIn("tools", args)
        self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
        self.assertEqual(answer.actual_model, "actual-model")
        self.assertEqual(answer.measured_usage["total_tokens"], 25)

    def test_owner_schema_reaches_openai_transport(self):
        from services.business_events import ai_specialists as ai
        from services.business_events.openai_responses import QA_SCHEMA
        with patch.dict(os.environ, {"ASHBEL_SPECIALIST_PROVIDER": "openai"}), \
                patch("services.business_events.openai_responses.invoke", return_value="{}") as transport:
            ai._invoke_model("independent_qa", "system", "{}", structured=True, draft_review=True)
            schema = transport.call_args.kwargs["output_schema"]
            self.assertEqual(set(schema["required"]), set(QA_SCHEMA["required"]) | {"ceo_passed", "ceo_reason"})
            self.assertFalse(schema["additionalProperties"])
            ai._invoke_model("specialist_review", "system", "{}", structured=True)
            self.assertEqual(transport.call_args.kwargs["output_schema"], ai.OWNER_SPECIALIST_SCHEMA)
            self.assertIn("evidence_index", ai.OWNER_SPECIALIST_SCHEMA["required"])

    def test_explicit_schema_is_not_replaced_by_default(self):
        factory = Mock()
        client = Mock()
        factory.return_value.__enter__ = Mock(return_value=client)
        factory.return_value.__exit__ = Mock(return_value=False)
        client.responses.create.return_value = SimpleNamespace(
            status="completed", output_text="{}", model="synthetic", id="test", usage=None)
        from services.business_events.ai_specialists import OWNER_SPECIALIST_SCHEMA
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic",
                                    "ASHBEL_OPENAI_SPECIALIST_MODEL": "synthetic"}):
            invoke("specialist_review", "system", "{}", max_tokens=100, timeout=5,
                   client_factory=factory, output_schema=OWNER_SPECIALIST_SCHEMA)
        self.assertEqual(client.responses.create.call_args.kwargs["text"]["format"]["schema"],
                         OWNER_SPECIALIST_SCHEMA)

    def test_background_provider_disabled_by_default(self):
        from services.business_events import ai_specialists as ai
        with patch.dict(os.environ, {"ASHBEL_AI_SPECIALISTS_ENABLED": "true",
                                     "ASHBEL_MANAGEMENT_AI_ENABLED": "false"}), \
                patch.object(ai, "_traced") as run:
            result = ai.run_for_owner_review({"source": "scheduled_management",
                "event_type": "source.snapshot"}, {}, ["sales"], "trace")
        self.assertEqual(result["reason"], "management_ai_disabled")
        run.assert_not_called()

    def test_partial_specialist_result_is_not_full_qa(self):
        from services.business_events import ai_specialists as ai
        event = {"event_type": "source.snapshot", "source_ref": "ashbelos:owner-console",
                 "facts": {"review_scope": "deal"}}
        context = {"health": "read_ok", "snapshot_sha256": "synthetic",
                   "governing_spec": {"health": "read_ok", "revision": "1"},
                   "actions": [{"subject": "synthetic", "status": "open", "action": "review",
                                "disposition": "actionable", "evidence": {"range": "A2:H2"}}]}
        def specialist(role, *args):
            return {"status": "completed_advice_only" if role == "sales" else "failed"}
        with patch.dict(os.environ, {"ASHBEL_AI_SPECIALISTS_ENABLED": "true"}), \
                patch.object(ai, "_traced", side_effect=specialist), \
                patch.object(ai, "_traced_qa", return_value={"passed": True}):
            result = ai.run_for_owner_review(event, context, ["sales", "finance"], "trace")
        self.assertEqual(result["status"], "unverified")

    def test_rules_excerpt_bounded_and_prioritizes_permission(self):
        from services.business_events import ai_specialists as ai
        excerpt = ai._rules_excerpt("1. מבוא\n" + "א" * 6000 +
                                   "\n9. הרשאות וסיכונים\nאין פנייה ללא אישור")
        self.assertIn("אין פנייה ללא אישור", excerpt)
        self.assertLessEqual(len(excerpt), 4000)


if __name__ == "__main__":
    import unittest
    unittest.main()
