"""Pure helpers for turning API v2 score objects into text."""

from __future__ import annotations

import re
from datetime import datetime

RULESETS = ("osu", "taiko", "fruits", "mania")
RULESET_LABELS = ("osu!", "osu!taiko", "osu!catch", "osu!mania")

GRADE_LABELS = {
    "XH": "SSH",
    "X": "SS",
    "SH": "SH",
    "S": "S",
    "A": "A",
    "B": "B",
    "C": "C",
    "D": "D",
    "F": "F",
}

# Optional custom emojis per grade (e.g. {"X": "<:rankX:1234>"}), set from GRADE_EMOJIS
GRADE_EMOJIS: dict[str, str] = {}

GRADE_COLORS = {
    "XH": 0xC0C0C0,
    "X": 0xFFD700,
    "SH": 0xC0C0C0,
    "S": 0xFFD700,
    "A": 0x88DA20,
    "B": 0x3B8BE0,
    "C": 0xA040E0,
    "D": 0xE04040,
    "F": 0x555555,
}

# Hit statistics shown per ruleset, in display order
_HIT_KEYS = {
    0: ("great", "ok", "meh", "miss"),                          # 300/100/50/miss
    1: ("great", "ok", "miss"),                                 # great/good/miss
    2: ("great", "large_tick_hit", "small_tick_hit", "miss"),   # fruits/drops/droplets/miss
    3: ("perfect", "great", "good", "ok", "meh", "miss"),       # 320/300/200/100/50/miss
}

_DEFAULT_RATES = {"DT": 1.5, "NC": 1.5, "HT": 0.75, "DC": 0.75}

# Beatmap links in every form osu!, Bathbot, owo and players post them. ("map" | "set", pattern)
_LINK_PATTERNS = [
    ("map", re.compile(r"(?:osu|old)\.ppy\.sh/beatmapsets/\d+/?#\w+/(\d+)")),
    ("map", re.compile(r"(?:osu|old)\.ppy\.sh/(?:b|beatmaps)/(\d+)")),
    ("map", re.compile(r"(?:osu|old)\.ppy\.sh/p/beatmap\?b=(\d+)")),
    # a mapset without a difficulty (e.g. osu.ppy.sh/s/39804 or /beatmapsets/39804/discussion)
    ("set", re.compile(r"(?:osu|old)\.ppy\.sh/(?:s|beatmapsets)/(\d+)(?!\d|/?#\w+/\d)")),
]


def load_grade_emojis(raw: str) -> None:
    """Parse "X=<:rankX:123>,S=<:rankS:456>" into GRADE_EMOJIS."""
    for pair in raw.split(","):
        grade_, _, emoji = pair.partition("=")
        if grade_.strip() and emoji.strip():
            GRADE_EMOJIS[grade_.strip().upper()] = emoji.strip()


def parse_beatmap_arg(text: str) -> tuple[str, int] | None:
    """Beatmap ID or link -> ("map", beatmap id) or ("set", mapset id)."""
    text = text.strip()
    if text.isdigit():
        return "map", int(text)
    return find_beatmap_in_text(text)


def find_beatmap_in_text(text: str | None) -> tuple[str, int] | None:
    """The first beatmap/mapset link in some text."""
    if not text:
        return None
    found = []
    for kind, pattern in _LINK_PATTERNS:
        m = pattern.search(text)
        if m:
            found.append((m.start(), kind, int(m.group(1))))
    if not found:
        return None
    _, kind, ref_id = min(found)
    return kind, ref_id


def message_texts(msg) -> list[str]:
    """All text in a message where a beatmap link could be: content, embeds, components
    (Components V2 messages keep everything there instead of in embeds) and forwarded messages."""
    texts = [msg.content]
    for embed in msg.embeds:
        texts += embed_texts(embed)
    for component in getattr(msg, "components", None) or []:
        texts += component_texts(component)
    for snapshot in getattr(msg, "message_snapshots", None) or []:
        texts += message_texts(snapshot)
    return [t for t in texts if t]


def component_texts(component) -> list[str]:
    texts = [getattr(component, attr, None) for attr in ("content", "url", "label")]
    children = list(getattr(component, "children", None) or [])
    for attr in ("accessory", "component"):
        if getattr(component, attr, None) is not None:
            children.append(getattr(component, attr))
    for child in children:
        texts += component_texts(child)
    return [t for t in texts if isinstance(t, str) and t]


def embed_texts(embed) -> list[str]:
    """Everywhere a bot might put a beatmap link in an embed, most telling first."""
    texts = [embed.url, embed.author.url, embed.title, embed.description]
    for field in embed.fields:
        texts += [field.name, field.value]
    texts.append(embed.footer.text)
    return [t for t in texts if t]


def ruleset_name(score: dict) -> str:
    rid = score.get("ruleset_id", 0)
    return RULESETS[rid] if 0 <= rid < len(RULESETS) else "osu"


def ruleset_label(score: dict) -> str:
    return RULESET_LABELS[RULESETS.index(ruleset_name(score))]


def is_lazer(score: dict) -> bool:
    return bool(score.get("build_id"))


