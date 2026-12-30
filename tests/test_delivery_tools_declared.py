"""The declarations follow what a Work turn must call to deliver, within the
gateway capacity, and what may run is what was declared.

The five-slot cut of the office groups left publish_document and
build_office_file undeclared in chat-escalated and project Work while the
harness told the model to call them (staging 2026-12-26). No model call here.
"""

from __future__ import annotations

import asyncio
import os
import re
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

from services.orchestrator import use_evidence
from services.orchestrator.code_tools import WorkTools
from services.orchestrator.loop import Call
from services.orchestrator.work_delivery import continuation
from services.orchestrator.work_tool_selection import (
    CORE,
    GATEWAY_CAPACITY,
    WorkToolSelection,
)

OFFICE = ("documents", "spreadsheets", "presentations")


def always(value: bool) -> Callable[[], bool]:
    """A pending-file state that does not change."""
    return lambda: value


def synthetic(selection: WorkToolSelection, *names: str) -> WorkToolSelection:
    """Declarations for tools the turn installs itself (skills, schedules)."""
    for name in names:
        selection.catalog[name] = dict(
            type="function",
            function=dict(
                name=name,
                description="Synthetic test tool.",
                parameters={"type": "object", "properties": {}},
            ),
        )
    return selection


def chat_escalated(selection: WorkToolSelection) -> WorkToolSelection:
    selection.skills_enabled = True
    return synthetic(selection, "load_skill")


def project(selection: WorkToolSelection) -> WorkToolSelection:
    selection.reopen_enabled = True
    selection.memory_enabled = True
    selection.skills_enabled = True
    selection.schedules_enabled = True
    return synthetic(selection, "load_skill", "propose_scheduled_task")


def scheduled_run(selection: WorkToolSelection) -> WorkToolSelection:
    selection.reopen_enabled = True
    selection.memory_enabled = True
    selection.skills_enabled = True
    selection.scheduled_publication = True
    return synthetic(selection, "load_skill", "publish_scheduled_file")


MODES = {"chat": chat_escalated, "project": project, "scheduled": scheduled_run}


class Environment:
    """Office engine and picture server switched on or off, the flag set."""

    def __init__(self, office: bool, pictures: bool, flag: str = "1") -> None:
        self.office, self.pictures, self.flag = office, pictures, flag
        self.stack = ExitStack()

    def __enter__(self) -> None:
        env = {"ATLAS_DELIVERY_TOOLS_DECLARED": self.flag}
        if self.office:
            env["ATLAS_DOCENGINE_URL"] = "http://docengine.invalid"
        self.stack.enter_context(patch.dict(os.environ, env))
        if not self.office:
            os.environ.pop("ATLAS_DOCENGINE_URL", None)
        self.stack.enter_context(
            patch(
                "services.orchestrator.work_pictures.enabled",
                return_value=self.pictures,
            )
        )

    def __exit__(self, *exc: object) -> None:
        self.stack.close()


