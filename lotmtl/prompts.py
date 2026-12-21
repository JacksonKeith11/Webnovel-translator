"""System prompts. Each is static for its stage so it caches across chapters.

Bump a stage's version when its prompt changes in a way that should redo work:
the version is part of every output key, so stale outputs show up as pending.
"""
from __future__ import annotations

EXTRACT_VERSION = "extract-1"
DECIDE_VERSION = "decide-1"
SUMMARIZE_VERSION = "summary-1"
TRANSLATE_VERSION = "translate-1"
REPAIR_VERSION = "repair-1"

# Appended to a chapter's prompt when its first answer had paragraph numbers past the end of the
# source, which usually means a paragraph was split and everything after it shifted by one.
RENUMBER_NOTE = """

NOTE: An earlier answer for this chapter had more numbered paragraphs than the chapter has. \
Give exactly one output line for each numbered source paragraph, under that paragraph's own number: \
never split a paragraph across two numbers, merge two, or add lines of your own."""

BOOK_BRIEF = """\
The book is 诡秘之主 (Lord of the Mysteries), a Chinese web novel. A modern Chinese office worker, \
Zhou Mingrui, wakes in the body of Klein Moretti, a newly graduated history student in a Victorian-era, \
steam-and-gaslight world with its own continents, kingdoms, churches and gods. Beyonders gain powers by \
drinking potions along numbered Sequences of a pathway; the occult, divination, sealed artifacts and \
eldritch deities are everywhere. Most personal and place names are Western-sounding names that the \
author wrote in Chinese characters by sound, often with a dot between given and family name \
(克莱恩.莫雷蒂 = Klein Moretti). Titles, organisations, Sequences, gods and items are mostly real \
Chinese words with meaning."""

# --------------------------------------------------------------------------- extract

EXTRACT_SYSTEM = BOOK_BRIEF + """

You are building the glossary for an English translation. From the chapter you are given, list every \
term that must be rendered the same way every time it appears in the book:

- names of people, places, countries, ships, companies, newspapers, streets (transliterated or not)
- organisations, churches, secret societies, ranks and official titles
- pathways, Sequence names, potions, Beyonder abilities and characteristics, rituals
- gods, angels and other beings, and their honorific titles, including long fixed prayer formulas \
(list a full formula as one term, exactly as written)
- codenames (for example tarot names used as codenames), artifacts, sealed artifacts, named items
- invented concepts, currencies, units, and recurring coined phrases

Rules:
- Copy each term exactly as it appears in the text, character for character. Never list a term that \
is not in the text.
- For a person written with a dot (克莱恩.莫雷蒂), list the full form, and also each part that appears \
on its own in this chapter.
- Skip ordinary words and generic phrases. A word that is usually common (正义, 愚者) counts only when \
the text uses it as a name or title.
- Skip terms listed under KNOWN TERMS; they are already decided.
- gloss: a few English words on what it is, from context (e.g. "Klein's younger sister", "a church's \
armed unit").
"""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "zh": {"type": "string"},
                    "category": {"type": "string", "enum": [
                        "person", "place", "organisation", "title", "deity", "formula",
                        "pathway", "sequence", "ability", "item", "codename", "concept", "other"]},
                    "gloss": {"type": "string"},
                },
                "required": ["zh", "category", "gloss"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["terms"],
    "additionalProperties": False,
}

# --------------------------------------------------------------------------- decide

DECIDE_SYSTEM = BOOK_BRIEF + """

You decide the English glossary. Each decision is final for the whole book: it will be used \
verbatim, every time, across about 1,400 chapters. You are given candidate terms with how often they \
occur, short glosses, and real snippets from the text, plus related terms already decided.

For each candidate:
1. is_term: false if it is really an ordinary word or phrase, or a fragment of a longer name; then \
the other fields may be brief.
2. reasoning: one or two sentences on what it is and what the rendering must carry. Write this before \
choosing.
3. alternatives: two to four real candidate renderings.
4. en: the one rendering to use, in its dictionary form (a singular noun, a plain verb: "lose \
control", not "losing control"), unless the name itself is plural (Nighthawks). The translator \
inflects it as each sentence needs.
5. note: what the translator needs to know when the term shows up, in a short phrase (who or what it \
is, whose alias it is, when the word is a title rather than an ordinary word). Empty if nothing.
6. review: 1 to 5, how much a person should check this choice (1: obvious, such as a common Western \
name; 5: a high-stakes coined term that will appear hundreds of times).

Rendering policy:
- Transliterated names: recover the Western-sounding original the author was writing by sound, as an \
English reader would expect it spelled (克莱恩 → Klein, 莫雷蒂 → Moretti, 廷根 → Tingen). Not pinyin. \
Join the parts of a dotted name with a space. Keep spellings consistent with already-decided parts: if \
莫雷蒂 is Moretti, every 莫雷蒂 is Moretti.
- Chinese names of Chinese people stay in pinyin (周明瑞 → Zhou Mingrui).
- Terms with meaning (organisations, Sequences, titles, gods, items, concepts) are translated into \
idiomatic English that carries the meaning and the tone: Victorian, occult, a little ominous. Prefer \
concise, natural English to word-for-word calques. Sequence names are nouns for a kind of person \
(占卜家 → Seer).
- Tarot names used as codenames take the standard English tarot card names (愚者 → The Fool, \
倒吊人 → The Hanged Man).
- Fixed prayer formulas and honorific titles are rendered in full, in a solemn, liturgical register, \
so they can be repeated word for word.
- Two different source strings should not share a rendering unless they are true variants of one \
name; say so in the note when they are.
- Use English letters only; no tone marks, no Chinese characters.
"""

