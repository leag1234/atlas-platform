"""Work verification comes from command results, never from model narration."""

import ast
from dataclasses import dataclass, field
import re
import shlex
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class VerificationStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["passed", "failed", "not_run"] = "not_run"
    command: str | None = None
    exit_code: int | None = None
    reason: str = "No test command recorded in this turn"


# "python3 - <<'EOF'": the command line up to its heredoc delimiter.
_HEREDOC_HEADER = re.compile(
    r"([^\n<>]*\bpython(?:3)?(?:\.\d+)?)(?:\s+-)?\s*<<\s*"
    r"(['\"]?)([A-Za-z_][A-Za-z_0-9]*)\2"
)
_SPACES = re.compile(r"\s*")


def heredoc(command: str) -> tuple[str, str, str, str] | None:
    """Groups of the former full match of a one-heredoc Python command.

    Same result as fullmatch of header, spaces, newline, source (lazy) and the
    delimiter line, read in one pass: the source ends where the command ends
    with its delimiter line, and starts after the last newline of the spaces
    that follow the header. The single expression retried every split of those
    spaces with a lazy scan of the source: quadratic (a 50 000-character
    heredoc took about 30 seconds).
    """
    header = _HEREDOC_HEADER.match(command)
    if header is None:
        return None
    delimiter = header[3]
    for closing in ("\n" + delimiter + "\n", "\n" + delimiter):
        if command.endswith(closing):
            end = len(command) - len(closing)
            break
    else:
        return None
    spaces = _SPACES.match(command, header.end())
    stop = min(spaces.end() if spaces else header.end(), end)
    newline = command.rfind("\n", header.end(), stop)
    if newline < 0:
        return None
    return header[1], header[2], delimiter, command[newline + 1 : end]


def inline_command(command: str) -> str:
    """Normalize a single terminal Python heredoc, never its output or prose."""
    command = command.strip()
    groups = heredoc(command)
    if groups is None:
        return command
    prefix, quoted, _, source = groups
    # Unquoted heredocs undergo shell expansion, so the parsed source may differ.
    if not quoted and any(char in source for char in "$`\\"):
        return command
    return prefix + " -c " + shlex.quote(source)


def shell_parts(command: str) -> list[list[str]]:
    try:
        lexer = shlex.shlex(
            inline_command(command), posix=True, punctuation_chars=";&|()\n"
        )
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        parts: list[list[str]] = [[]]
        for token in lexer:
            if token and all(char in ";&|()\n" for char in token):
                parts.append([])
            else:
                parts[-1].append(token)
        return [part for part in parts if part]
    except ValueError:
        return []


