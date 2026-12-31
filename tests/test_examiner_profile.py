"""The examiner's judge runs on a profile of its own, reserved to the service."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import unittest
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from packages import profiles
from packages.api_content import assistant_name
from services.orchestrator import examiner_turn
from services.orchestrator.chat_schema import ChatRequest

JUDGE = "atlas-examiner"
# An instance that enables the reserved profile next to its other hidden one.
ENABLED = {
    "ATLAS_HIDDEN_PROFILES": "atlas-mistral," + JUDGE,
    "ATLAS_PROVIDER": "",
    "ATLAS_EXAMINER_PROFILE": "",
    "ATLAS_EXAMINER_SECOND_PROFILE": "",
    "ATLAS_REASONING_EFFORTS": "",
    "SCW_GENERATIVE_API_KEY": "placeholder",
    "MISTRAL_API_KEY": "placeholder",
}
# An instance that enables no hidden profile.
PLAIN = ENABLED | {"ATLAS_HIDDEN_PROFILES": ""}


@contextmanager
def instance(environment: dict[str, str]) -> Iterator[None]:
    """An instance's settings, on the routing's own models (no role's model
    replaced by the environment)."""
    with patch.dict(os.environ, environment):
        for name in (
            "EXAMINER_MODEL",
            "FAST_MODEL",
            "ESCALATION_MODEL",
            "CODE_MODEL",
            "MISTRAL_PROFILE_MODEL",
            "MINI_PROFILE_MODEL",
        ):
            os.environ.pop(name, None)
        yield


class GatewayRoleTests(unittest.TestCase):
    def policy(self) -> Any:
        from serverless import ServerlessPolicy

        return ServerlessPolicy()

    def test_the_examiner_role_reaches_its_own_model_at_low_effort(self) -> None:
        from serverless import REASONING_OUTPUT_TOKENS

        with instance(ENABLED):
            policy = self.policy()
        self.assertEqual(policy.picture_roles["examiner"], JUDGE)
        role = policy.profile_roles[JUDGE]
        model = policy.models[role]
        self.assertEqual(
            (role, policy.providers[model]), ("examiner_judge", "scaleway")
        )
        self.assertEqual(policy.efforts[model], "low")
        # The gateway adds this output room to a call that reasons at that effort.
        self.assertEqual(REASONING_OUTPUT_TOKENS[policy.efforts[model]], 2000)
        self.assertEqual(policy.config[role]["capabilities"][model]["context"], 256000)
        self.assertEqual(
            Decimal(str(policy.prices[model]["input_eur_per_mtok"])), Decimal("0.60")
        )
        self.assertEqual(
            Decimal(str(policy.prices[model]["output_eur_per_mtok"])), Decimal("1.80")
        )
        # The effort is the judge's alone: the public profiles keep theirs.
        self.assertNotEqual(policy.models["fast"], model)
        self.assertEqual(policy.efforts[policy.models["fast"]], "none")
        second = policy.profile_roles[policy.picture_roles["examiner_second"]]
        self.assertEqual(policy.efforts[policy.models[second]], "none")

    def test_the_body_sent_for_the_judge_carries_the_low_effort(self) -> None:
        import provider_settings

        with instance(ENABLED):
            policy = self.policy()
            model = policy.models["examiner_judge"]
            body = provider_settings.request_options(
                {"model": model, "messages": [], "reasoning_effort": "low"},
                provider=policy.providers[model],
                configured_effort=policy.efforts[model],
                reasoning_ceiling=None,
                reasoning_default=None,
                model=model,
            )
        self.assertEqual(body["reasoning_effort"], "low")

    def test_the_policy_loads_where_the_profile_is_not_enabled(self) -> None:
        with instance(PLAIN):
            policy = self.policy()
        self.assertNotIn(JUDGE, policy.profile_roles)
        self.assertNotIn("examiner_judge", policy.models)


class ReaderTests(unittest.TestCase):
    def test_the_examiner_role_resolves_to_the_reserved_profile(self) -> None:
        with instance(ENABLED):
            self.assertEqual(examiner_turn.declared("examiner"), JUDGE)
            self.assertEqual(examiner_turn.declared("examiner_second"), "atlas-glm")
            judge_model = examiner_turn.profile_model(JUDGE)
            assert judge_model is not None
            self.assertTrue(judge_model.startswith("deepseek-v4.1-flash"))
            self.assertEqual(
                examiner_turn.independent_profiles("atlas-mistral"),
                (JUDGE, "atlas-glm"),
            )
            self.assertEqual(
                examiner_turn.independent_profiles("atlas-glm"), (JUDGE, "atlas-qwen")
            )

    def test_a_writer_of_the_judges_family_gets_other_readers(self) -> None:
        with instance(ENABLED):
            family = examiner_turn.family
            model = examiner_turn.profile_model
            judge, second = examiner_turn.independent_profiles("atlas-deepseek")
            assert judge is not None and second is not None
            written_by = family(str(model("atlas-deepseek")))
            self.assertEqual(family(str(model(JUDGE))), written_by)
            self.assertNotEqual(family(str(model(judge))), written_by)
            self.assertNotIn(
                family(str(model(second))), (written_by, family(str(model(judge))))
            )

    def test_the_role_falls_back_to_a_public_profile_where_not_enabled(self) -> None:
        with instance(PLAIN):
            self.assertEqual(profiles.picture_profile("examiner"), "atlas-deepseek")
            self.assertEqual(
                examiner_turn.independent_profiles("atlas-glm"),
                ("atlas-deepseek", "atlas-qwen"),
            )
            # A role without a declared fallback has no profile there, as before.
            self.assertIsNone(profiles.picture_profile("picture_painter"))

    def test_no_fallback_role_can_answer_for_the_judge(self) -> None:
        import yaml

        routing = yaml.safe_load(
            (
                Path(profiles.__file__).resolve().parents[1]
                / "services/model-gateway/routing.yaml"
            ).read_text()
        )
        role = routing["hidden_roles"][routing["hidden_profiles"][JUDGE]]
        fallback = routing["serverless"][role["fallback"]]
        # The role's fallback is of the judge's own family, so a writer it must
        # not judge is excluded for both ...
        self.assertEqual(
            examiner_turn.family(role["model"]),
            examiner_turn.family(fallback["model"]),
        )


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_judge_is_asked_once_on_its_own_profile(self) -> None:
        from agent_provider import AgentRequest

        sent: list[dict[str, Any]] = []

        async def complete(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
            sent.append(payload)
            return {"text": "{}", "cost_eur": "0.001"}

        with instance(ENABLED):
            caller = examiner_turn.GatewayCaller("atlas-mistral", complete)
            messages = [{"role": "user", "content": "A ledger of the dues"}]
            await caller.complete("exam", messages, max_tokens=6000, seconds=60)
            await caller.complete("audit", messages, max_tokens=6000, seconds=60)
            for payload in sent:
                AgentRequest.model_validate(payload)
        self.assertEqual([p["profile"] for p in sent], [JUDGE, "atlas-glm"])
        # The audit answers without the reasoning of its own model.
        self.assertEqual(
            [bool(p.get("reasoning_disabled")) for p in sent], [False, True]
        )
        # ... and it never answers in the judge's place: one attempt, own model.
        self.assertTrue(all(payload["single_attempt"] for payload in sent))


class ReservedProfileTests(unittest.TestCase):
    def test_the_gateway_serves_it_and_nobody_can_choose_it(self) -> None:
        self.assertIn(JUDGE, profiles.HIDDEN_PROFILES)
        self.assertIn(JUDGE, profiles.INTERNAL_PROFILES)
        with instance(ENABLED):
            self.assertTrue(profiles.accepted_profile(JUDGE))
            self.assertFalse(profiles.selectable_profile(JUDGE))
            self.assertTrue(profiles.selectable_profile("atlas-mistral"))
            self.assertTrue(profiles.selectable_profile("atlas-qwen"))
            self.assertFalse(assistant_name(JUDGE))
            self.assertTrue(assistant_name("atlas-mistral"))
            self.assertNotIn(JUDGE, profiles.chat_ui_profiles())
            with self.assertRaises(ValueError):
                ChatRequest.model_validate(
                    {"messages": [{"role": "user", "content": "Hello"}], "model": JUDGE}
                )
            ChatRequest.model_validate(
                {
                    "messages": [{"role": "user", "content": "Hello"}],
                    "model": "atlas-mistral",
                }
            )

    def test_it_cannot_be_the_default_profile(self) -> None:
        with instance(ENABLED | {"ATLAS_DEFAULT_PROFILE": JUDGE}):
            with self.assertRaises(ValueError) as raised:
                profiles.default_profile()
        self.assertNotIn(JUDGE + ",", str(raised.exception).split("accepted here")[1])

    def test_an_api_client_naming_it_does_not_reach_the_assistant_on_it(self) -> None:
        from api_routing import select_public_model

        with instance(ENABLED):
            # The name is not an assistant profile for a client: it is read as any
            # unknown model name is, and routed as such.
            self.assertFalse(profiles.selectable_profile(JUDGE))
            self.assertNotEqual(select_public_model(JUDGE), JUDGE)


if __name__ == "__main__":
    unittest.main()
