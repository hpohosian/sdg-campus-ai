"""
Generates a quiz from the course materials.

    material (chunks from ChromaDB)  ->  LLM (JSON)  ->  validated Quiz

Where the material comes from:
  - topic given (or scope "chat": the text of the chat as topic) ->
    the normal search (Retriever), so the questions are about that topic;
  - no topic, whole course -> a random sample of chunks spread over all
    files of the course, so a quiz covers the course and not one PDF.

The LLM never writes a source itself: every question names the number of
the material block it is based on, and the backend fills in the citation
link and page from that block's metadata (same links as in chat answers).

Question types: the student chooses some (or "Mixed" = all). The backend
first makes a plan, e.g. 5 questions mixed -> 3 single choice + 2 multiple
choice, and tells the LLM exactly how many of each type to write. A
multiple-choice question that came back with only one right option is kept
as single choice when that type is allowed, so the mix may differ a little.

Big quizzes are generated in parts of at most 5 questions, in parallel,
each part with its own blocks. Invalid questions (wrong JSON, 3 options,
"correct" out of range, duplicates, ...) are dropped; missing ones are
requested once more.
"""

import asyncio
import json
import random
import re
import time

from pydantic import ValidationError

from chatbot.quiz.schemas import (
    ORDERED_TYPES,
    QUESTION_TYPES,
    Quiz,
    QuizQuestion,
    QuizScope,
    normalise_types,
    shuffle_options,
    true_false_options,
)
from rag.retriever import Retriever

try:
    from translation.translator import _LANGUAGE_NAMES
except ImportError:  # pragma: no cover
    _LANGUAGE_NAMES = {"en": "English", "de": "German", "ru": "Russian", "uk": "Ukrainian"}


QUESTIONS_PER_CALL = 5        # one LLM call writes at most this many questions
                              # (parts run in parallel: 10 questions = 2 calls
                              # of 5, much faster than one long answer)
BLOCKS_PER_QUESTION = 2       # material blocks offered per requested question
MAX_BLOCKS_PER_CALL = 16
BLOCK_MAX_CHARS = 1800        # longer chunks are shortened ...
TABLE_MAX_CHARS = 4000        # ... tables a bit less (they are dense)
MIN_BLOCK_CHARS = 200         # too short to ask something sensible about
# Several types chosen ("Mixed" = all): questions are split by these weights.
# All three types: 5 -> 2 single, 2 multiple, 1 true/false; 10 -> 5, 3, 2.
# All four types: 5 -> 2 single, 1 multiple, 1 true/false, 1 gap fill; 10 -> 3, 3, 2, 2.
# All five types: 5 -> one of each; 10 -> 3 single, 2 multiple, 2 true/false, 2 gap fill, 1 matching.
# Ordering needs a sequence in the material, so it is rare: from 10 questions on.
# Ordering / sorting into groups need a sequence / two groups in the material, so they are rare.
TYPE_WEIGHTS = {"single_choice": 1.0, "multiple_choice": 0.75, "true_false": 0.5, "gap_fill": 0.6, "matching": 0.5,
                "ordering": 0.3, "categorize": 0.3}

# "laut Block 2", "(Block 3)", "according to block 1", "в блоке 2", "согласно блоку 4" ...
# The model sometimes cites our internal block numbers; the student has no
# idea what "Block 2" is. Such phrases are cut out; a question that still
# mentions a block afterwards is dropped (and replaced by the retry).
_BLOCK_REF = re.compile(
    r"\s*\(?\s*(?:(?:laut|gemäß|nach|in|im|aus|according to|in|from|согласно|в|во|по|из)\s+)?"
    r"(?:dem\s+|the\s+)?(?:block|блок[а-яё]*)\s*\d+\s*\)?",
    re.IGNORECASE,
)
_BLOCK_LEFT = re.compile(r"\b(?:block|блок[а-яё]*)\s*\d+", re.IGNORECASE)


def _remove_block_refs(text: str) -> str:
    text = _BLOCK_REF.sub(" ", text)
    text = re.sub(r"\s+([?.,!:;])", r"\1", text)   # "Was ermöglicht ... ?" -> "...?"
    text = re.sub(r",,", "", text)                   # "Что, согласно блоку 2, означает" -> "Что означает"
    return re.sub(r"\s{2,}", " ", text).strip()


