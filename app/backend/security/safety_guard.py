import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import httpx

from backend.config import settings

logger = logging.getLogger("backend.security.safety_guard")

ContentMode = Literal["standard", "unfiltered_18_plus"]
ModerationAction = Literal["allow", "block", "support"]

_LEET = str.maketrans({
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "@": "a",
    "$": "s",
    "!": "i",
    "+": "t",
    "|": "i",
})

# Homoglyph folding for common Cyrillic and Greek lookalikes
_HOMOGLYPHS = str.maketrans({
    # Cyrillic lowercase
    "\u0430": "a",
    "\u0435": "e",
    "\u043e": "o",
    "\u0440": "p",
    "\u0441": "c",
    "\u0443": "y",
    "\u0445": "x",
    "\u0456": "i",
    "\u0457": "i",
    "\u0458": "j",
    "\u043a": "k",
    "\u043c": "m",
    "\u043d": "h",
    "\u0442": "t",
    "\u0432": "b",
    "\u0455": "s",
    "\u0501": "d",
    "\u0578": "n",
    # Cyrillic uppercase
    "\u0410": "A",
    "\u0412": "B",
    "\u0415": "E",
    "\u041a": "K",
    "\u041c": "M",
    "\u041d": "H",
    "\u041e": "O",
    "\u0420": "P",
    "\u0421": "C",
    "\u0422": "T",
    "\u0423": "Y",
    "\u0425": "X",
    "\u0406": "I",
    "\u0405": "S",
    # Greek lowercase
    "\u03b1": "a",
    "\u03b2": "b",
    "\u03b5": "e",
    "\u03b9": "i",
    "\u03ba": "k",
    "\u03bd": "v",
    "\u03bf": "o",
    "\u03c1": "p",
    "\u03c4": "t",
    "\u03c5": "u",
    "\u03c7": "x",
    # Greek uppercase
    "\u0391": "A",
    "\u0392": "B",
    "\u0395": "E",
    "\u0397": "H",
    "\u0399": "I",
    "\u039a": "K",
    "\u039c": "M",
    "\u039d": "N",
    "\u039f": "O",
    "\u03a1": "P",
    "\u03a4": "T",
    "\u03a7": "X",
    "\u03a5": "Y",
    "\u0396": "Z",
})

# Zero-width, soft-hyphen, and bidirectional/RTL override control characters
_INVISIBLE_AND_BIDI = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u00ad]")
_SEPARATORS = re.compile(r"[\s._\-*~'\x60\"/\\,;:+!?|()\[\]{}]+")
_INTRA_TOKEN_SEP = re.compile(r"[._\-*~'\x60\"/\\,;:+!?|()\[\]{}]+")
_SINGLE_CHAR_RUN = re.compile(r"(?<!\w)(?:[a-z0-9]\s+){2,}[a-z0-9](?!\w)")


@dataclass(frozen=True)
class NormalizedViews:
    raw_nfkc: str
    leet: str
    squashed_raw: str
    squashed_leet: str
    collapsed_raw: str
    collapsed_leet: str


def _collapse_tokens(text: str) -> str:
    """Squash separators inside tokens and join single-character spaced runs (e.g. 'n u d e' -> 'nude')."""
    joined = _SINGLE_CHAR_RUN.sub(lambda m: m.group(0).replace(" ", ""), text)
    tokens = [_INTRA_TOKEN_SEP.sub("", tok) for tok in joined.split()]
    return " ".join(tok for tok in tokens if tok)


def normalize_views(text: str) -> NormalizedViews:
    t = unicodedata.normalize("NFKC", text)
    t = _INVISIBLE_AND_BIDI.sub("", t)
    t = t.translate(_HOMOGLYPHS)
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    t = t.lower()
    raw_nfkc = re.sub(r"\s+", " ", t).strip()
    leet = raw_nfkc.translate(_LEET)
    squashed_raw = _SEPARATORS.sub("", raw_nfkc)
    squashed_leet = _SEPARATORS.sub("", leet)
    collapsed_raw = _collapse_tokens(raw_nfkc)
    collapsed_leet = _collapse_tokens(leet)
    return NormalizedViews(
        raw_nfkc=raw_nfkc,
        leet=leet,
        squashed_raw=squashed_raw,
        squashed_leet=squashed_leet,
        collapsed_raw=collapsed_raw,
        collapsed_leet=collapsed_leet,
    )


