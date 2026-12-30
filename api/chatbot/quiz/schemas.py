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
or [1]. Gap fill ("type": "gap_fill") is a sentence with gaps {1}, {2}
in "question"; "options" is the word bank (right words + wrong ones) and
"correct" lists the right word for each gap IN GAP ORDER (so here the order
of "correct" matters, and an answer is [word for {1}, word for {2}]).
Matching ("type": "matching"): "items" are the terms on the left (3-4),
"options" the descriptions to choose from (one per item, plus at most one
that fits none), "correct" the right option for each item IN ITEM ORDER.
Ordering ("type": "ordering"): "options" are the steps in the (shuffled)
order shown, "correct" the steps in the right order (a permutation of all
options); an answer is the student's order.
Sorting into groups ("type": "categorize"): "options" are the 2 group names,
"items" the statements to sort (4-6), "correct" the group of each item IN
ITEM ORDER (groups may repeat, e.g. [0, 1, 1, 0, 1]).
"type" tells the frontend how to draw a question. Quizzes stored before multiple
choice existed have no other type and stay valid.
"""

import random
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
QuestionType = Literal[
    "single_choice", "multiple_choice", "true_false", "gap_fill", "matching", "ordering", "categorize",
]
QUESTION_TYPES: tuple[str, ...] = (
    "single_choice", "multiple_choice", "true_false", "gap_fill", "matching", "ordering", "categorize",
)

# Types whose answer is a sequence (one option per gap / item / position), not a set.
ORDERED_TYPES = ("gap_fill", "matching", "ordering", "categorize")

# Sorting into groups: always 2 groups, 4-6 statements, both groups used.
CATEGORIZE_ITEMS = (4, 6)

# Ordering: how many steps.
ORDERING_STEPS = (3, 6)

# Matching: 3-4 pairs; the options may have one extra description that
# fits no item, so the last pair is not found just by elimination.
MATCHING_ITEMS = (3, 4)
MATCHING_MAX_EXTRA = 1

# Gap fill: gaps are written {1}, {2} in the sentence; 1-3 gaps, and the
# word bank has 2-4 wrong words more than there are gaps (at most 6 words).
GAP_MARK = re.compile(r"\{(\d)\}")
MAX_GAPS = 3
GAP_MIN_DISTRACTORS = 2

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
    # Matching only: the terms on the left (options are the descriptions).
    # Matching / sorting into groups: the terms or statements (options are descriptions / groups).
    items: list[str] = Field(default_factory=list, max_length=CATEGORIZE_ITEMS[-1])
    explanation: str = Field(default="", max_length=1500)
    # Citation as the chat answers have it: a markdown link to the file,
    # copied from the context label (never invented by the model).
    source: str = Field(default="", max_length=1000)
    page: int | None = None

    def key(self) -> str:
        """For finding duplicates: the question text (matching: + its terms,
        because several matching questions may share "Match the terms.")."""
        return " ".join(" | ".join([self.question, *self.items]).casefold().split())

    @field_validator("question", "explanation", "source", mode="before")
    @classmethod
    def _strip(cls, value):
        return _clean(value) if isinstance(value, str) else value

    @field_validator("options", "items")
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
        # Sorting into groups: many statements share a group, so repeats are fine there.
        if self.type != "categorize" and len(set(self.correct)) != len(self.correct):
            raise ValueError("duplicate index in 'correct'")
        if any(i < 0 or i >= len(self.options) for i in self.correct):
            raise ValueError("'correct' points to an option that does not exist")
        if self.type in ("single_choice", "true_false") and len(self.correct) != 1:
            raise ValueError(f"{self.type} needs exactly one correct option")
        if self.type == "true_false" and len(self.options) != 2:
            raise ValueError("true_false needs exactly 2 options (true, false)")
        if self.type == "gap_fill":
            gaps = GAP_MARK.findall(self.question)
            if not 1 <= len(gaps) <= MAX_GAPS:
                raise ValueError(f"gap_fill needs 1-{MAX_GAPS} gaps, found {len(gaps)}")
            if gaps != [str(i + 1) for i in range(len(gaps))]:
                raise ValueError(f"gaps must be {{1}}, {{2}} ... in order, each once: {gaps}")
            if len(self.correct) != len(gaps):
                raise ValueError(f"{len(gaps)} gaps but {len(self.correct)} right words")
            if len(self.options) < len(gaps) + GAP_MIN_DISTRACTORS:
                raise ValueError(f"word bank needs at least {GAP_MIN_DISTRACTORS} wrong words")
            text = GAP_MARK.sub(" ", self.question).casefold()
            for c in self.correct:
                if re.search(r"(?<!\w)" + re.escape(self.options[c].casefold()) + r"(?!\w)", text):
                    raise ValueError(f"right word {self.options[c]!r} is already in the sentence")
        if self.type == "matching":
            n = len(self.items)
            if n not in MATCHING_ITEMS:
                raise ValueError(f"matching needs {' or '.join(map(str, MATCHING_ITEMS))} items, got {n}")
            if len(self.correct) != n:
                raise ValueError(f"{n} items but {len(self.correct)} right options")
            if not n <= len(self.options) <= n + MATCHING_MAX_EXTRA:
                raise ValueError(f"matching needs {n} or {n + MATCHING_MAX_EXTRA} options, got {len(self.options)}")
        elif self.type == "categorize":
            n = len(self.items)
            if not CATEGORIZE_ITEMS[0] <= n <= CATEGORIZE_ITEMS[1]:
                raise ValueError(f"categorize needs {CATEGORIZE_ITEMS[0]}-{CATEGORIZE_ITEMS[1]} statements, got {n}")
            if len(self.options) != 2:
                raise ValueError("categorize needs exactly 2 groups")
            if len(self.correct) != n or set(self.correct) != {0, 1}:
                raise ValueError("categorize: one group (0 or 1) per statement, both groups used")
        elif self.items:
            raise ValueError("only matching / categorize questions have items")
        if self.type == "ordering":
            if not ORDERING_STEPS[0] <= len(self.options) <= ORDERING_STEPS[1]:
                raise ValueError(f"ordering needs {ORDERING_STEPS[0]}-{ORDERING_STEPS[1]} steps")
            if sorted(self.correct) != list(range(len(self.options))):
                raise ValueError("ordering: 'correct' must list every step exactly once")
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
            key = q.key()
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
    Is the student's answer right? Choice types: order does not matter, and
    multiple choice counts only when it is complete (all right options, no
    wrong one). Gap fill / matching: every gap / item has its right option
    (order matters).
    """
    if question.type in ORDERED_TYPES:
        return list(answer) == list(question.correct)
    return sorted(set(answer)) == sorted(question.correct)