def inline_assertions(source: str) -> bool:
    """Require an unconditional assertion, not a string or uncalled test body.

    This recognizes local checks, not independent correctness. Reject explicit
    early exits and exception suppression; shell exit zero must reach the check.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    if not any(isinstance(node, ast.Assert) for node in tree.body):
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Try, ast.TryStar, ast.With, ast.AsyncWith)):
            return False
        if isinstance(node, ast.Name) and node.id in {"exit", "quit", "exec", "eval"}:
            return False
        if isinstance(node, ast.Attribute) and node.attr in {
            "exit",
            "_exit",
            "execv",
            "execve",
        }:
            return False
    return True


def runner(part: list[str]) -> bool:
    words = part[:]
    while words and (
        "=" in words[0] or words[0] in {"env", "uv", "run", "poetry", "pipenv"}
    ):
        words.pop(0)
    if not words:
        return False
    name = words[0].rsplit("/", 1)[-1]
    if name in {"pytest", "py.test", "ctest", "jest", "vitest", "tox"}:
        return True
    if re.fullmatch(r"python(?:3)?(?:\.\d+)?", name):
        return (
            (len(words) > 2 and words[1] == "-m" and words[2] in {"pytest", "unittest"})
            or (
                len(words) > 2
                and words[1] == "-c"
                and not any(word.startswith("PYTHONOPTIMIZE=") for word in part)
                and inline_assertions(words[2])
            )
            or (
                len(words) > 1
                and re.search(r"(?:^|/)(?:test[^/]*|[^/]*_test)\.py$", words[1])
                is not None
            )
        )
    script = words[1] if name in {"bash", "sh"} and len(words) > 1 else words[0]
    if re.search(r"(?:^|/)(?:run_tests?|test(?:s|[-_][\w-]+)?)\.sh$", script):
        return True
    return name in {
        "npm",
        "pnpm",
        "yarn",
        "cargo",
        "go",
        "make",
        "just",
        "bun",
        "dotnet",
    } and any(re.fullmatch(r"test(?:[-:_].*)?", word) for word in words[1:3])


def explicit_tests(task: str) -> list[list[str]]:
    """Accept quoted commands explicitly identified as checks in the task text."""
    commands: list[list[str]] = []
    for match in re.finditer(
        r"```(?:sh|bash|shell)?\n(.*?)```|`([^`\n]+)`", task, re.S
    ):
        context = task[max(0, match.start() - 100) : match.start()]
        if re.search(
            r"\b(?:test\w*|check\w*|verif\w*|validate|validation)\b", context, re.I
        ):
            commands.extend(shell_parts(match.group(1) or match.group(2)))
    for line in task.splitlines():
        line_match = re.match(
            r"\s*(?:test|check|verification|validation) command\s*:\s*(.+)", line, re.I
        )
        if line_match:
            commands.extend(shell_parts(line_match.group(1).strip("`")))
    return commands


def source_path(path: object) -> bool:
    """A file of program source, by its suffix (work_tool_selection.SOURCE_SUFFIXES)."""
    from services.orchestrator.work_tool_selection import SOURCE_SUFFIXES

    name = str(path or "").rsplit("/", 1)[-1].lower()
    return "." in name and name.rsplit(".", 1)[-1] in SOURCE_SUFFIXES


@dataclass
class Verification:
    runs: list[dict[str, Any]] = field(default_factory=list)
    explicit: list[list[str]] = field(default_factory=list)
    edited: bool = False
    # Program source written or edited in this turn (write_file, edit_file).
    sources: set[str] = field(default_factory=set)

    def applies(self, delivered: list[str], repository: bool) -> bool:
        """Whether test verification applies to this turn: code work only.

        Code work is a turn that ran a test command or was asked for one,
        delivered program source, or changed a repository or source files
        without delivering anything else. A poster, document, spreadsheet or picture delivered by a turn
        that wrote a helper script and ran it is checked by its own
        deliverable checks, never by a test note (production 383: "render
        verified", then "Verification: not_run. No test command recorded").
        A turn that changed nothing has nothing to verify.
        """
        if self.runs or self.explicit:
            return True
        if not self.edited:
            return False
        if delivered:
            return any(source_path(path) for path in delivered)
        return repository or bool(self.sources)

    def is_test(self, command: str) -> bool:
        return any(
            runner(part) or part in self.explicit for part in shell_parts(command)
        )

    def conclusive(self, command: str) -> bool:
        """A shell exit is test evidence only when it cannot mask or skip the test."""
        # A trailing stderr-to-stdout redirect preserves the terminal exit status.
        # Normalize only this exact unquoted suffix; retain every control operator.
        # Entered at the first space of a run only: a later start reaches the same
        # "2>&1", and retrying each was quadratic on a long space run.
        command = re.sub(r"(?<!\s)\s++2>&1\s*$", "", inline_command(command))
        try:
            lexer = shlex.shlex(
                inline_command(command), posix=True, punctuation_chars=";&|()\n"
            )
            lexer.whitespace = " \t\r"
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return False
        if any(
            token and all(c in ";&|()\n" for c in token) and token != "&&"
            for token in tokens
        ):
            return False
        parts = shell_parts(command)
        if not parts or not (runner(parts[-1]) or parts[-1] in self.explicit):
            return False
        for part in parts:
            if part[0] != "cd" and not (runner(part) or part in self.explicit):
                return False
            if any(
                word
                in {
                    "--help",
                    "-h",
                    "--version",
                    "--collect-only",
                    "--co",
                    "-N",
                    "-n",
                    "--dry-run",
                    "--just-print",
                    "--recon",
                }
                for word in part
            ):
                return False
        return True

    def observe(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        changed = name in {"edit_file", "write_file"} and not result.get("error")
        # Missing worker evidence after a command is uncertain, never a clean edit state.
        if name == "run_command":
            changed = result.get("workspace_changed", True)
        if changed:
            self.edited = True
            if name in {"edit_file", "write_file"} and source_path(args.get("path")):
                self.sources.add(str(args.get("path")))
        if name == "run_command" and self.is_test(args["command"]):
            failed = result.get("exit_code") != 0 or bool(
                result.get("error") or result.get("timed_out")
            )
            self.runs.append(
                dict(
                    command=args["command"],
                    exit_code=result.get("exit_code"),
                    failed=failed,
                    conclusive=self.conclusive(args["command"]),
                )
            )
            # A command that also mutates source cannot establish which bytes it tested.
            self.edited = bool(changed)

    def status(self) -> VerificationStatus:
        if not self.runs:
            return VerificationStatus()
        last = self.runs[-1]
        if last["failed"]:
            status, reason = "failed", "Latest test command failed"
        elif not last["conclusive"]:
            status, reason = (
                "not_run",
                "Shell result does not establish a completed test run",
            )
        elif self.edited:
            status, reason = (
                "not_run",
                "Workspace edited after or during the latest test run",
            )
        else:
            status, reason = (
                "passed",
                "Latest test command exited zero with no later edit",
            )
        return VerificationStatus.model_validate(
            dict(
                status=status,
                command=last["command"],
                exit_code=last["exit_code"],
                reason=reason,
            )
        )

    def refusal(self) -> dict[str, Any] | None:
        status = self.status()
        if status.status == "passed":
            return None
        detail = (
            f"{status.command} exited {status.exit_code}"
            if status.command
            else "no test command was run"
        )
        return dict(
            error="tests_not_verified",
            message=f"tests have not passed since the last edit: {detail}; {status.reason}",
            verification=status.model_dump(),
        )


def annotate(
    text: str, status: VerificationStatus, applies: bool = True
) -> tuple[str, bool]:
    """Append the test state to the answer of code work whose tests did not pass.

    Structured signals only: whether verification applies to the turn
    (Verification.applies) and what the test commands returned. The answer's
    wording is never read: a regex over its words ("works", "fixed",
    "corrigé") put a test note on non-code deliveries and missed code answers
    phrased otherwise.
    """
    if not applies or status.status == "passed":
        return text, False
    command = f"; {status.command} exited {status.exit_code}" if status.command else ""
    return text + f"\n\nVerification: {status.status}{command}. {status.reason}.", True
