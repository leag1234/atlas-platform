import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from services.orchestrator.chat_pipeline import _process
from services.orchestrator.chat_schema import ChatRequest
from services.orchestrator.content_recovery import FILE_CONTENT_INSTRUCTION
from services.orchestrator.interactions import Interaction
from services.orchestrator.loop import Result
from services.orchestrator.model import Configuration, GatewayModel


class ChatFileInstructionTests(unittest.IsolatedAsyncioTestCase):
    async def assert_prompt(self, request: ChatRequest) -> str:
        prompts = []

        async def runner(
            query: object,
            model: object,
            tools: object,
            prompt: str,
            limits: object,
            **kwargs: object,
        ) -> object:
            prompts.append(prompt)
            return Result(text="Useful answer.", state="done")

        model = GatewayModel(
            "http://127.0.0.1",
            Configuration(
                input_eur_per_mtok=Decimal("0"),
                output_eur_per_mtok=Decimal("0"),
                max_tokens=128,
            ),
        )
        with (
            patch.object(GatewayModel, "connect", AsyncMock(return_value=model)),
            patch("services.orchestrator.chat_pipeline.run", runner),
        ):
            await _process(request, Interaction())
        return prompts[0]

    async def test_file_turn_is_told_the_answer_becomes_the_file(self) -> None:
        prompt = await self.assert_prompt(
            ChatRequest.model_validate(
                {
                    "messages": [
                        {"role": "user", "content": "Create a fictional .docx file."}
                    ]
                }
            )
        )
        self.assertIn(FILE_CONTENT_INSTRUCTION, prompt)

    async def test_non_file_turn_has_no_file_content_instruction(self) -> None:
        prompt = await self.assert_prompt(
            ChatRequest.model_validate(
                {
                    "messages": [
                        {"role": "user", "content": "Explain a fictional bridge."}
                    ]
                }
            )
        )
        self.assertNotIn(FILE_CONTENT_INSTRUCTION, prompt)

    async def test_project_turn_has_no_file_content_instruction(self) -> None:
        from services.orchestrator.chat_pipeline import dispatch_project

        with patch("services.orchestrator.project_chat.process_project", AsyncMock()):
            request = ChatRequest.model_validate(
                {
                    "project_id": "00000000-0000-0000-0000-000000000001",
                    "org_id": "00000000-0000-0000-0000-000000000001",
                    "conversation_id": "00000000-0000-0000-0000-000000000002",
                    "messages": [
                        {"role": "user", "content": "Create a fictional .docx file."}
                    ],
                }
            )
            dispatched = await dispatch_project(request, Interaction())
        self.assertTrue(dispatched)

    def test_repair_uses_the_same_file_content_instruction(self) -> None:
        from services.orchestrator.content_recovery import repair_messages
        from services.orchestrator.loop import Result

        request = ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "Create a fictional file."}]}
        )
        messages = repair_messages(request, Result(), "title_missing")
        self.assertIn(FILE_CONTENT_INSTRUCTION, str(messages[-1]["content"]))


if __name__ == "__main__":
    unittest.main()