QUIZ_SYSTEM_PROMPT = """You write quiz questions that help students check their understanding of their course materials.

You get numbered blocks of course material. Write exactly {count} questions in {language}: {type_counts}.

RULES
- Every question must be answerable from ONE block alone. Put that block's number in "block". Never use knowledge from outside the blocks.
- The student never sees the blocks: never mention "block", its number or "the text above" in a question, option or explanation. Write questions as if about the subject itself (not "According to block 2, what ..." but "What ...").
- Ask about the subject matter: facts, concepts, relationships, reasons, numbers that matter. Never about file names, page numbers, authors of a document, its layout, or the organisation of the course itself: who coaches it, how many hours or months it takes, dates, which meetings are online or in person, what has to be handed in (portfolio, presentation).
- Wrong options must sound plausible to someone who did not study the material, but be clearly wrong according to the block. Make them wrong in a way only the material tells: a wrong number, a wrong actor or place, a property that belongs to another concept from the material, cause and effect swapped.
- Wrong options stay on the topic of the question and use terms from the material, ideally from the same block: what the material says about a DIFFERENT concept, method, actor or case, or a real statement of the block with one key detail changed. Never an off-topic or absurd option (e.g. "planning household budgets" in a question about simulation games): someone with general knowledge who did not read the material must not be able to rule it out.
- Never build a wrong option by negating or reversing a right one ("X is important" -> "X plays a minor role", "with Y" -> "without Y", "connects A and B" -> "separates A and B"). Such pairs give the answer away: the student only has to spot the opposite.
- The right option(s) must NOT be recognisable by their form. All options have the same kind, structure and length; a right one is not the longest or the most detailed one. Do not make wrong options obviously wrong with words like "only", "exclusively", "always", "never", "completely", "without" (or their equivalents in {language}, e.g. "nur", "ausschließlich", "ohne") unless the right options use such words too. Every option is a positive statement of the same kind.
- No "all of the above" / "none of the above", no trick questions, no negative questions ("Which is NOT ...").
- Spread the questions over different blocks and topics. Never two questions about the same fact.
- "explanation": 1-2 sentences why the correct option(s) are right, based on the block.
- Write question, options and explanation in {language}, also when the block is in another language. Keep names and technical terms as they are in the material.

QUESTION TYPES
{type_rules}

Answer with JSON only:
{{"questions": [{examples}]}}"""

TYPE_RULES = {
    "single_choice": (
        '- "single_choice": exactly 4 options, exactly ONE of them is correct. '
        '"correct": a list with its index, e.g. [2].'
    ),
    "true_false": (
        '- "true_false": "question" is ONE statement about the subject (a sentence, not a question; not '
        '"Is it true that ..."). "answer": true or false; no "options", no "correct". A false statement is a real '
        "statement of the block with ONE key detail changed (a number, actor, place, concept, cause) - never made "
        'false just by adding "not", "never", "only", "always" (or "nicht", "nie", "nur", "immer"). Make about half '
        'of the true_false statements true and half false. "explanation": what is actually right, also when the '
        "statement is true."
    ),
    "gap_fill": (
        '- "gap_fill": "question" is ONE sentence close to the block with 1 or 2 gaps (at most 3), written {1}, {2} '
        "in order. A gap stands for a key term, name or number of the block (1-3 words), never for a filler word. "
        '"answers": the right words for the gaps, in order. "distractors": 2-4 wrong words of the SAME kind (other '
        "terms, names or numbers from the material) that fit the gap grammatically just as well (same article, case, "
        "number), so grammar does not give the answer away. A right word must not appear anywhere else in the "
        'sentence. No "options", no "correct".'
    ),
    "categorize": (
        '- "categorize": "question" is a short instruction ("Is each criterion ecological or social?"). "groups": '
        "the names of 2 groups that a block describes explicitly (two kinds of criteria, two concepts compared, "
        '...). "items": 4-6 pairs [statement, 1 or 2]: a short statement (max. 12 words) and the number of its '
        "group. Every statement belongs clearly to ONE group according to the block, both groups get at least two "
        'statements, and no statement repeats a group name. No "options", no "correct".'
    ),
    "ordering": (
        '- "ordering": "question" is a short instruction ("Put the phases of ... in the right order."). "steps": 4 or '
        "5 steps IN THE RIGHT ORDER, taken from a block that states this order explicitly (phases, steps of a "
        "process, a chronology). Each step is short (max. 10 words) and does not give its position away: no "
        'numbers, no "first", "then", "finally", "Phase 1". Never invent an order the block does not state. '
        'No "options", no "correct".'
    ),
    "matching": (
        '- "matching": "question" is a short instruction ("Match the methods to their goals."). "pairs": 3 or 4 '
        "pairs [term, description] from ONE block: the terms are of the same kind (methods, phases, actors, "
        "plants ...), each description fits exactly ONE term according to the block and does not repeat the "
        'term\'s name. "extra": one more description of the same kind that fits none of the terms (or "" if '
        'none makes sense). Descriptions are short (max. 12 words) and similar in length. No "options", no "correct".'
    ),
    "multiple_choice": (
        '- "multiple_choice": exactly 5 options, 2 or 3 of them are correct (vary it between questions). '
        "Every correct option must be fully true according to the block on its own; every other option clearly "
        "false according to the block - no option that is only partly right. The question must not tell how many "
        'options are correct (ask "Which of the following ...?", not "Which two ..."). '
        '"correct": a list with the indexes of ALL correct options, e.g. [0, 3].'
    ),
}