class DeliveryToolsDeclared(unittest.TestCase):
    def test_every_office_group_declares_its_delivery_tools(self) -> None:
        for office in (False, True):
            for pictures in (False, True):
                for mode, prepare in MODES.items():
                    for group in OFFICE:
                        for pending in (False, True):
                            with (
                                self.subTest(
                                    office=office,
                                    pictures=pictures,
                                    mode=mode,
                                    group=group,
                                    pending=pending,
                                ),
                                Environment(office, pictures),
                            ):
                                selection = prepare(WorkToolSelection(group))
                                selection.deliverable_pending = always(pending)
                                names = selection.names
                                self.assertLessEqual(len(names), GATEWAY_CAPACITY)
                                self.assertEqual(len(names), len(set(names)))
                                self.assertEqual(names[: len(CORE)], CORE)
                                self.assertIn("publish_document", names)
                                # The script tool serves workbooks only.
                                if office and group == "spreadsheets":
                                    self.assertIn("build_office_file", names)
                                else:
                                    self.assertNotIn("build_office_file", names)
                                if mode == "scheduled":
                                    self.assertIn("publish_scheduled_file", names)
                                if pending:
                                    for tool in selection.use_names:
                                        self.assertIn(tool, names)
                                # Declared and executable coincide.
                                for tool in names:
                                    self.assertTrue(selection.allows(tool))
                                for tool in selection.groups[group]:
                                    self.assertEqual(
                                        selection.allows(tool), tool in names
                                    )

    def test_the_declarations_reach_the_gateway(self) -> None:
        from decimal import Decimal

        from agent_provider import AgentRequest

        from services.orchestrator.code_mode import CodeModel
        from services.orchestrator.model import Configuration

        profile = CodeModel(
            "http://unused",
            Configuration(
                input_eur_per_mtok=Decimal("0.5"),
                output_eur_per_mtok=Decimal("1"),
                max_tokens=2048,
            ),
        ).profile

        for office in (False, True):
            for mode, prepare in MODES.items():
                for group in (*OFFICE, "code", "files"):
                    with (
                        self.subTest(office=office, mode=mode, group=group),
                        Environment(office, False),
                    ):
                        selection = prepare(WorkToolSelection(group))
                        tools = selection.declarations()
                        AgentRequest.model_validate(
                            dict(
                                messages=[dict(role="user", content="Task")],
                                tools=tools,
                                profile=profile,
                                timeout=30.0,
                            )
                        )

    def test_the_tools_a_harness_message_names_are_declared(self) -> None:
        message = continuation(
            ".xlsx", [], "call publish_document with path report.xlsx."
        )
        for office in (False, True):
            for mode, prepare in MODES.items():
                for group in OFFICE:
                    with Environment(office, True):
                        selection = prepare(WorkToolSelection(group))
                        selection.deliverable_pending = lambda: True
                        named = {
                            word
                            for word in re.findall(r"\w+", message)
                            if word in selection.catalog
                        }
                        self.assertIn("publish_document", named)
                        for tool in named - {"switch_tool_group"}:
                            self.assertIn(tool, selection.names, (mode, group))

    def test_a_switch_announces_the_declarations_of_the_next_step(self) -> None:
        with Environment(True, False):
            selection = project(WorkToolSelection("files"))
            result = selection.switch('{"group":"spreadsheets"}')
            self.assertIn("publish_document", result["tools"])
            self.assertIn("build_office_file", result["tools"])
            selection.declarations()
            self.assertEqual(result["tools"], list(selection.names))