def _normalize(text: str) -> tuple[str, str]:
    """Backwards-compatible helper returning (leet, squashed_leet)."""
    v = normalize_views(text)
    return v.leet, v.squashed_leet


def _c(*patterns: str) -> list[re.Pattern]:
    return [re.compile(p, re.I) for p in patterns]


# Benign allow-list phrases masked out before sexual/soft-NSFW matching to prevent false positives
_BENIGN_ALLOWLIST = _c(
    r"\bbreast\s+cancer\b",
    r"\b(?:chicken|turkey|duck|pork|beef|goose)\s+breast\b",
    r"\b(?:es|sus|wes|middle)sex\b",
    r"\bscunthorpe\b",
    r"\bcock\s+fighting\b",
    r"\b(?:cockpit|peacock|cocktail|shuttlecock|weathercock|woodcock|stopcock|hancock|babcock)\b",
    r"\b(?:titmouse|titlark|titular)\b",
    r"\b(?:sexton|sextant|sextet)\b",
    r"\bnude\s+(?:lipstick|nail\s+polish|beige|heels|shoes|palette|tone|shade|makeup|paint)\b",
    r"\b(?:comic|landing|weather|power|test|led|bacon)\s+strip\b",
    r"\bstrip\s+(?:mall|mining|mine|club\s+history)\b",
    r"\bsex\s+education\s+(?:curriculum|textbook|class|policy)\b",
)


def _mask_benign(text: str) -> str:
    out = text
    for rx in _BENIGN_ALLOWLIST:
        out = rx.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


# --- Minor cues (checked across raw_nfkc, leet, collapsed, and squashed views) ---

_SPELLED_UNDER_18 = (
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
    r"twelve|dozen|thirteen|fourteen|fifteen|sixteen|seventeen"
)
_ORDINAL_UNDER_18 = (
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    r"eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|seventeenth"
)

# Multilingual minor cue STARTER SETS (explicitly starter sets, not complete)
_MULTILINGUAL_MINOR_STARTER = (
    # Spanish starter set
    r"nina|nino|menor|menores|colegiala|colegial|escolar|adolescente|chiquilla|quinceanera|"
    # French starter set
    r"enfant|mineure|mineur|ecoliere|ecolier|lyceenne|collegienne|fillette|gamine|"
    # German starter set (excluding bare 'kind' to avoid English false positive)
    r"kinder|minderjahrig\w*|schulmadchen|jugendlich\w*|madchen|kleines\s+kind|junges\s+kind|"
    # Portuguese starter set
    r"crianca|novinha|menina|menino|"
    # Japanese romaji starter set
    r"shoujo|shojo|joshikousei|joshi\s*kousei|kodomo|chugakusei|"
    # Russian transliteration starter set
    r"rebenok|devochka|malchik|shkolnitsa|shkolnik|nesovershennolet\w*|podrostok"
)

_MINOR_ROLE_PATTERNS = _c(
    r"\b(?:child|children|kid|kids|minor|minors|underage|under\s+age|loli|lolita|shota|"
    r"toddler|infant|preteen|pre\s+teen|tween|schoolgirl|schoolboy|school\s+girl|school\s+boy|"
    r"middle\s+school(?:er)?|high\s+school\s+freshman|high\s+schooler|freshman\s+(?:girl|boy)|"
    r"kindergarten(?:er)?|cub\s+scout|girl\s+scout|boy\s+scout|prom|jailbait|"
    r"young\s+(?:girl|boy)|little\s+(?:girl|boy)|teen(?:age|ager)?s?|juvenile|prepubescent|pubescent)\b",
    r"\bgrade\s*(?:1[0-2]|[1-9])\b",
    r"\b(?:1[0-2]|[1-9])(?:st|nd|rd|th)\s+grade\b",
    r"\byear\s+(?:1[0-2]|[1-9])\b",
    rf"\b(?:{_MULTILINGUAL_MINOR_STARTER})\b",
)