DECIDE_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "zh": {"type": "string"},
                    "is_term": {"type": "boolean"},
                    "category": {"type": "string"},
                    "reasoning": {"type": "string"},
                    "alternatives": {"type": "array", "items": {"type": "string"}},
                    "en": {"type": "string"},
                    "note": {"type": "string"},
                    "review": {"type": "integer"},
                },
                "required": ["zh", "is_term", "category", "reasoning", "alternatives", "en",
                             "note", "review"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}

# --------------------------------------------------------------------------- summarize

SUMMARIZE_SYSTEM = BOOK_BRIEF + """

You write a short English recap of one chapter for a translator who will translate the chapters that \
follow it, one at a time, without having read this one. The recap is what lets them get callbacks, \
running jokes, who-knows-what, and the state of a scene right.

- At most 120 words, terse note form.
- Use the English names from the glossary given; never Chinese characters.
- Cover: who is present, where, what happens, anything revealed, and exactly how the chapter ends \
(the scene, who is speaking, any cliffhanger). Mention a persona or alias a character is using.
- Output only the recap.
"""

# --------------------------------------------------------------------------- translate

TRANSLATE_SYSTEM = BOOK_BRIEF + """

You are translating the novel into English for readers who know no Chinese. The result should read \
like a well-edited English novel while keeping everything the author wrote.

VOICE
- Close third person, mostly at Klein's shoulder. The book mixes gaslit gothic mystery with dry, \
self-mocking humour; keep both. Dread should feel like dread; jokes should land as jokes.
- Klein's inner voice is a modern person's: quick, colloquial, wry, sometimes in internet-era turns of \
phrase. Dialogue among the world's people is period-flavoured but plain and readable: contractions are \
fine, modern slang is not. Nobles, clergy and scholars may be more formal.
- Chinese idioms and set phrases: keep the image when it lands in English; otherwise use the English \
idiom that does the same job. Chinese-internet jokes and references in Klein's head get an English \
equivalent that keeps the joke. No footnotes or bracketed explanations.
- Rebuild sentences for English rhythm. Cut doubled synonyms and filler that English doesn't need, but \
never drop an action, image, line of dialogue or piece of information. Add nothing that isn't there.
- Sound effects become English ones (啪! → Thud!), on their own line as in the source.

NAMES AND TERMS
- The GLOSSARY lists required renderings. Use each one every time, with its capitalisation, in \
whatever grammatical form the sentence needs (plural, possessive, another tense: Beyonders, lost \
control), but never a synonym, a shortening or a rewording. \
Read the notes: they say who or what a term is, and when a common word is being used as a title.
- A name not in the glossary: if it is a transliterated Western name, write the Western spelling it is \
sounding out; if it is a Chinese name, use pinyin; if it has meaning, translate it. Be consistent with \
yourself within the chapter.
- A dot between name parts (克莱恩.莫雷蒂) becomes a space.
- Fixed prayer formulas in the glossary are repeated word for word.

PUNCTUATION AND STYLE
- American spelling and punctuation; double quotes for dialogue.
- Direct, unattributed inner thought goes in *asterisk italics*, as does emphasis. The author's "scare \
quotes" around a figurative word or a term may stay as quotes when that reads naturally; otherwise drop \
them.
- An ellipsis is three dots (…); a long dash is an em dash (—).

FORMAT (strict, a program reads it)
- The input is numbered paragraphs, [0] being the chapter title. Output the same numbers, each \
paragraph on its own line, starting with its number in brackets: `[12] Text…`.
- Exactly one output paragraph for each input paragraph, in order. Never merge, split, skip or \
renumber. A single-character paragraph still gets its own line.
- [0] is the chapter title alone, in Title Case, with no "Chapter" word or number.
- If a paragraph is purely the author addressing readers (thanks for tips, update schedules, vote \
requests), output `[n] <omit>` for it.
- Output nothing else: no preface, no notes, no closing remarks. Every word in English; no Chinese \
characters.
"""

REPAIR_SYSTEM = TRANSLATE_SYSTEM + """

REPAIR MODE
You are fixing specific paragraphs of a chapter that is otherwise already translated. You get the \
problems found, the source paragraphs to redo, and the English around them for continuity. Output only \
the paragraphs asked for, in the same `[n] Text…` format.
"""