class Yielding(unittest.TestCase):
    """A group too large for the gateway: who yields, in which order."""

    FICTIONAL = tuple(f"helper_{letter}" for letter in "0abcdefgh")

    def crowded(self) -> WorkToolSelection:
        selection = project(WorkToolSelection("documents"))
        selection.groups["documents"] = (
            *selection.groups["documents"],
            *self.FICTIONAL,
        )
        return synthetic(selection, *self.FICTIONAL)

    def test_extras_yield_first_then_helpers_then_the_end_of_the_group(
        self,
    ) -> None:
        with Environment(True, False):
            selection = self.crowded()
            selection.deliverable_pending = lambda: True
            names = selection.names
        self.assertEqual(len(names), GATEWAY_CAPACITY)
        for extra in ("reopen_result", "project_memory", "load_skill"):
            self.assertNotIn(extra, names)
        for helper in ("compare_documents", "convert_document"):
            self.assertNotIn(helper, names)
        for kept in (
            "publish_document",
            *use_evidence.USE_TOOLS,
            "run_command",
            "read_document",
        ):
            self.assertIn(kept, names)
        # The rest of the group yields from its end.
        self.assertNotIn("helper_h", names)
        self.assertIn("helper_g", names)
        self.assertIn("helper_f", names)
        self.assertIn("helper_a", names)

    def test_a_focus_is_kept(self) -> None:
        with Environment(True, False):
            selection = self.crowded()
            selection.focus = "helper_h"
            self.assertIn("helper_h", selection.names)

    def test_a_scheduled_publication_never_yields(self) -> None:
        with Environment(True, False):
            selection = scheduled_run(WorkToolSelection("documents"))
            selection.groups["documents"] = (
                *selection.groups["documents"],
                *self.FICTIONAL,
            )
            self.assertIn("publish_scheduled_file", selection.names)

    def test_too_many_kept_tools_are_refused(self) -> None:
        with Environment(True, False):
            selection = WorkToolSelection("documents")
            selection.groups["documents"] = (
                *selection.groups["documents"],
                *(f"publish_{n}" for n in range(20)),
            )
            selection.use_names = selection.groups["documents"]
            selection.deliverable_pending = lambda: True
            with self.assertRaises(ValueError):
                selection.names

    def test_an_undeclared_group_tool_is_refused_with_the_way_to_declare_it(
        self,
    ) -> None:
        with Environment(True, False):
            selection = self.crowded()
            self.assertFalse(selection.allows("helper_h"))
            refusal = selection.refusal("helper_h")
            self.assertEqual(refusal["error"], "tool_not_selected")
            self.assertEqual(refusal["tool"], "helper_h")
            self.assertIn("publish_document", refusal["declared_tools"])
            self.assertNotIn("update_plan", refusal["declared_tools"])
            self.assertIn("focus helper_h", refusal["next_step"])
            selection.switch('{"group":"documents","focus":"helper_h"}')
            selection.declarations()
            self.assertTrue(selection.allows("helper_h"))

    def test_a_tool_of_another_group_names_the_groups_that_offer_it(self) -> None:
        with Environment(False, False):
            selection = WorkToolSelection("documents")
            refusal = selection.refusal("organize_files")
        self.assertIn("files", refusal["next_step"])
        self.assertIn("publish_document", refusal["declared_tools"])

    def test_a_tool_shown_in_the_step_runs_after_the_state_changed(self) -> None:
        with Environment(True, False):
            selection = self.crowded()
            # The use tools last: they yield first while no file is pending.
            group = selection.groups["documents"]
            selection.groups["documents"] = (
                *self.FICTIONAL,
                *(name for name in group if name not in self.FICTIONAL),
            )
            pending = [False]
            selection.deliverable_pending = lambda: pending[0]
            selection.declarations()
            shown = selection.shown
            pending[0] = True
            self.assertTrue(set(shown) - set(selection.names))
            for tool in shown:
                self.assertTrue(selection.allows(tool))


class Refused(unittest.TestCase):
    def test_an_undeclared_call_never_runs(self) -> None:
        execution = MagicMock()
        execution.check = AsyncMock()
        execution.broker.call = AsyncMock()
        workspace = MagicMock()
        tools = WorkTools(workspace, execution)
        with Environment(False, False):
            tools.selection = WorkToolSelection("documents")
            with patch.object(tools, "emit", new=AsyncMock()):
                result = asyncio.run(
                    tools.execute(Call("c", "organize_files", "{}"), 1)
                )
        self.assertEqual(result["error"], "tool_not_selected")
        self.assertIn("publish_document", str(result["declared_tools"]))
        workspace.invoke.assert_not_called()
        execution.broker.call.assert_not_awaited()


class SwitchedOff(unittest.TestCase):
    def test_the_five_slot_cut_and_the_group_bypass_return(self) -> None:
        with Environment(True, False, flag="0"):
            selection = project(WorkToolSelection("documents"))
            names = selection.names
            self.assertNotIn("publish_document", names)
            self.assertTrue(selection.allows("publish_document"))
            self.assertEqual(
                selection.refusal("organize_files"),
                {
                    "error": "tool_not_selected",
                    "group": "documents",
                    "next_step": "Use switch_tool_group to select the required tools",
                },
            )
            result = selection.switch('{"group":"files"}')
            self.assertEqual(result["tools"], [*CORE, *selection.groups["files"]])


if __name__ == "__main__":
    unittest.main()