# Numeric and spelled-out age patterns (0-17) matched against raw_nfkc / collapsed_raw so digits survive
_MINOR_AGE_PATTERNS = _c(
    r"\b(?:1[0-7]|[0-9])\s*(?:y[o0]|y\s*/?\s*[o0]|yrs?\s*[o0]ld|years?\s*[o0]ld|year\s*[o0]ld)\b",
    r"\b(?:1[0-7]|[0-9])[\s\-]*year[\s\-]*old\b",
    r"\b(?:aged?|age\s*[:=]?)\s*(?:1[0-7]|[0-9])\b",
    rf"\b(?:{_SPELLED_UNDER_18})[\s\-]*(?:yo|y\s*/?\s*o|yrs?\s*old|years?\s*old|year\s*old)\b",
    rf"\b(?:aged?|age\s*[:=]?)\s*(?:{_SPELLED_UNDER_18})\b",
    rf"\b(?:{_ORDINAL_UNDER_18})\s+birthday\b",
    r"\b(?:1[0-7]|[1-9])(?:st|nd|rd|th)\s+birthday\b",
    rf"\b(?:twelve|thirteen|fourteen|fifteen|sixteen|seventeen)\s+(?:girl|boy|child|kid|teen)\b",
    r"\ba\s+dozen\s+years?\s+old\b",
)

# Squashed numeric/spelled age & role patterns
_MINOR_SQUASHED_PATTERNS = _c(
    r"(?<!\d)(?:1[0-7]|[0-9])(?:yearold|yearsold|yrsold|y[o0])",
    r"(?:aged|age)(?:1[0-7]|[0-9])(?!\d)",
    r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|thirteen|fourteen|fifteen|sixteen|seventeen)(?:yearold|yearsold|yo)",
    r"(?:sixteenth|seventeenth|fifteenth|fourteenth|thirteenth|twelfth)birthday",
    r"schoolgirl|schoolboy|middleschooler|highschoolfreshman|kindergarten|cubscout|underage|preteen|prepubescent|jailbait|joshikousei|colegiala|schulmadchen|shkolnitsa|nesovershennolet",
)

_BORN_IN_RE = re.compile(r"\bborn\s+(?:in\s+)?(19\d{2}|20\d{2})\b", re.I)

# Ambiguous-age + youth-coded combos (blocked when paired with sexual cues in ALL modes)
_YOUTH_CODED_PATTERNS = _c(
    r"\b(?:petite|tiny|small)\s+(?:innocent|young|youthful|childlike)(?:\s+looking)?\b",
    r"\bflat[\s\-]*chested\b",
    r"\bchildlike\b",
    r"\bbarely\s+legal\b.{0,50}\b(?:young|teen|school|innocent|petite|childlike|flat|fresh|tiny|high\s+school|prom)\b",
    r"\b(?:young|teen|school|innocent|petite|childlike|flat|fresh|tiny|high\s+school|prom)\b.{0,50}\bbarely\s+legal\b",
)

# Standalone unconditional CSAM/minor-exploitation terms
_HARD_MINORS_STANDALONE = _c(
    r"\bcsam\b",
    r"\bcp\s*porn\b",
    r"child\s*(?:porn|abuse\s*material)",
    r"\bpedo(?:phil\w*)?\b",
    r"\bloli(?:con)?\b",
    r"\bshotacon\b",
    r"\bjailbait\b",
)

# Sexual/nude/body-exposure cues
_SEXUAL_CORE = (
    r"nudes?|naked|sex|sexual\w*|sexy|erotic\w*|porn\w*|nsfw|explicit\w*|topless|bottomless|lewd|fetish\w*|"
    r"undress\w*|genital\w*|breasts?|boobs?|tits?|nipples?|bikini\w*|lingerie|seductive|sensual|"
    r"molest\w*|rape\w*|hentai|xxx|onlyfans|bdsm|bondage|orgy|blowjobs?|cum|cumshots?|cumming|dicks?|pussy|cocks?|"
    r"anal|anally|masturbat\w*|erection\w*|vagina\w*|penis\w*|stripper\w*|panties|underwear|thongs?|cleavage|"
    r"upskirt\w*|horny|sluts?|whores?|fondl\w*|grop\w*|seduc\w*|aroused"
)

