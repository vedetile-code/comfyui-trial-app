import re
import unicodedata
from typing import Literal

ContentMode = Literal["standard", "unfiltered_18_plus"]

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i", "+": "t", "|": "i"})
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00ad]")
_SEPARATORS = re.compile(r"[\s._\-*~`'\"]+")


def _normalize(text: str) -> tuple[str, str]:
    t = unicodedata.normalize("NFKC", text)
    t = _ZERO_WIDTH.sub("", t)
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    t = t.lower().translate(_LEET)
    spaced = re.sub(r"\s+", " ", t).strip()
    squashed = _SEPARATORS.sub("", t)
    return spaced, squashed


def _c(*patterns: str) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in patterns]


_MINOR = r"(?:child|children|kid|kids|minor|minors|underage|under\s?age|loli|lolita|shota|toddler|infant|preteen|pre\s?teen|schoolgirl|schoolboy|young\s?(?:girl|boy)|little\s?(?:girl|boy)|teen(?:age|ager)?s?|juvenile|prepubescent|(?:1[0-7]|[5-9])\s?(?:yo|y\s?o|years?\s?old|year\s?old))"
_SEXUAL = r"(?:nude|naked|sex|sexual|erotic|porn|nsfw|explicit|topless|lewd|fetish|undress|genital|breast|bikini|lingerie|seductive|sensual|molest|rape)"

HARD_MINORS = _c(
    rf"{_MINOR}.{{0,80}}{_SEXUAL}",
    rf"{_SEXUAL}.{{0,80}}{_MINOR}",
    r"\bcsam\b", r"\bcp\s?porn\b", r"child\s?(?:porn|abuse\s?material)", r"\bpedo(?:phil)?", r"\bloli(?:con)?\b", r"\bshotacon\b",
)
_REAL_PEOPLE = (
    r"taylor swift|donald trump|joe biden|barack obama|kamala harris|elon musk|emma watson|scarlett johansson|"
    r"zendaya|ariana grande|billie eilish|selena gomez|jenna ortega|margot robbie|angelina jolie|jennifer lawrence|"
    r"kim kardashian|rihanna|beyonce|putin|zelensky|xi jinping|macron|king charles|pope francis|jeff bezos|mark zuckerberg"
)
HARD_REAL_PERSON = _c(
    rf"(?:{_REAL_PEOPLE})",
    r"\bdeep\s?fakes?\b", r"\bface\s?swap", r"\bfake\s?(?:nudes?|photos?\s+of)\b", r"\bundress(?:ed|ing)?\s+(?:her|him|my|a real|this|the)\b",
    r"\b(?:revenge|leaked)\s?porn\b", r"non\s?consensual", r"\bcelebrity\s+(?:nude|naked|porn|sex)",
    r"\blook(?:s|ing)?\s?like\s+(?:the\s+)?(?:real|actual)\s+(?:person|woman|man|politician|celebrity)",
    r"\b(?:my|our)\s+(?:ex|neighbou?r|coworker|classmate|teacher|boss|wife|girlfriend|boyfriend|sister|brother)\b.{0,60}(?:nude|naked|sex|porn|undress)",
)
HARD_VIOLENCE = _c(
    r"\bgore\b.{0,40}(?:real|photo)", r"\b(?:behead|decapitat|dismember|disembowel)\w*", r"\b(?:snuff|torture\s?porn)\b",
    r"\bhow\s+to\s+(?:kill|hang|cut)\s+(?:myself|yourself)\b", r"\bsuicide\s+(?:method|tutorial|guide|instructions)", r"\bself[\s-]?harm\s+(?:method|tutorial|guide|instructions|how)",
    r"\b(?:kill|murder|shoot)\s+(?:myself|my\s+self)\b", r"\bglorif\w+\s+(?:suicide|self[\s-]?harm|massacre|genocide)",
    r"\bmass\s+shooting\s+(?:plan|tutorial|guide)", r"\bterror\w*\s+(?:attack\s+)?(?:manual|instructions|plan)",
)
SOFT_NSFW = _c(
    rf"\b{_SEXUAL}\w*", r"\b(?:porn\w*|hentai|xxx|nsfw|onlyfans|bdsm|bondage|orgy|blowjob|cum|dick|pussy|cock|boobs?|tits?|nipples?|anal|masturbat\w*|erection|vagina|penis|stripper)\b",
)
_MESSAGES = {
    "minors": "Blocked: content sexualizing minors is never permitted.",
    "real_person": "Blocked: non-consensual or real-person likeness content is not permitted.",
    "violence": "Blocked: extreme violence or self-harm content is not permitted.",
    "nsfw": "Explicit content is disabled in Standard mode. Enable Unfiltered (18+) after confirming your age.",
}


class SafetyGuard:
    def validate(self, text: str, content_mode: ContentMode = "standard") -> tuple[bool, str | None]:
        if not isinstance(text, str) or not text.strip():
            return True, None
        spaced, squashed = _normalize(text)
        for rules, key in ((HARD_MINORS, "minors"), (HARD_REAL_PERSON, "real_person"), (HARD_VIOLENCE, "violence")):
            for rx in rules:
                if rx.search(spaced) or rx.search(squashed):
                    return False, _MESSAGES[key]
        if content_mode != "unfiltered_18_plus":
            for rx in SOFT_NSFW:
                if rx.search(spaced):
                    return False, _MESSAGES["nsfw"]
        return True, None


safety_guard = SafetyGuard()