TYPE_EXAMPLES = {
    "categorize": ('{"type": "categorize", "question": "...", "groups": ["...", "..."], '
                   '"items": [["...", 1], ["...", 2], ["...", 2], ["...", 1]], "explanation": "...", "block": 7}'),
    "ordering": ('{"type": "ordering", "question": "...", "steps": ["...", "...", "...", "..."], '
                 '"explanation": "...", "block": 6}'),
    "matching": ('{"type": "matching", "question": "...", "pairs": [["...", "..."], ["...", "..."], ["...", "..."]], '
                 '"extra": "...", "explanation": "...", "block": 5}'),
    "gap_fill": ('{"type": "gap_fill", "question": "... {1} ... {2} ...", "answers": ["...", "..."], '
                 '"distractors": ["...", "...", "..."], "explanation": "...", "block": 4}'),
    "true_false": '{"type": "true_false", "question": "...", "answer": false, "explanation": "...", "block": 3}',
    "single_choice": ('{"type": "single_choice", "question": "...", "options": ["...", "...", "...", "..."], '
                      '"correct": [0], "explanation": "...", "block": 1}'),
    "multiple_choice": ('{"type": "multiple_choice", "question": "...", "options": ["...", "...", "...", "...", "..."], '
                        '"correct": [1, 3], "explanation": "...", "block": 2}'),
}


def plan_types(count: int, types: list[str]) -> list[str]:
    """
    Type of every question, in random order. One type -> all questions of
    it; several -> split by TYPE_WEIGHTS (largest remainder), every chosen
    type at least once when there are enough questions.
    """
    if len(types) == 1:
        return [types[0]] * count
    total = sum(TYPE_WEIGHTS[t] for t in types)
    exact = {t: count * TYPE_WEIGHTS[t] / total for t in types}
    counts = {t: int(exact[t]) for t in types}
    for t in sorted(types, key=lambda t: exact[t] - counts[t], reverse=True)[:count - sum(counts.values())]:
        counts[t] += 1
    if count >= len(types):
        for t in types:
            if counts[t] == 0:
                biggest = max(counts, key=counts.get)
                counts[biggest] -= 1
                counts[t] = 1
    plan = [t for t in types for _ in range(counts[t])]
    random.shuffle(plan)
    return plan


def _type_counts(plan: list[str]) -> str:
    """["single_choice", "multiple_choice", "single_choice"] -> "2 single_choice and 1 multiple_choice"."""
    parts = [f"{plan.count(t)} {t}" for t in QUESTION_TYPES if t in plan]
    return " and ".join(parts)


class QuizGenerationError(Exception):
    """No quiz could be made (no material found, or the LLM failed)."""