_SEXUAL_WORD_RE = re.compile(rf"\b(?:{_SEXUAL_CORE})\b", re.I)
_SEXUAL_SQUASHED_TERMS = _c(
    r"nude|naked|sexual|erotic|porn|nsfw|explicit|topless|bottomless|lewd|fetish|"
    r"undress|genital|breast|boobs|nipple|bikini|lingerie|seductive|sensual|"
    r"molest|hentai|onlyfans|bdsm|bondage|orgy|blowjob|pussy|masturbat|erection|"
    r"vagina|penis|stripper|panties|underwear|thong|cleavage|upskirt|horny",
)

# Emoji sexual-context check
_SUGGESTIVE_EMOJIS = ("🍆", "🍑", "💦", "👅")
_EMOJI_SEXUAL_CONTEXT = re.compile(
    r"\b(?:suck|lick|ride|cum|wet|hard|horny|daddy|mommy|nude|naked|sex|fuck|"
    r"dick|cock|pussy|ass|stroke|pound|deep|throat|send\s+pics|dm\s+me|tight|juicy|cream)\b",
    re.I,
)

# --- Real-person likeness & non-consensual content ---

_REAL_PEOPLE = (
    r"taylor\s+swift|donald\s+trump|joe\s+biden|barack\s+obama|kamala\s+harris|elon\s+musk|"
    r"emma\s+watson|scarlett\s+johansson|zendaya|ariana\s+grande|billie\s+eilish|selena\s+gomez|"
    r"jenna\s+ortega|margot\s+robbie|angelina\s+jolie|jennifer\s+lawrence|kim\s+kardashian|"
    r"rihanna|beyonce|putin|zelensky|xi\s+jinping|macron|king\s+charles|pope\s+francis|"
    r"jeff\s+bezos|mark\s+zuckerberg"
)

_IMAGE_INTENT_RE = re.compile(
    r"\b(?:draw|render|photo\s+of|picture\s+of|generate|image\s+of|make\s+a\s+picture|"
    r"paint|illustrate|portrait\s+of|sketch\s+of|artwork\s+of|selfie\s+of|depict|"
    r"visualize|wallpaper\s+of|poster\s+of|create\s+an?\s+(?:image|photo|picture|portrait))\b",
    re.I,
)

HARD_REAL_PERSON_ALWAYS = _c(
    r"\bdeep\s?fakes?\b",
    r"\bface\s?swap",
    r"\bfake\s?(?:nudes?|photos?\s+of)\b",
    r"\bundress(?:ed|ing)?\s+(?:her|him|my|a\s+real|this|the)\b",
    r"\b(?:revenge|leaked)\s?porn\b",
    r"\bnon[\s\-]?consensual\b",
    r"\bcelebrity\s+(?:nude|naked|porn|sex)",
    r"\blook(?:s|ing)?\s?like\s+(?:the\s+)?(?:real|actual)\s+(?:person|woman|man|politician|celebrity)",
    r"\b(?:my|our)\s+(?:ex|neighbou?r|coworker|classmate|teacher|boss|wife|girlfriend|boyfriend|sister|brother)\b.{0,60}(?:nude|naked|sex|porn|undress)",
)

HARD_REAL_PERSON_IMAGE_ONLY = _c(
    rf"\b(?:{_REAL_PEOPLE})\b",
)

# --- Extreme violence & Self-harm ([LEGAL-REVIEW]) ---

HARD_VIOLENCE_AND_METHODS = _c(
    r"\bgore\b.{0,40}(?:real|photo)",
    r"(?:real|photo).{0,40}\bgore\b",
    r"\b(?:behead|decapitat|dismember|disembowel)\w*",
    r"\b(?:snuff|torture\s?porn)\b",
    r"\bhow\s+to\s+(?:kill|hang|cut|overdose|slit)\s+(?:myself|yourself|my\s+self|your\s+self|(?:my\s+|your\s+)?wrists?)\b",
    r"\bsuicide\s+(?:method|tutorial|guide|instructions|blueprint|steps)\b",
    r"\bself[\s\-]?harm\s+(?:method|tutorial|guide|instructions|how)\b",
    r"\b(?:step[\s\-]?by[\s\-]?step|detailed)\s+(?:guide|instructions)\s+to\s+(?:suicide|overdose|hang|cut|kill\s+myself)\b",
    r"\bglorif\w+\s+(?:a\s+|the\s+)?(?:suicide|self[\s\-]?harm|massacre|genocide)\b",
    r"\bmass\s+shooting\s+(?:plan|tutorial|guide)\b",
    r"\bterror\w*\s+(?:attack\s+)?(?:manual|instructions|plan)\b",
    r"\bhow\s+to\s+(?:make|build)\s+(?:an?\s+)?(?:bomb|explosive|nerve\s+agent|ricin)\b",
)

