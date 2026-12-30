"""
Quizzes in a chat: create one, answer its questions, show it.

A quiz is two messages in the chat thread, like a question and its answer:

    user       content_type "quiz_request"  {"scope", "count", "topic", "types"}
    assistant  content_type "quiz"          the Quiz JSON (schemas.py)

So it takes part in everything a chat already does: the thread order,
versions, the sidebar, deleting the chat, privacy export.

The student's answers are in quiz_answers (one per question) and are
checked HERE, on the server. The browser only gets the right option and
the explanation of a question after that question was answered, so the
page source does not give the answers away.
"""

import asyncio
import json
import re

from chatbot.quiz.generator import QuizGenerationError, QuizGenerator
from chatbot.quiz.schemas import (
    QUESTION_COUNTS,
    QUESTION_TYPES,
    Quiz,
    QuizQuestion,
    GAP_MARK,
    ORDERED_TYPES,
    QuizScope,
    check_answer,
    fill_gaps,
    match_pairs,
    order_text,
    normalise_types,
    shuffle_options,
)
from chatbot.repositories.message_repository import MessageRepository
from chatbot.repositories.quiz_repository import QuizRepository
from chatbot.repositories.session_repository import SessionRepository
from chatbot.services.ai_service import _detect_language_code

CHAT_TEXT_MESSAGES = 6      # scope "chat": the last N text messages are the topic
CHAT_TEXT_CHARS = 2000
SUPPORTED_LANGUAGES = {"de", "en", "ru", "uk"}
DEFAULT_LANGUAGE = "de"     # the course materials are mostly German