class QuizGenerator:
    def __init__(self, llm, retriever: Retriever, model: str | None = None):
        self.llm = llm
        self.retriever = retriever
        self.model = model or None
        # question text -> text of the block it was made from. Only for the
        # quality test (eval/quiz_eval.py), which gives the block to a judge.
        self.question_blocks: dict[str, str] = {}

    # ─────────────────────────────────────────
    # Public
    # ─────────────────────────────────────────

    async def generate(
        self,
        course_ids: list[int],
        count: int,
        language: str,
        scope: QuizScope = "course",
        topic: str | None = None,
        chat_text: str | None = None,
        types: list[str] | None = None,
    ) -> Quiz:
        """
        course_ids: the course of the chat, or all enrolled courses for a
            chat without a course.
        scope: "course" = the whole course (or `topic` in it), "chat" =
            what the current chat was about (`chat_text`).
        language: code of the quiz language ("de", "en", "ru", "uk").
        types: question types to use; None / [] = "Mixed" (all types).
        """
        t0 = time.perf_counter()
        query = (topic or "").strip()
        if scope == "chat":
            query = " ".join(filter(None, [query, (chat_text or "").strip()]))[:2000]
            if not query:
                raise QuizGenerationError("the chat has no text to make a quiz about")

        needed_blocks = min(count * BLOCKS_PER_QUESTION, 60)
        if query:
            chunks = self._search(query, course_ids, needed_blocks)
        else:
            chunks = self._sample(course_ids, needed_blocks)
        if not chunks:
            raise QuizGenerationError("no course material found for this quiz")

        allowed = normalise_types(types)
        plan = plan_types(count, allowed)
        questions = await self._write_questions(chunks, plan, language, query, allowed)
        if not questions:
            raise QuizGenerationError("the language model returned no usable questions")

        quiz = Quiz(
            scope=scope,
            topic=topic or None,
            language=language,
            questions=self._pick(questions, plan),
        )
        got = _type_counts([q.type for q in quiz.questions])
        print(f"[quiz] {len(quiz.questions)}/{count} questions ({got}; planned {_type_counts(plan)}) "
              f"from {len(chunks)} blocks ({scope}, topic={topic!r}) in {(time.perf_counter() - t0):.1f}s")
        return quiz

    # ─────────────────────────────────────────
    # Material
    # ─────────────────────────────────────────

    def _search(self, query: str, course_ids: list[int], n: int) -> list[dict]:
        """Chunks about the topic, best first (the chat's normal search)."""
        chunks = self.retriever.retrieve_global(query=query, course_ids=course_ids, n_results=n)
        return [c for c in chunks if len(c["text"]) >= MIN_BLOCK_CHARS]

    def _sample(self, course_ids: list[int], n: int) -> list[dict]:
        """
        Random chunks spread over all files of the course(s): round robin
        over the files, a random chunk of each file per round. Without this,
        one 300-page PDF would provide nearly all questions.
        """
        store = self.retriever.vector_store
        by_source: dict[tuple, list[tuple]] = {}
        for course_id in course_ids:
            name = f"course_{course_id}"
            if not store.collection_exists(name):
                continue
            got = store.get_or_create_collection(name).get(include=["documents", "metadatas"])
            for chunk_id, text, meta in zip(got["ids"], got["documents"], got["metadatas"]):
                if not text or len(text) < MIN_BLOCK_CHARS:
                    continue
                meta = {**(meta or {}), "course_id": course_id}
                by_source.setdefault((course_id, meta.get("source", "?")), []).append((chunk_id, text, meta))

        pools = list(by_source.values())
        for pool in pools:
            random.shuffle(pool)
        random.shuffle(pools)

        picked = []
        while pools and len(picked) < n:
            for pool in list(pools):
                if not pool:
                    pools.remove(pool)
                    continue
                chunk_id, text, meta = pool.pop()
                picked.append({"id": chunk_id, "text": text, "metadata": meta})
                if len(picked) >= n:
                    break
        return picked

    # ─────────────────────────────────────────
    # Questions
    # ─────────────────────────────────────────

    async def _write_questions(self, chunks: list[dict], plan: list[str], language: str, topic: str,
                               allowed: list[str]) -> list[QuizQuestion]:
        # Parts of at most QUESTIONS_PER_CALL questions, each with its own blocks.
        parts = [plan[i:i + QUESTIONS_PER_CALL] for i in range(0, len(plan), QUESTIONS_PER_CALL)]
        groups = [chunks[i::len(parts)] for i in range(len(parts))]

        results = await asyncio.gather(
            *(self._call(group[:MAX_BLOCKS_PER_CALL], part, language, topic, allowed, avoid=[])
              for group, part in zip(groups, parts)),
            return_exceptions=True,
        )
        questions: list[QuizQuestion] = []
        for result in results:
            if isinstance(result, Exception):
                print(f"[quiz] part failed: {result!r}")
                continue
            self._add_unique(questions, result)

        # One more try for missing questions (per type), with all blocks.
        missing = self._missing(questions, plan)
        if missing:
            try:
                extra = await self._call(chunks[:MAX_BLOCKS_PER_CALL], missing, language, topic, allowed,
                                         avoid=[q.question for q in questions])
                self._add_unique(questions, extra)
            except Exception as e:
                print(f"[quiz] retry for {len(missing)} missing questions failed: {e!r}")
        return questions

    @staticmethod
    def _missing(questions: list[QuizQuestion], plan: list[str]) -> list[str]:
        """The planned types not covered yet, e.g. ["multiple_choice"]."""
        have = [q.type for q in questions]
        missing = []
        for t in QUESTION_TYPES:
            missing += [t] * max(0, plan.count(t) - have.count(t))
        # Extra questions of another type can fill the gap: only ask for
        # what is missing in total.
        return missing[:max(0, len(plan) - len(questions))] if len(questions) < len(plan) else []

    @staticmethod
    def _pick(questions: list[QuizQuestion], plan: list[str]) -> list[QuizQuestion]:
        """
        The quiz: as close to the plan as the questions allow (planned number
        of each type first, then whatever is left), in random order.
        """
        picked, rest = [], list(questions)
        for t in QUESTION_TYPES:
            of_type = [q for q in rest if q.type == t][:plan.count(t)]
            picked += of_type
            rest = [q for q in rest if q not in of_type]
        picked += rest[:len(plan) - len(picked)]
        random.shuffle(picked)
        return picked

    @staticmethod
    def _add_unique(questions: list[QuizQuestion], new: list[QuizQuestion]) -> None:
        seen = {q.key() for q in questions}
        for q in new:
            key = q.key()
            if key not in seen:
                seen.add(key)
                questions.append(q)

    async def _call(self, chunks: list[dict], plan: list[str], language: str, topic: str,
                    allowed: list[str], avoid: list[str]) -> list[QuizQuestion]:
        """One LLM call: blocks in, validated questions out."""
        language_name = _LANGUAGE_NAMES.get(language, language)
        blocks = []
        for i, chunk in enumerate(chunks, 1):
            meta = chunk["metadata"]
            limit = TABLE_MAX_CHARS if meta.get("content_type") == "table" else BLOCK_MAX_CHARS
            label = meta.get("source", "?") + (f", p. {meta['page']}" if meta.get("page") else "")
            blocks.append(f"[Block {i} — {label}]\n{chunk['text'][:limit]}")

        user = []
        if topic:
            user.append(f"Topic the student wants to practise: {topic[:500]}\n")
        if avoid:
            user.append("Do NOT repeat these questions:\n" + "\n".join(f"- {q}" for q in avoid) + "\n")
        user.append("\n\n".join(blocks))

        types = [t for t in QUESTION_TYPES if t in plan]
        system = QUIZ_SYSTEM_PROMPT.format(
            count=len(plan),
            language=language_name,
            type_counts=_type_counts(plan),
            type_rules="\n".join(TYPE_RULES[t] for t in types),
            examples=", ".join(TYPE_EXAMPLES[t] for t in types),
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(user)},
        ]
        kwargs = {"response_format": {"type": "json_object"}}
        if self.model:
            kwargs["model"] = self.model
        raw = await self.llm.chat(messages, **kwargs)
        return self._parse(raw, chunks, allowed, language)

    def _parse(self, raw: str, chunks: list[dict], allowed: list[str] | None = None,
               language: str = "de") -> list[QuizQuestion]:
        """LLM JSON -> valid questions. Broken questions are skipped, not fatal."""
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            try:
                data = json.loads(text[start:end + 1]) if start >= 0 else {}
            except json.JSONDecodeError:
                print(f"[quiz] unparseable LLM output: {text[:200]!r}")
                return []
        items = data.get("questions", []) if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []

        allowed = allowed or list(QUESTION_TYPES)
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                block = int(item.get("block", 0))
                chunk = chunks[block - 1] if 1 <= block <= len(chunks) else None
                qtype = item.get("type")
                if qtype == "true_false":
                    # {"answer": true/false} -> options [true, false] in the quiz language.
                    answer = item.get("answer")
                    if isinstance(answer, str):
                        answer = {"true": True, "false": False}.get(answer.strip().lower())
                    if not isinstance(answer, bool):
                        raise ValueError(f"true_false without answer true/false: {answer!r}")
                    item = {**item, "options": true_false_options(language), "correct": [0 if answer else 1]}
                elif qtype == "gap_fill":
                    # {"answers": [...], "distractors": [...]} -> word bank + right word per gap.
                    answers = [str(a) for a in item.get("answers") or []]
                    distractors = [str(d) for d in item.get("distractors") or []]
                    item = {**item, "options": answers + distractors, "correct": list(range(len(answers)))}
                elif qtype == "categorize":
                    # {"groups": [a, b], "items": [[statement, 1|2], ...]} -> options = groups, correct = group per item.
                    pairs = [p for p in item.get("items") or [] if isinstance(p, (list, tuple)) and len(p) == 2]
                    item = {**item, "options": [str(g) for g in item.get("groups") or []],
                            "items": [str(p[0]) for p in pairs], "correct": [int(p[1]) - 1 for p in pairs]}
                elif qtype == "ordering":
                    # {"steps": [... in the right order]} -> options + correct order (shuffled below).
                    steps = [str(x) for x in item.get("steps") or []]
                    item = {**item, "options": steps, "correct": list(range(len(steps)))}
                elif qtype == "matching":
                    # {"pairs": [[term, description], ...], "extra": "..."} -> items + options.
                    pairs = [p for p in item.get("pairs") or [] if isinstance(p, (list, tuple)) and len(p) == 2]
                    extra = str(item.get("extra") or "").strip()
                    item = {**item, "items": [str(p[0]) for p in pairs],
                            "options": [str(p[1]) for p in pairs] + ([extra] if extra else []),
                            "correct": list(range(len(pairs)))}
                correct = item.get("correct")
                if qtype in ORDERED_TYPES:
                    correct = [int(c) for c in correct]      # gap / item order matters
                else:
                    correct = sorted({int(c) for c in correct}) if isinstance(correct, list) else [int(correct)]
                qtype = qtype or ("multiple_choice" if len(correct) > 1 else "single_choice")
                if qtype == "multiple_choice" and len(correct) == 1 and "single_choice" in allowed:
                    # Only one right option: that is a single-choice question.
                    qtype = "single_choice"
                if qtype not in allowed:
                    raise ValueError(f"type {qtype!r} was not asked for")
                question = QuizQuestion(
                    type=qtype,
                    question=_remove_block_refs(str(item.get("question", ""))),
                    options=[_remove_block_refs(str(o)) for o in item.get("options", [])],
                    items=[_remove_block_refs(str(t)) for t in item.get("items", [])],
                    correct=correct,
                    explanation=_remove_block_refs(str(item.get("explanation", ""))),
                    source=Retriever._format_source_label(chunk["metadata"]) if chunk else "",
                    page=(chunk["metadata"].get("page") or None) if chunk else None,
                )
                if question.type == "single_choice" and len(question.options) != 4:
                    raise ValueError(f"{len(question.options)} options instead of 4")
                if any(_BLOCK_LEFT.search(t) for t in [question.question, question.explanation, *question.options,
                                                    *question.items]):
                    raise ValueError("mentions an internal block number")
            except (ValidationError, ValueError, TypeError) as e:
                print(f"[quiz] question skipped: {str(e).splitlines()[0][:150]}")
                continue
            if chunk:
                self.question_blocks[question.key()] = chunk["text"]
            out.append(shuffle_options(question))
        return out
