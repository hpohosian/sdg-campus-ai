"""
What a quiz looks like — stored as JSON in messages.content of a message
with content_type = "quiz".

The LLM produces this structure (step 2), the backend validates it here
before it is saved, and the frontend draws it. The same models check the
LLM output, so a broken or incomplete quiz never reaches the student.

    {
      "version": 1,
      "scope": "course",               # "chat" (current chat) or "course"
      "topic": "PtL-Anlagen",          # optional, what the student asked for
      "language": "de",
      "questions": [
        {
          "type": "single_choice",
          "question": "Welche Anlage ...?",
          "options": ["...", "...", "...", "..."],
          "correct": [1],              # indexes into options
          "explanation": "Green Fuels Lausitz ... 200.000 t/a ...",
          "source": "[PtL_Anlagen....pdf](http://.../file.pdf#page=2)",
          "page": 2
        }
      ]
    }

"correct" is a list: single choice has exactly one index, multiple choice
("type": "multiple_choice", 5 options, 2-3 right, "select all that apply")
several. True/false ("type": "true_false") is a statement in "question"
with the options ["Richtig", "Falsch"] (in the quiz language), correct [0]
or [1]. Later types (gap text, free text) add their own fields; "type"
tells the frontend how to draw a question. Quizzes stored before multiple
choice existed have no other type and stay valid.
"""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

QUIZ_FORMAT_VERSION = 1

# Number of questions the student can choose (default 5).
QUESTION_COUNTS = (3, 5, 10, 20)
DEFAULT_QUESTION_COUNT = 5

QuizScope = Literal["chat", "course"]

# Question types the generator can write. The student picks some of them
# when creating a quiz, or none = "Mixed" (all of them, mixed).
QuestionType = Literal["single_choice", "multiple_choice", "true_false"]
QUESTION_TYPES: tuple[str, ...] = ("single_choice", "multiple_choice", "true_false")

# True/false: the statement is "question", the two options are always
# "true" and "false" in the quiz language (index 0 = true, 1 = false), so
# the answer is checked like single choice. Never shuffled.
TRUE_FALSE_OPTIONS = {
    "de": ("Richtig", "Falsch"),
    "en": ("True", "False"),
    "ru": ("Верно", "Неверно"),
    "uk": ("Правильно", "Неправильно"),
}


def true_false_options(language: str) -> list[str]:
    return list(TRUE_FALSE_OPTIONS.get(language, TRUE_FALSE_OPTIONS["en"]))

# Multiple choice: how many options, and how many of them may be right.
# At least 2 right (else it is single choice), never all (else no thinking needed).
MULTIPLE_OPTIONS = (4, 5)
MULTIPLE_MIN_CORRECT = 2

# Any whitespace incl. line/paragraph separators (U+2028/2029) and
# zero-width spaces: LLM output sometimes has them where a normal space
# belongs ("kaum\u2028Informationen" showed as "kaumInformationen").
_SPACES = re.compile(r"[\s\u200b\u2028\u2029\ufeff]+")


def _clean(text: str) -> str:
    return _SPACES.sub(" ", text or "").strip()


class QuizQuestion(BaseModel):
    type: QuestionType = "single_choice"
    question: str = Field(min_length=5, max_length=600)
    options: list[str] = Field(min_length=2, max_length=6)
    correct: list[int] = Field(min_length=1)
    explanation: str = Field(default="", max_length=1500)
    # Citation as the chat answers have it: a markdown link to the file,
    # copied from the context label (never invented by the model).
    source: str = Field(default="", max_length=1000)
    page: int | None = None

    @field_validator("question", "explanation", "source", mode="before")
    @classmethod
    def _strip(cls, value):
        return _clean(value) if isinstance(value, str) else value

    @field_validator("options")
    @classmethod
    def _options(cls, options: list[str]) -> list[str]:
        options = [_clean(o) for o in options]
        if any(not o for o in options):
            raise ValueError("empty answer option")
        if len({o.casefold() for o in options}) != len(options):
            raise ValueError("duplicate answer options")
        return options

    @model_validator(mode="after")
    def _check_correct(self):
        if len(set(self.correct)) != len(self.correct):
            raise ValueError("duplicate index in 'correct'")
        if any(i < 0 or i >= len(self.options) for i in self.correct):
            raise ValueError("'correct' points to an option that does not exist")
        if self.type in ("single_choice", "true_false") and len(self.correct) != 1:
            raise ValueError(f"{self.type} needs exactly one correct option")
        if self.type == "true_false" and len(self.options) != 2:
            raise ValueError("true_false needs exactly 2 options (true, false)")
        if self.type == "multiple_choice":
            if len(self.options) not in MULTIPLE_OPTIONS:
                raise ValueError(f"multiple_choice needs {' or '.join(map(str, MULTIPLE_OPTIONS))} options")
            if not MULTIPLE_MIN_CORRECT <= len(self.correct) < len(self.options):
                raise ValueError(f"multiple_choice needs {MULTIPLE_MIN_CORRECT} or more correct "
                                 "options, but not all")
        return self


class Quiz(BaseModel):
    version: int = QUIZ_FORMAT_VERSION
    scope: QuizScope = "course"
    topic: str | None = None
    language: str = "en"
    questions: list[QuizQuestion] = Field(min_length=1, max_length=max(QUESTION_COUNTS))

    @model_validator(mode="after")
    def _no_duplicate_questions(self):
        seen = set()
        for q in self.questions:
            key = " ".join(q.question.casefold().split())
            if key in seen:
                raise ValueError(f"duplicate question: {q.question[:60]}")
            seen.add(key)
        return self

    def to_json(self) -> str:
        """What is stored in messages.content."""
        return self.model_dump_json()

    @classmethod
    def from_json(cls, text: str) -> "Quiz":
        return cls.model_validate_json(text)


def check_answer(question: QuizQuestion, answer: list[int]) -> bool:
    """
    Is the student's answer right? (Order does not matter.)
    Multiple choice counts only when it is complete: all right options
    chosen and no wrong one.
    """
    return sorted(set(answer)) == sorted(question.correct)


def normalise_types(types: list[str] | None) -> list[str]:
    """
    The question types of a new quiz: the chosen ones in a fixed order, or
    all of them for "Mixed" (None / empty list). Unknown types -> ValueError.
    """
    if not types:
        return list(QUESTION_TYPES)
    unknown = [t for t in types if t not in QUESTION_TYPES]
    if unknown:
        raise ValueError(f"unknown question type(s): {', '.join(unknown)}")
    return [t for t in QUESTION_TYPES if t in types]