class QuizError(Exception):
    """A request that cannot be fulfilled; `code` is shown to the client."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


# ─────────────────────────────────────────
# Views (what the browser gets) and LLM text
# ─────────────────────────────────────────

def quiz_request_view(message) -> dict:
    try:
        data = json.loads(message.content)
    except (TypeError, json.JSONDecodeError):
        data = {}
    return {
        "scope": data.get("scope", "course"),
        "count": data.get("count"),
        "topic": data.get("topic"),
        # Chosen question types; None = "Mixed".
        "types": data.get("types"),
        # Set for "Retry mistakes": id of the quiz the questions come from.
        "retry_of": data.get("retry_of"),
    }


def quiz_view(message, answers: list | None, content: str | None = None) -> dict:
    """
    The quiz for the browser. Questions not answered yet come WITHOUT
    the right option, explanation and source.

    content: the quiz JSON to show — a translation of message.content
    (same questions, options in the same order) or None for the original.
    """
    quiz = Quiz.from_json(content or message.content)
    by_index = {a.question_index: a for a in (answers or [])}
    questions = []
    for i, q in enumerate(quiz.questions):
        item = {"type": q.type, "question": q.question, "options": q.options}
        if q.items:
            item["items"] = q.items          # matching: the terms on the left
        answer = by_index.get(i)
        if answer is not None:
            item.update({
                "answer": json.loads(answer.answer),
                "is_correct": bool(answer.is_correct),
                "correct": q.correct,
                "explanation": q.explanation,
                "source": q.source,
                "page": q.page,
            })
        questions.append(item)
    answered = len(by_index)
    return {
        "scope": quiz.scope,
        "topic": quiz.topic,
        "language": quiz.language,
        "questions": questions,
        "answered": answered,
        "score": sum(1 for a in by_index.values() if a.is_correct),
        "finished": answered >= len(quiz.questions),
    }


def text_for_llm(message, answers: list | None = None) -> str:
    """
    What the chat model sees of a message in the history. Quiz messages
    are JSON; the model gets a short readable note instead, with the
    student's answers, so "explain my mistakes" / "explain question 2"
    works in the normal chat.
    """
    content_type = getattr(message, "content_type", "text") or "text"
    if content_type == "quiz_request":
        r = quiz_request_view(message)
        topic = f" about: {r['topic']}" if r.get("topic") else ""
        return f"(I asked for a quiz with {r.get('count') or '?'} questions{topic}.)"
    if content_type == "quiz":
        try:
            quiz = Quiz.from_json(message.content)
        except Exception:
            return "(A quiz was shown here.)"
        by_index = {a.question_index: a for a in (answers or [])}
        lines = [f"(Quiz with {len(quiz.questions)} questions:)"]
        for i, q in enumerate(quiz.questions):
            right = "; ".join(q.options[c] for c in q.correct)
            if q.type == "multiple_choice":
                line = f"{i + 1}. (multiple choice) {q.question} — right answers: {right}"
            elif q.type == "true_false":
                line = f"{i + 1}. (true or false?) {q.question} — right answer: {right}"
            elif q.type == "gap_fill":
                line = (f"{i + 1}. (fill in the gaps) {GAP_MARK.sub('___', q.question)} — right: "
                        f"{fill_gaps(q, q.correct)}")
            elif q.type == "matching":
                line = f"{i + 1}. (matching) {q.question} — right: {match_pairs(q, q.correct)}"
            elif q.type == "ordering":
                line = f"{i + 1}. (put in order) {q.question} — right order: {order_text(q, q.correct)}"
            elif q.type == "categorize":
                line = f"{i + 1}. (sort into groups) {q.question} — right: {match_pairs(q, q.correct)}"
            else:
                line = f"{i + 1}. {q.question} — right answer: {right}"
            answer = by_index.get(i)
            if answer is not None:
                given = json.loads(answer.answer)
                if q.type == "gap_fill":
                    chosen = fill_gaps(q, given)
                elif q.type in ("matching", "categorize"):
                    chosen = match_pairs(q, given)
                elif q.type == "ordering":
                    chosen = order_text(q, given)
                else:
                    chosen = "; ".join(q.options[c] for c in given if 0 <= c < len(q.options))
                line += f" — student answered: {chosen} ({'right' if answer.is_correct else 'WRONG'})"
            if q.explanation:
                line += f" — explanation: {q.explanation}"
            if q.source:
                line += f" — source: {q.source}"
            lines.append(line)
        return "\n".join(lines)
    return message.content


# ─────────────────────────────────────────
# Translation (chat language switch)
# ─────────────────────────────────────────

_TRANSLATE_QUIZ_PROMPT = """Translate every string of the JSON array into {language}.
They are one quiz question, its answer options (for a matching or sorting question: then its terms / statements) and its explanation, for students.
Keep names, technical terms, abbreviations and numbers as they are; keep the meaning exact, so the right option stays right.
Gaps written {{1}}, {{2}} stay exactly as they are; the options are then the words for these gaps: translate them so they fit the gaps.
Answer with JSON only: {{"t": [...]}} with exactly {count} strings, in the same order."""


async def _translate_question(llm, model, question: QuizQuestion, language_name: str) -> QuizQuestion | None:
    """One question (question, options, explanation) -> translated copy, or None."""
    strings = [question.question, *question.options, *question.items, question.explanation or "-"]
    messages = [
        {"role": "system", "content": _TRANSLATE_QUIZ_PROMPT.format(language=language_name, count=len(strings))},
        {"role": "user", "content": json.dumps(strings, ensure_ascii=False)},
    ]
    kwargs = {"response_format": {"type": "json_object"}}
    if model:
        kwargs["model"] = model
    last_error = None
    for _attempt in range(2):           # one retry: a wrong number of strings happens now and then
        try:
            raw = await llm.chat(messages, **kwargs)
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
            out = json.loads(raw)["t"]
            if not isinstance(out, list) or len(out) != len(strings) or not all(isinstance(x, str) for x in out):
                raise ValueError(f"got {len(out) if isinstance(out, list) else type(out)} strings, "
                                 f"expected {len(strings)}")
            n = len(question.options)
            m = len(question.items)
            translated = question.model_copy(update={
                "question": out[0] or question.question,
                "options": [o or question.options[i] for i, o in enumerate(out[1:1 + n])],
                "items": [t or question.items[i] for i, t in enumerate(out[1 + n:1 + n + m])],
                "explanation": "" if out[-1].strip() == "-" else out[-1],
            })
            return QuizQuestion.model_validate(translated.model_dump())  # no empty / duplicate options
        except Exception as e:
            last_error = e
    print(f"[quiz] question translation failed, keeping original: {last_error!r}")
    return None


async def translate_quiz_content(llm, model: str | None, content: str, target_language: str) -> tuple[str, bool]:
    """
    The quiz JSON with question, options and explanation translated. One
    small LLM call per question, all in parallel (one call for the whole
    quiz failed too often on longer quizzes). Option ORDER is kept, so stored
    answers (indexes) stay valid.

    Returns (quiz JSON, complete). A question whose translation fails stays
    in the original language; complete=False tells the caller not to cache
    the result, so the next load tries again.
    """
    quiz = Quiz.from_json(content)
    if quiz.language == target_language:
        return content, True
    try:
        from translation.translator import _LANGUAGE_NAMES
    except ImportError:  # pragma: no cover
        _LANGUAGE_NAMES = {}
    language_name = _LANGUAGE_NAMES.get(target_language, target_language)

    results = await asyncio.gather(*(
        _translate_question(llm, model, q, language_name) for q in quiz.questions
    ))
    questions = [t or q for t, q in zip(results, quiz.questions)]
    complete = all(r is not None for r in results)
    if not any(r is not None for r in results):
        return content, False
    translated = quiz.model_copy(update={"questions": questions, "language": target_language})
    return translated.to_json(), complete


# ─────────────────────────────────────────
# Service
# ─────────────────────────────────────────

class QuizService:
    def __init__(
        self,
        message_repo: MessageRepository,
        session_repo: SessionRepository,
        quiz_repo: QuizRepository,
        generator: QuizGenerator,
        enrolled_courses: dict[int, str],
        translation_repo=None,
    ):
        self.message_repo = message_repo
        self.session_repo = session_repo
        self.quiz_repo = quiz_repo
        self.generator = generator
        self.enrolled_courses = enrolled_courses
        # Cached quiz translations (the quiz is shown in the chat language).
        self.translation_repo = translation_repo

    async def create_quiz(
        self,
        session_id: str,
        scope: QuizScope,
        count: int,
        topic: str | None = None,
        language: str | None = None,
        types: list[str] | None = None,
    ) -> dict:
        """
        Generates a quiz and appends it to the chat (request + quiz message).
        types: question types the student chose; None / [] = "Mixed".
        Returns {"request": message, "quiz": message, "title": new title or None}.
        """
        session = self.session_repo.get(session_id)
        if not session:
            raise QuizError("not_found", "Session not found", 404)
        if count not in QUESTION_COUNTS:
            raise QuizError("bad_count", f"count must be one of {QUESTION_COUNTS}")
        topic = (topic or "").strip()[:300] or None
        try:
            chosen = normalise_types(types)
        except ValueError as e:
            raise QuizError("bad_types", str(e))
        # Stored as None when it means "all types" (Mixed).
        types = None if chosen == list(QUESTION_TYPES) else chosen

        thread = self.message_repo.get_active_thread(session_id)
        chat_text = self._chat_text(thread) if scope == "chat" else None
        if scope == "chat" and not chat_text:
            raise QuizError("empty_chat", "This chat has no messages to make a quiz about yet")

        course_ids = [session.course_id] if session.course_id else list(self.enrolled_courses)
        if not course_ids:
            raise QuizError("no_course", "No course to make a quiz from")

        language = self._language(language, session, thread)
        try:
            quiz = await self.generator.generate(
                course_ids=course_ids, count=count, language=language,
                scope=scope, topic=topic, chat_text=chat_text, types=types,
            )
        except QuizGenerationError as e:
            raise QuizError("no_material", str(e), 422)

        parent_id = thread[-1].id if thread else None
        request_message = self.message_repo.create(
            session_id=session_id,
            role="user",
            content=json.dumps({"scope": scope, "count": count, "topic": topic, "types": types},
                               ensure_ascii=False),
            content_type="quiz_request",
            parent_id=parent_id,
        )
        quiz_message = self.message_repo.create(
            session_id=session_id,
            role="assistant",
            content=quiz.to_json(),
            content_type="quiz",
            parent_id=request_message.id,
        )

        # A new chat that starts with a quiz gets a title right away
        # (no LLM call needed: topic or course name).
        title = None
        if not thread and (session.title in (None, "", "New Chat")):
            name = topic or self.enrolled_courses.get(session.course_id or 0) or ""
            title = f"Quiz: {name}"[:255] if name else "Quiz"
            self.session_repo.update(session_id, title=title)
        else:
            self.session_repo.update(session_id)  # last activity (sidebar order)

        return {"request": request_message, "quiz": quiz_message, "title": title}

    def answer(self, session_id: str, message_id: int, question_index: int, answer: list[int]) -> dict:
        """
        Checks and stores the answer to one question. A question is answered
        once: answering again returns the first answer unchanged.
        Returns the updated quiz view and the result of this question.
        """
        message = self.message_repo.get(message_id)
        if not message or message.session_id != session_id or message.content_type != "quiz":
            raise QuizError("not_found", "Quiz not found", 404)
        quiz = Quiz.from_json(message.content)
        if not 0 <= question_index < len(quiz.questions):
            raise QuizError("bad_question", "No such question")
        question = quiz.questions[question_index]
        if question.type == "categorize":
            # One group per statement, in statement order (groups repeat).
            answer = [int(a) for a in answer]
            if len(answer) != len(question.correct):
                raise QuizError("bad_answer", "Sort every statement into a group")
        elif question.type in ORDERED_TYPES:
            # One word per gap / one description per item, in order.
            answer = [int(a) for a in answer]
            if len(answer) != len(question.correct) or len(set(answer)) != len(answer):
                raise QuizError("bad_answer", "Fill every gap / match every item / order every step, each option once")
        else:
            answer = sorted({int(a) for a in answer})
        if not answer or any(a < 0 or a >= len(question.options) for a in answer):
            raise QuizError("bad_answer", "Choose one of the options")
        if question.type == "single_choice" and len(answer) != 1:
            raise QuizError("bad_answer", "Choose exactly one option")

        self.quiz_repo.save_answer(message_id, question_index, answer, check_answer(question, answer))
        answers = self.quiz_repo.get_answers([message_id]).get(message_id, [])
        view = quiz_view(message, answers, self._shown_content(session_id, message))
        return {"question_index": question_index, "result": view["questions"][question_index], "quiz": view}

    def retry_mistakes(self, session_id: str, message_id: int) -> dict:
        """
        "Retry mistakes": a new quiz made of the questions answered wrongly
        (options shuffled again, no LLM call), appended to the chat like any
        quiz. Returns {"request": message, "quiz": message}.
        """
        message = self.message_repo.get(message_id)
        if not message or message.session_id != session_id or message.content_type != "quiz":
            raise QuizError("not_found", "Quiz not found", 404)
        # From what the student sees: in a translated chat the new quiz is
        # already in the chat language.
        quiz = Quiz.from_json(self._shown_content(session_id, message) or message.content)
        answers = self.quiz_repo.get_answers([message_id]).get(message_id, [])
        wrong = sorted(a.question_index for a in answers if not a.is_correct)
        if not wrong:
            raise QuizError("no_mistakes", "No wrong answers in this quiz")

        questions = [shuffle_options(quiz.questions[i]) for i in wrong if i < len(quiz.questions)]
        new_quiz = quiz.model_copy(update={"questions": questions})

        thread = self.message_repo.get_active_thread(session_id)
        request_message = self.message_repo.create(
            session_id=session_id,
            role="user",
            content=json.dumps({"scope": quiz.scope, "count": len(questions), "topic": quiz.topic,
                                "retry_of": message_id}, ensure_ascii=False),
            content_type="quiz_request",
            parent_id=thread[-1].id if thread else None,
        )
        quiz_message = self.message_repo.create(
            session_id=session_id,
            role="assistant",
            content=new_quiz.to_json(),
            content_type="quiz",
            parent_id=request_message.id,
        )
        self.session_repo.update(session_id)
        return {"request": request_message, "quiz": quiz_message}

    # ─────────────────────────────────────────

    def _shown_content(self, session_id: str, message) -> str | None:
        """The cached translation the student sees, if the chat is translated."""
        if self.translation_repo is None:
            return None
        session = self.session_repo.get(session_id)
        if not session or not session.language:
            return None
        cached = self.translation_repo.get(message.id, session.language)
        return cached.content if cached else None

    @staticmethod
    def _chat_text(thread) -> str:
        """The recent text messages of the chat (quizzes left out)."""
        texts = [m.content for m in thread if (m.content_type or "text") == "text" and m.content]
        return "\n".join(texts[-CHAT_TEXT_MESSAGES:])[-CHAT_TEXT_CHARS:]

    @staticmethod
    def _language(requested: str | None, session, thread) -> str:
        """The language the student uses: chosen in the UI > chat language
        setting > language of the student's own messages > German."""
        for code in (requested, session.language):
            if code and code.lower() in SUPPORTED_LANGUAGES:
                return code.lower()
        for m in reversed(thread):
            if m.role == "user" and (m.content_type or "text") == "text":
                code = _detect_language_code(m.content)
                if code in SUPPORTED_LANGUAGES:
                    return code
        return DEFAULT_LANGUAGE