def shuffle_options(question: QuizQuestion) -> QuizQuestion:
    """
    Random option order (LLMs put the right answer first far too often).
    True/false keeps "true, false"; gap fill / matching keep "correct" in
    gap / item order.
    """
    if question.type == "true_false":
        return question
    if question.type == "categorize":
        # Groups stay as they are; the statements are shuffled (with their groups).
        order = list(range(len(question.items)))
        random.shuffle(order)
        return question.model_copy(update={
            "items": [question.items[i] for i in order],
            "correct": [question.correct[i] for i in order],
        })
    order = list(range(len(question.options)))
    random.shuffle(order)
    # Ordering: never show the steps already in the right order.
    while question.type == "ordering" and order == list(question.correct):
        random.shuffle(order)
    correct = [order.index(c) for c in question.correct]
    return question.model_copy(update={
        "options": [question.options[i] for i in order],
        "correct": correct if question.type in ORDERED_TYPES else sorted(correct),
    })


def fill_gaps(question: QuizQuestion, words: list[int]) -> str:
    """The gap-fill sentence with the given words (indexes) in its gaps."""
    def word(m):
        i = int(m.group(1)) - 1
        return question.options[words[i]] if i < len(words) and 0 <= words[i] < len(question.options) else "___"
    return GAP_MARK.sub(word, question.question)


def order_text(question: QuizQuestion, chosen: list[int]) -> str:
    """Ordering: "step → step → step"."""
    return " → ".join(question.options[c] for c in chosen if 0 <= c < len(question.options))


def match_pairs(question: QuizQuestion, chosen: list[int]) -> str:
    """Matching: "Term A → description; Term B → description"."""
    return "; ".join(
        f"{item} → {question.options[c] if i < len(chosen) and 0 <= (c := chosen[i]) < len(question.options) else '?'}"
        for i, item in enumerate(question.items)
    )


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