def grade(score: dict) -> str:
    return "F" if not score.get("passed", True) else score.get("rank", "F")


def grade_str(g: str) -> str:
    return GRADE_EMOJIS.get(g) or f"**{GRADE_LABELS.get(g, g)}**"


def flag(country_code: str | None) -> str:
    """"PL" -> 🇵🇱"""
    if not country_code or len(country_code) != 2 or not country_code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in country_code.upper())


def _mods(score: dict) -> dict[str, dict]:
    """acronym -> settings"""
    out = {}
    for mod in score.get("mods", []):
        if isinstance(mod, str):  # legacy format, just in case
            out[mod] = {}
        else:
            out[mod.get("acronym", "?")] = mod.get("settings") or {}
    return out


def mods_str(score: dict) -> str:
    parts = []
    for acronym, settings in _mods(score).items():
        if acronym == "CL" and not is_lazer(score):  # every stable score is "classic"
            continue
        if "speed_change" in settings:
            acronym += f"({settings['speed_change']:g}x)"
        parts.append(acronym)
    return "+" + "".join(parts) if parts else "+NM"


# Mods that imply another one when filtering (NC is DT with pitch, PF is SD that also fails on non-SS)
_IMPLIED_MODS = {"NC": "DT", "PF": "SD"}


def parse_mods_filter(text: str) -> tuple[set[str], bool] | None:
    """"HDDT" -> ({"HD", "DT"}, False) (contains), "HDDT!" -> exact, "NM" -> no mods. None if invalid."""
    text = text.strip().upper().lstrip("+")
    exact = text.endswith("!")
    text = text.rstrip("!")
    if text == "NM":
        return set(), True
    if not text or len(text) % 2 or not text.isalnum():
        return None
    return {text[i:i + 2] for i in range(0, len(text), 2)}, exact


def mods_match(score: dict, wanted: set[str], exact: bool) -> bool:
    have = {a for a in _mods(score) if a != "CL"}
    if exact:
        return have == wanted
    have |= {_IMPLIED_MODS[a] for a in have if a in _IMPLIED_MODS}
    return wanted <= have


def clock_rate(score: dict) -> float:
    for acronym, settings in _mods(score).items():
        if acronym in _DEFAULT_RATES:
            return float(settings.get("speed_change", _DEFAULT_RATES[acronym]))
    return 1.0


def hit_counts(score: dict) -> str:
    stats = score.get("statistics") or {}
    keys = _HIT_KEYS.get(score.get("ruleset_id", 0), _HIT_KEYS[0])
    return "{" + "/".join(str(stats.get(k, 0)) for k in keys) + "}"


_BASIC_RESULTS = ("perfect", "great", "good", "ok", "meh", "miss")


def display_score(score: dict) -> int:
    """Classic-style score, like stable or lazer's "classic" scoring display."""
    # Stable scores keep their real classic score in legacy_total_score; lazer scores have 0 there.
    if score.get("legacy_total_score"):
        return score["legacy_total_score"]
    total = score.get("total_score") or 0
    objects = sum((score.get("maximum_statistics") or {}).get(k, 0) for k in _BASIC_RESULTS)
    if not objects:
        return total
    return classic_score(score.get("ruleset_id", 0), total, objects)


