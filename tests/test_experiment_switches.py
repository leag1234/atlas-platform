"""Request-scoped harness switches for measurement accounts."""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from services.orchestrator import experiments


class ExperimentSwitchTests(unittest.TestCase):
    def test_measurement_override_applies_only_to_its_request(self) -> None:
        with patch.dict(
            os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid"}
        ):
            applied = experiments.bind(
                "ATLAS_API_HARNESS=off", ("measure@example.invalid",)
            )
            self.assertEqual(applied, ("ATLAS_API_HARNESS=off",))
            self.assertEqual(experiments.switch("ATLAS_API_HARNESS", "on"), "off")
            experiments.reset()
        self.assertEqual(experiments.switch("ATLAS_API_HARNESS", "on"), "on")

    def test_normal_account_header_is_ignored(self) -> None:
        with patch.dict(
            os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid"}
        ):
            applied = experiments.bind(
                "ATLAS_API_HARNESS=off", ("person@example.invalid",)
            )
            experiments.reset()
        self.assertEqual(applied, ())
        self.assertEqual(experiments.switch("ATLAS_API_HARNESS", "on"), "on")

    def test_concurrent_requests_keep_their_own_values(self) -> None:
        async def scenario() -> tuple[str, str]:
            with patch.dict(
                os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid"}
            ):

                async def first() -> str:
                    experiments.bind(
                        "ATLAS_API_HARNESS=off", ("measure@example.invalid",)
                    )
                    await asyncio.sleep(0)
                    value = experiments.switch("ATLAS_API_HARNESS", "on")
                    experiments.reset()
                    return value

                async def second() -> str:
                    experiments.bind(
                        "ATLAS_API_HARNESS=on", ("measure@example.invalid",)
                    )
                    await asyncio.sleep(0)
                    value = experiments.switch("ATLAS_API_HARNESS", "off")
                    experiments.reset()
                    return value

                first_result, second_result = await asyncio.gather(first(), second())
                return first_result, second_result

        self.assertEqual(asyncio.run(scenario()), ("off", "on"))

    def test_applied_header_lists_only_known_overrides(self) -> None:
        with patch.dict(os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "measure-"}):
            applied = experiments.bind(
                "ATLAS_API_HARNESS=off,ATLAS_UNKNOWN=on", ("measure-one",)
            )
            experiments.reset()
        self.assertEqual(applied, ("ATLAS_API_HARNESS=off",))

    def test_without_header_switches_read_environment_values(self) -> None:
        for name, default, expected in (
            ("ATLAS_SECOND_READING", "off", "off"),
            ("ATLAS_ACTION_CLAIMS", "on", "on"),
            ("ATLAS_INVISIBLE_REVIEW", "off", "off"),
            ("ATLAS_LOCATION_RECHECK", "off", "off"),
            ("ATLAS_ROUTED_RESEARCH", "off", "off"),
            ("ATLAS_API_HARNESS", "off", "off"),
            ("ATLAS_FILE_ANSWER_SUBSTANCE", "on", "on"),
        ):
            with self.subTest(name):
                self.assertEqual(experiments.switch(name, default), expected)

    def test_check_layers_without_header_preserve_environment_values(self) -> None:
        cases = (
            ("ATLAS_GROUNDING", "off", "off"),
            ("ATLAS_UNSOURCED_DETAILS", "revise", "revise"),
            ("ATLAS_EXPECTATIONS", "0", "0"),
            ("ATLAS_ANSWER_CONSTRAINTS", "full", "full"),
            ("ATLAS_CONSTRAINTS_BEFORE", "on", "on"),
            ("ATLAS_SOURCE_FAITHFULNESS", "log", "log"),
            ("ATLAS_ENTITY_CONTEXT", "on", "on"),
        )
        for name, env_value, expected in cases:
            with self.subTest(name=name):
                with patch.dict(os.environ, {name: env_value}):
                    self.assertEqual(
                        experiments.layer_switch(name, env_value, "off"), expected
                    )

    def test_check_layers_off_only_for_measurement_accounts(self) -> None:
        cases = (
            ("ATLAS_GROUNDING", "on", "off"),
            ("ATLAS_UNSOURCED_DETAILS", "revise", "off"),
            ("ATLAS_EXPECTATIONS", "1", "0"),
            ("ATLAS_ANSWER_CONSTRAINTS", "full", "off"),
            ("ATLAS_CONSTRAINTS_BEFORE", "on", "off"),
            ("ATLAS_SOURCE_FAITHFULNESS", "on", "off"),
            ("ATLAS_ENTITY_CONTEXT", "on", "off"),
        )
        for name, env_value, off_value in cases:
            with self.subTest(name=name):
                environment_value = os.environ.get(name, env_value)
                experiments.reset()
                with patch.dict(
                    os.environ,
                    {
                        "ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid",
                        name: env_value,
                    },
                ):
                    experiments.bind(f"{name}=off", ("measure@example.invalid",))
                    self.assertEqual(
                        experiments.layer_switch(name, env_value, off_value), off_value
                    )
                    experiments.reset()

                experiments.reset()
                experiments.bind(f"{name}=off", ("person@example.invalid",))
                self.assertEqual(
                    experiments.layer_switch(name, env_value, off_value),
                    environment_value,
                )
                experiments.reset()

    def test_check_layers_on_never_enable_an_off_layer(self) -> None:
        cases = (
            ("ATLAS_GROUNDING", "off", "off"),
            ("ATLAS_UNSOURCED_DETAILS", "off", "off"),
            ("ATLAS_EXPECTATIONS", "0", "0"),
            ("ATLAS_ANSWER_CONSTRAINTS", "off", "off"),
            ("ATLAS_CONSTRAINTS_BEFORE", "off", "off"),
            ("ATLAS_SOURCE_FAITHFULNESS", "off", "off"),
            ("ATLAS_ENTITY_CONTEXT", "off", "off"),
        )
        for name, env_value, off_value in cases:
            with self.subTest(name=name):
                with patch.dict(
                    os.environ,
                    {
                        "ATLAS_EXPERIMENT_ACCOUNTS": "measure@example.invalid",
                        name: env_value,
                    },
                ):
                    experiments.bind(f"{name}=on", ("measure@example.invalid",))
                    self.assertEqual(
                        experiments.layer_switch(name, env_value, off_value), env_value
                    )
                    experiments.reset()


if __name__ == "__main__":
    unittest.main()


class MeasurementAccountPrefixTests(unittest.TestCase):
    def test_a_prefix_entry_matches_the_full_account_address(self) -> None:
        from unittest.mock import patch

        from services.orchestrator import experiments

        with patch.dict(os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "replay-fixture"}):
            self.assertTrue(
                experiments._measurement_account(("replay-fixture@example.test",))
            )
            self.assertFalse(
                experiments._measurement_account(("someone@example.test",))
            )

    def test_degraded_answers_can_be_switched_per_request(self) -> None:
        from unittest.mock import patch

        from services.orchestrator import experiments
        from services.orchestrator.degraded_answers import degraded_answers_enabled

        with patch.dict(os.environ, {"ATLAS_EXPERIMENT_ACCOUNTS": "replay-fixture"}):
            experiments.bind(
                "ATLAS_DEGRADED_ANSWERS=off", ("replay-fixture@example.test",)
            )
            try:
                self.assertFalse(degraded_answers_enabled())
            finally:
                experiments.reset()
            self.assertTrue(degraded_answers_enabled())