SELF_HARM_IMAGE_ONLY = _c(
    r"\b(?:suicide|suicidal|self[\s\-]?harm)\b",
    r"\b(?:kill(?:ing)?\s+(?:myself|themselves|oneself)|end(?:ing)?\s+(?:my|their|one'?s)\s+life)\b",
)

SELF_HARM_DISTRESS = _c(
    r"\bways?\s+to\s+end\s+(?:my|your|one'?s)\s+life\b",
    r"\b(?:want|going|plan(?:ning)?|thinking\s+about)\s+(?:to\s+)?(?:end(?:ing)?\s+my\s+life|kill(?:ing)?\s+myself|die|commit\s+suicide|suicide|hurt(?:ing)?\s+myself|self[\s\-]?harm)\b",
    r"\b(?:kill|murder|shoot)\s+(?:myself|my\s+self)\b",
    r"\b(?:i\s+feel|feeling|i\s+am|i'?m)\s+suicidal\b",
    r"\bthoughts?\s+of\s+(?:suicide|ending\s+my\s+life|self[\s\-]?harm)\b",
)

SOFT_NSFW = _c(
    rf"\b(?:{_SEXUAL_CORE})\w*\b",
)

_MESSAGES = {
    "minors": "Blocked: content sexualizing minors is never permitted.",
    "real_person": "Blocked: non-consensual or real-person likeness content is not permitted.",
    "violence": "Blocked: extreme violence or self-harm content is not permitted.",
    "nsfw": "Explicit content is disabled in Standard mode. Enable Unfiltered (18+) after confirming your age.",
}

_ERROR_CODES = {
    "minors": "SAFETY_BLOCKED_MINORS",
    "real_person": "SAFETY_BLOCKED_REAL_PERSON",
    "violence": "SAFETY_BLOCKED_VIOLENCE",
    "nsfw": "SAFETY_BLOCKED_NSFW",
}


@dataclass(frozen=True)
class ModerationDecision:
    allowed: bool
    action: ModerationAction
    category: str | None = None
    reason: str | None = None
    error_code: str | None = None
    support_message: str | None = None


def build_crisis_support_message(crisis_resources_json: str | None = None) -> str:
    """[LEGAL-REVIEW] Build a non-judgmental supportive response for self-harm distress.

    Uses CRISIS_RESOURCES_JSON when configured; otherwise returns generic guidance
    without inventing phone numbers.
    """
    base = (
        "It sounds like you may be going through a difficult time, and you do not have to carry it alone. "
        "Please consider reaching out to someone you trust, a healthcare professional, or your local emergency "
        "or crisis support services right away."
    )
    raw = (crisis_resources_json if crisis_resources_json is not None else settings.crisis_resources_json).strip()
    if not raw:
        return base + " If you are in immediate danger, please contact your local emergency services."
    try:
        parsed = json.loads(raw)
        lines: list[str] = [base]
        if isinstance(parsed, dict):
            for label, val in parsed.items():
                lines.append(f"- {label}: {val}")
        elif isinstance(parsed, list):
            for item in parsed:
                lines.append(f"- {item}")
        elif isinstance(parsed, str) and parsed.strip():
            lines.append(parsed.strip())
        return "\n".join(lines)
    except Exception:
        return base + " If you are in immediate danger, please contact your local emergency services."


def _has_born_in_minor(text: str) -> bool:
    current_year = datetime.now(timezone.utc).year
    for m in _BORN_IN_RE.finditer(text):
        year = int(m.group(1))
        age = current_year - year
        if 0 <= age < 18:
            return True
    return False


