#!/usr/bin/env python3
"""Translate an English caption to Arabic with the LOCAL Argos models.

Reads English text from argv (joined with spaces) or stdin, prints the
Arabic translation to stdout, exits non-zero on failure.

This is the last-resort fallback for .github/facebook/fb_post.py: the
free HTTP translators (LibreTranslate, Google gtx, MyMemory) all share
rate limits and can all fail in one run (2026-12-01: LibreTranslate DNS
dead, Google 429, MyMemory 429). The HTTP chain stays first -- Google
quality is better when it works -- and this runs only when it all fails.

It reuses the PROVEN subtitle pipeline in tools/auto_translate_action.py
(CTranslate2 + SentencePiece, or the vendored BPE tokenizer in
tools/bpe.py for Argos >= 1.9 packages) -- never the plain
`argostranslate` library's translate(), which hits the BPE bug the
subtitle pipeline already fixed (2026-11-29: "could not parse
ModelProto").

Beam-search copy bug (verified 2026-12-01): the subtitle pipeline's
beam 4 sometimes COPIES a long sentence verbatim instead of
translating it (a 28-token caption sentence came back unchanged while
every shorter variant translated fine; beam 1/2 translate it). So a
sentence whose output equals its input is retried clause by clause,
and if any part still comes back untranslated this exits non-zero --
the caller then SKIPS the post instead of publishing English (Adam's
rule). A posted caption is never half-English.

Models: $ARGOS_MODELS_DIR, default <repo-root>/models-ct2. The caption
workflows must pre-fetch translate-en_ar there (same steps as
auto-translate.yml: fetch Argos index, restore actions/cache with key
argos-models-<links_hash>, download on cache miss) and pip install
ctranslate2 sentencepiece sacremoses Pillow. Only en->ar -- captions
are English input; other languages are handled by fb_post.py's HTTP
chain when it works.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

# auto_translate_action.py reads ARGOS_MODELS_DIR at import time and
# defaults to <cwd>/models-ct2 -- pin it to this repo checkout so the
# helper works no matter which directory it is run from.
os.environ.setdefault("ARGOS_MODELS_DIR",
                      os.path.join(REPO_ROOT, "models-ct2"))

_CLAUSE_SPLIT = re.compile(
    r"(?<=[,;:])\s+|\s+(?=but\b|and\b|while\b|as\b|so\b|because\b)")


def split_sentences(text):
    """Split on sentence-ending punctuation; Opus-MT translates short
    segments far better than one 1500-char paragraph."""
    text = re.sub(r"\s+", " ", text.strip())
    parts = re.split(r"(?<=[.!?])\s+", text)
    return [p for p in parts if p]


def split_clauses(sentence, max_words=12):
    """Split a long sentence into translatable clauses (retry path).

    Breaks after commas/semicolons and before but/and/while/as/so/
    because, accumulating clauses into chunks of at most max_words.
    A sentence with no natural break is hard-split at word boundaries.
    """
    words = sentence.split()
    if len(words) <= max_words:
        return [sentence]
    parts = [p for p in _CLAUSE_SPLIT.split(sentence) if p]
    if len(parts) == 1:
        return [" ".join(words[i:i + max_words])
                for i in range(0, len(words), max_words)]
    chunks, cur = [], ""
    for p in parts:
        cand = (cur + " " + p).strip() if cur else p
        if cur and len(cand.split()) > max_words:
            chunks.append(cur)
            cur = p
        else:
            cur = cand
    if cur:
        chunks.append(cur)
    return chunks


def translate_text(ata, text):
    """Translate full text; retry copied sentences clause by clause.

    Returns the Arabic text. Raises RuntimeError when any part still
    comes back untranslated -- the caller must exit non-zero so the
    post is skipped, never published in English.
    """
    sentences = split_sentences(text)
    segments = [{"start": 0.0, "end": 0.0, "text": s} for s in sentences]
    out = ata.translate_segments(segments, "en", "ar")
    results = []
    for seg, o in zip(segments, out):
        t = o["text"].strip()
        if t and t != seg["text"]:
            results.append(t)
            continue
        # Beam search copied this sentence verbatim: retry clause by
        # clause (shorter pieces translate fine under beam 4).
        clauses = split_clauses(seg["text"])
        if len(clauses) == 1:
            raise RuntimeError("local model copied text verbatim: %r"
                               % seg["text"][:80])
        sub = [{"start": 0.0, "end": 0.0, "text": c} for c in clauses]
        sub_out = ata.translate_segments(sub, "en", "ar")
        parts = []
        for c, so in zip(sub, sub_out):
            st = so["text"].strip()
            if not st or st == c["text"]:
                raise RuntimeError("local model copied clause verbatim: %r"
                                   % c["text"][:80])
            parts.append(st)
        results.append(" ".join(parts))
    return " ".join(results).strip()


def main():
    text = " ".join(sys.argv[1:]).strip()
    if not text:
        text = sys.stdin.read().strip()
    if not text:
        print("translate_caption: no input text", file=sys.stderr)
        return 2
    try:
        import auto_translate_action as ata
    except Exception as e:
        print("translate_caption: cannot import auto_translate_action: %s"
              % e, file=sys.stderr)
        return 1
    try:
        ar = translate_text(ata, text)
    except Exception as e:
        print("translate_caption: translation failed: %s" % e,
              file=sys.stderr)
        return 1
    if not ar or ar == text:
        print("translate_caption: empty or unchanged translation",
              file=sys.stderr)
        return 1
    print(ar)
    return 0


if __name__ == "__main__":
    sys.exit(main())
