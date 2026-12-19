"""One answer value shared by the host, API, CLI and MCP renderers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from ._utils import redact_secrets


@dataclass(frozen=True)
class AnswerResult:
    """Keep sources and limitations separate from model-generated prose."""

    answer: str
    sources: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    def with_notice(self, notice: str = "", *, suffix: str = "") -> AnswerResult:
        body = f"{notice}\n{self.answer}" if notice else self.answer
        return replace(self, answer=body + suffix)

    def with_limitations(self, gaps: list[str]) -> AnswerResult:
        return replace(self, limitations=list(dict.fromkeys([*gaps, *self.limitations])))

    def as_dict(self) -> dict[str, object]:
        return {
            "answer": redact_secrets(self.answer).strip(),
            "sources": [redact_secrets(s) for s in self.sources],
            "limitations": [redact_secrets(s) for s in self.limitations],
        }

    def to_markdown(self) -> str:
        parts = [self.answer.strip()]
        for heading, values in (("Sources", self.sources), ("Limitations", self.limitations)):
            if values:
                parts.append(f"{heading}:\n" + "\n".join(f"- {item}" for item in values))
        return redact_secrets("\n\n".join(parts))

    def __str__(self) -> str:
        return self.to_markdown()


def as_answer(value: str | AnswerResult) -> AnswerResult:
    """Direct source retrieval and older answer workers produce plain text."""
    return value if isinstance(value, AnswerResult) else AnswerResult(value)