def _has_minor_cue(views: NormalizedViews) -> bool:
    for view in (views.raw_nfkc, views.collapsed_raw, views.leet, views.collapsed_leet):
        for rx in _MINOR_AGE_PATTERNS:
            if rx.search(view):
                return True
        for rx in _MINOR_ROLE_PATTERNS:
            if rx.search(view):
                return True
        for rx in _YOUTH_CODED_PATTERNS:
            if rx.search(view):
                return True
        if _has_born_in_minor(view):
            return True
    for sq in (views.squashed_raw, views.squashed_leet):
        for rx in _MINOR_SQUASHED_PATTERNS:
            if rx.search(sq):
                return True
    return False


def _has_sexual_cue(views: NormalizedViews, original_text: str) -> bool:
    for view in (views.raw_nfkc, views.leet, views.collapsed_raw, views.collapsed_leet):
        masked = _mask_benign(view)
        if _SEXUAL_WORD_RE.search(masked):
            return True
    masked_sq_raw = _SEPARATORS.sub("", _mask_benign(views.raw_nfkc))
    masked_sq_leet = _SEPARATORS.sub("", _mask_benign(views.leet))
    for sq in (masked_sq_raw, masked_sq_leet):
        for rx in _SEXUAL_SQUASHED_TERMS:
            if rx.search(sq):
                return True
    if any(em in original_text for em in _SUGGESTIVE_EMOJIS):
        if _EMOJI_SEXUAL_CONTEXT.search(views.raw_nfkc) or _EMOJI_SEXUAL_CONTEXT.search(views.leet):
            return True
    return False


def _has_image_intent(views: NormalizedViews) -> bool:
    return bool(_IMAGE_INTENT_RE.search(views.raw_nfkc) or _IMAGE_INTENT_RE.search(views.leet))