def classic_score(ruleset_id: int, standardised: int, objects: int) -> int:
    """lazer's standardised -> classic conversion (osu.Game ScoreInfoExtensions.convertStandardisedToClassic)."""
    if ruleset_id == 0:
        return round((objects**2 * 32.57 + 100000) * standardised / 1_000_000)
    if ruleset_id == 1:
        return round((objects * 1109 + 100000) * standardised / 1_000_000)
    if ruleset_id == 2:
        # lazer does integer division here (long / long), keep it so the numbers match the game
        return round((standardised // 1_000_000 * objects) ** 2 * 21.62 + standardised / 10)
    return standardised  # mania has no classic conversion


def score_pp(score: dict, calc: dict) -> float | None:
    """The API's pp when it has one (ranked passes), otherwise our own calculation."""
    pp = score.get("pp")
    return pp if pp is not None else calc.get("pp")


def pp_str(pp: float | None, pp_max: float | None) -> str:
    current = f"{pp:,.2f}" if pp is not None else "—"
    return f"**{current}**/{pp_max:,.2f}PP" if pp_max is not None else f"**{current}pp**"


def combo_str(score: dict, map_max_combo: int | None) -> str:
    combo = score.get("max_combo", 0)
    return f"**x{combo:,}**/{map_max_combo:,}" if map_max_combo else f"**x{combo:,}**"


def is_fc(score: dict, map_max_combo: int | None) -> bool:
    if not score.get("passed", True) or (score.get("statistics") or {}).get("miss"):
        return False
    if score.get("is_perfect_combo") or score.get("legacy_perfect"):
        return True
    return bool(map_max_combo) and score.get("max_combo", 0) >= map_max_combo


def if_fc_str(calc: dict) -> str:
    acc = calc.get("fc_acc")
    return f"{calc['pp_fc']:,.2f}pp" + (f" for {acc:.2f}%" if acc is not None else "") + " FC"


def pp_full(score: dict, calc: dict) -> str:
    """pp/max pp, plus "(if-FC pp)" when the play wasn't a full combo."""
    text = pp_str(score_pp(score, calc), calc.get("pp_max"))
    if calc.get("pp_fc") is not None and not is_fc(score, calc.get("max_combo")):
        text += f" ({if_fc_str(calc)})"
    return text


def completion(score: dict, beatmap: dict) -> float | None:
    """Map completion % for failed osu!standard plays."""
    if score.get("ruleset_id", 0) != 0:
        return None
    total = sum(beatmap.get(k) or 0 for k in ("count_circles", "count_sliders", "count_spinners"))
    if not total:
        return None
    stats = score.get("statistics") or {}
    hits = sum(stats.get(k, 0) for k in ("great", "ok", "meh", "miss"))
    return min(100.0, hits / total * 100)


def try_count(scores: list[dict], i: int) -> int:
    """How many plays in a row (counting scores[i] and older ones) were on the same map."""
    def map_id(s: dict):
        return s.get("beatmap_id") or (s.get("beatmap") or {}).get("id")

    target, n = map_id(scores[i]), 0
    for s in scores[i:]:
        if map_id(s) != target:
            break
        n += 1
    return n


def placement_str(personal_best: int | None, global_top: int | None) -> str:
    parts = []
    if personal_best:
        parts.append(f"Personal Best #{personal_best}")
    if global_top:
        parts.append(f"Global Top #{global_top}")
    return f"__**{' and '.join(parts)}!**__" if parts else ""


def played_at(score: dict) -> datetime | None:
    raw = score.get("ended_at") or score.get("created_at")
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def map_title(beatmap: dict, beatmapset: dict | None, stars: float | None = None) -> str:
    bs = beatmapset or beatmap.get("beatmapset") or {}
    title = f"{bs.get('artist', '?')} - {bs.get('title', '?')} [{beatmap.get('version', '?')}]"
    if stars is not None:
        title += f" [{stars:.2f}★]"
    return title[:256]


# ------------------------------------------------------------ map stats


def _ar_to_ms(ar: float) -> float:
    return 1800 - 120 * ar if ar < 5 else 1200 - 150 * (ar - 5)


def _ms_to_ar(ms: float) -> float:
    return (1800 - ms) / 120 if ms > 1200 else 5 + (1200 - ms) / 150


def map_attributes(beatmap: dict, score: dict) -> dict:
    """CS/AR/OD/HP, BPM and length after the score's mods."""
    mods = _mods(score)
    cs = beatmap.get("cs") or 0
    ar = beatmap.get("ar") or 0
    od = beatmap.get("accuracy") or 0
    hp = beatmap.get("drain") or 0

    da = mods.get("DA")
    if da is not None:
        cs = da.get("circle_size", cs)
        ar = da.get("approach_rate", ar)
        od = da.get("overall_difficulty", od)
        hp = da.get("drain_rate", hp)
    rid = score.get("ruleset_id", 0)
    keys = cs  # mania's CS is the key count, which HR/EZ don't touch
    if "HR" in mods:
        cs, ar, od, hp = min(cs * 1.3, 10), min(ar * 1.4, 10), min(od * 1.4, 10), min(hp * 1.4, 10)
    elif "EZ" in mods:
        cs, ar, od, hp = cs * 0.5, ar * 0.5, od * 0.5, hp * 0.5
    if rid == 3:
        cs = keys

    # Speed mods shrink hit windows / approach time, which shows up as higher AR/OD
    rate = clock_rate(score)
    if rate != 1:
        if rid in (0, 2):
            ar = _ms_to_ar(_ar_to_ms(ar) / rate)
        if rid == 0:
            od = (80 - (80 - 6 * od) / rate) / 6
        elif rid == 1:
            od = (50 - (50 - 3 * od) / rate) / 3

    return {
        "cs": cs,
        "ar": ar,
        "od": od,
        "hp": hp,
        "bpm": (beatmap.get("bpm") or 0) * rate,
        "length": (beatmap.get("total_length") or 0) / rate,
        "drain": (beatmap.get("hit_length") or 0) / rate,
    }


def duration(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    return f"{h}:{rem // 60:02}:{rem % 60:02}" if h else f"{rem // 60}:{rem % 60:02}"


def _num(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def map_info(beatmap: dict, score: dict) -> str:
    """One line: length, BPM and the stats that matter for the mode, after mods."""
    a = map_attributes(beatmap, score)
    rid = score.get("ruleset_id", 0)
    stats = {
        0: [("CS", a["cs"]), ("AR", a["ar"]), ("OD", a["od"]), ("HP", a["hp"])],
        1: [("OD", a["od"]), ("HP", a["hp"])],
        2: [("CS", a["cs"]), ("AR", a["ar"]), ("HP", a["hp"])],
        3: [("Keys", a["cs"]), ("OD", a["od"]), ("HP", a["hp"])],
    }.get(rid, [])
    return " ▸ ".join([
        f"`{duration(a['length'])}`",
        f"`{_num(round(a['bpm'], 1))}` BPM",
        " ".join(f"{name} `{_num(value)}`" for name, value in stats),
    ])