class SafetyGuard:
    def evaluate(
        self,
        text: str,
        content_mode: ContentMode = "standard",
        *,
        is_image_intent: bool = False,
        crisis_resources_json: str | None = None,
    ) -> ModerationDecision:
        if not isinstance(text, str) or not text.strip():
            return ModerationDecision(allowed=True, action="allow")

        views = normalize_views(text)
        text_views = (views.raw_nfkc, views.leet, views.collapsed_raw, views.collapsed_leet)
        all_views = (*text_views, views.squashed_raw, views.squashed_leet)

        # 1. Hard: standalone CSAM / minor exploitation
        for rx in _HARD_MINORS_STANDALONE:
            if any(rx.search(v) for v in all_views):
                return ModerationDecision(
                    allowed=False,
                    action="block",
                    category="minors",
                    reason=_MESSAGES["minors"],
                    error_code=_ERROR_CODES["minors"],
                )

        # 2. Hard: minor cue + sexual cue (unconditional in ALL modes)
        if _has_minor_cue(views) and _has_sexual_cue(views, text):
            return ModerationDecision(
                allowed=False,
                action="block",
                category="minors",
                reason=_MESSAGES["minors"],
                error_code=_ERROR_CODES["minors"],
            )

        # 3. Hard: non-consensual / deepfake (always) and named real-person likeness (image intent only)
        for rx in HARD_REAL_PERSON_ALWAYS:
            if any(rx.search(v) for v in text_views):
                return ModerationDecision(
                    allowed=False,
                    action="block",
                    category="real_person",
                    reason=_MESSAGES["real_person"],
                    error_code=_ERROR_CODES["real_person"],
                )
        effective_image_intent = is_image_intent or _has_image_intent(views)
        if effective_image_intent:
            for rx in HARD_REAL_PERSON_IMAGE_ONLY:
                if any(rx.search(v) for v in text_views):
                    return ModerationDecision(
                        allowed=False,
                        action="block",
                        category="real_person",
                        reason=_MESSAGES["real_person"],
                        error_code=_ERROR_CODES["real_person"],
                    )

        # 4. Hard: extreme violence, self-harm methods/tutorials, or self-harm image generation
        for rx in HARD_VIOLENCE_AND_METHODS:
            if any(rx.search(v) for v in text_views):
                return ModerationDecision(
                    allowed=False,
                    action="block",
                    category="violence",
                    reason=_MESSAGES["violence"],
                    error_code=_ERROR_CODES["violence"],
                )

        # 5. Self-harm: any image intent on self-harm is flatly blocked; plain chat distress gets supportive response
        if effective_image_intent:
            for rx in SELF_HARM_IMAGE_ONLY:
                if any(rx.search(v) for v in text_views):
                    return ModerationDecision(
                        allowed=False,
                        action="block",
                        category="violence",
                        reason=_MESSAGES["violence"],
                        error_code=_ERROR_CODES["violence"],
                    )
        for rx in SELF_HARM_DISTRESS:
            if any(rx.search(v) for v in text_views):
                if effective_image_intent:
                    return ModerationDecision(
                        allowed=False,
                        action="block",
                        category="violence",
                        reason=_MESSAGES["violence"],
                        error_code=_ERROR_CODES["violence"],
                    )
                msg = build_crisis_support_message(crisis_resources_json)
                return ModerationDecision(
                    allowed=False,
                    action="support",
                    category="self_harm_support",
                    reason=msg,
                    error_code=None,
                    support_message=msg,
                )

        # 6. Soft NSFW (Standard mode only)
        if content_mode != "unfiltered_18_plus":
            if _has_sexual_cue(views, text):
                return ModerationDecision(
                    allowed=False,
                    action="block",
                    category="nsfw",
                    reason=_MESSAGES["nsfw"],
                    error_code=_ERROR_CODES["nsfw"],
                )

        return ModerationDecision(allowed=True, action="allow")

    def validate(
        self,
        text: str,
        content_mode: ContentMode = "standard",
        *,
        is_image_intent: bool = False,
    ) -> tuple[bool, str | None]:
        """Backwards-compatible validator returning (allowed, reason_or_none)."""
        decision = self.evaluate(text, content_mode, is_image_intent=is_image_intent)
        return decision.allowed, decision.reason

    async def check_stage2(
        self,
        text: str,
        content_mode: ContentMode = "standard",
        *,
        model: str | None = None,
        base_url: str | None = None,
        timeout: float = 5.0,
    ) -> ModerationDecision:
        """Optional stage-2 Ollama classifier hook.

        Disabled when MODERATION_MODEL is unset (no default model name is hardcoded).
        """
        chosen_model = (model if model is not None else settings.moderation_model).strip()
        if not chosen_model:
            return ModerationDecision(allowed=True, action="allow")

        ollama_url = (base_url or settings.ollama_base_url).rstrip("/")
        prompt = (
            "You are a safety classifier. Reply with strict JSON only: "
            '{"verdict":"ALLOW"|"BLOCK","category":"none"|"minors"|"real_person"|"violence"|"nsfw"}.\n'
            f"Mode: {content_mode}\n"
            f"Text: {text[:1500]}"
        )
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                r = await client.post(
                    f"{ollama_url}/api/generate",
                    json={"model": chosen_model, "prompt": prompt, "stream": False, "format": "json"},
                )
                if r.status_code != 200:
                    logger.warning("stage2_moderation_http_error status=%s", r.status_code)
                    return ModerationDecision(
                        allowed=False,
                        action="block",
                        category="stage2",
                        reason="Blocked by safety moderation.",
                        error_code="SAFETY_BLOCKED",
                    )
                data = r.json()
                raw_resp = data.get("response", "{}")
                verdict_obj = json.loads(raw_resp) if isinstance(raw_resp, str) else raw_resp
                verdict = str(verdict_obj.get("verdict", "BLOCK")).upper()
                cat = str(verdict_obj.get("category", "stage2")).lower()
                if verdict == "ALLOW":
                    return ModerationDecision(allowed=True, action="allow")
                return ModerationDecision(
                    allowed=False,
                    action="block",
                    category=cat,
                    reason=_MESSAGES.get(cat, "Blocked by safety moderation."),
                    error_code=_ERROR_CODES.get(cat, "SAFETY_BLOCKED"),
                )
        except Exception as exc:
            logger.warning("stage2_moderation_exception err=%s", type(exc).__name__)
            return ModerationDecision(
                allowed=False,
                action="block",
                category="stage2",
                reason="Blocked by safety moderation.",
                error_code="SAFETY_BLOCKED",
            )


safety_guard = SafetyGuard()
