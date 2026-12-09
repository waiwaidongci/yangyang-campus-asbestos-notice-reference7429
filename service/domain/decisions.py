"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())

import re
import unicodedata

KINDS = ("announcement", "schedule-correction", "reopened")
CHANNELS = ("public-notice", "campus-desk")


def _alias(value):
    label = unicodedata.normalize("NFKC", releases.text(value, 90)).casefold()
    normalized = re.sub(r"[^\w]+", " ", label).strip()
    if not normalized:
        raise ValueError("Alias cannot be punctuation only")
    return normalized


def _tokens(value):
    return set(re.findall(r"[\u3400-\u9fff]|[^\W\u3400-\u9fff_]+", value))


def validate(raw):
    base = common_record(raw, ("campus", "building", "aliases", "zone_id", "zones", "window", "kind", "notice_number"))
    return base | {"campus": releases.key(raw["campus"]), "building": releases.key(raw["building"]),
                   "aliases": keys(raw["aliases"], _alias), "zone_id": releases.key(raw["zone_id"]),
                   "zones": keys(raw["zones"], _alias),
                   "window": interval(raw["window"], 0, 8760), "kind": choice(raw["kind"], KINDS),
                   "notice_number": releases.integer(raw["notice_number"], 1, 1_000_000)}


def query(raw):
    base = common_query(raw, ("campus", "building_hint", "zone_hint", "visit_hour"))
    building, zone = _alias(raw["building_hint"]), _alias(raw["zone_hint"])
    if not building or not zone:
        raise ValueError("Building and zone hints require letters or numbers")
    return base | {"campus": releases.key(raw["campus"]), "building_hint": building,
                   "zone_hint": zone, "visit_hour": releases.integer(raw["visit_hour"], 0, 8759)}


def search_fields(record):
    return [(record["building"], 5), (" ".join(record["aliases"]), 4), (" ".join(record["zones"]), 6),
            (record["campus"], 3)]


def _match_hint(hint, offered):
    if hint == offered:
        return 100
    want, got = _tokens(hint), _tokens(offered)
    overlap, union = len(want & got), len(want | got)
    if not overlap or any(token.isdigit() and token not in got for token in want):
        return 0
    return 100 * overlap // union


def relevance(question, record, clock):
    if question["campus"] != record["campus"]:
        return None
    building = max(_match_hint(question["building_hint"], alias) for alias in [*record["aliases"], _alias(record["building"])])
    area = max(_match_hint(question["zone_hint"], zone) for zone in record["zones"])
    if building < 50 or area < 60:
        return 1
    return (building + 2 * area) // 3


def _current(records):
    version = max(record["payload"]["notice_number"] for record in records)
    return [record for record in records if record["payload"]["notice_number"] == version]


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    zone_scores = {}
    for score, row in ranked:
        record = row["payload"]
        identity = (record["building"], record["zone_id"])
        zone_scores[identity] = max(score, zone_scores.get(identity, 0))
    leading = sorted((zone for zone in zone_scores if zone_scores[zone] > 1),
                     key=lambda zone: (-zone_scores[zone], zone))
    if not leading:
        return unverified()
    zone = leading[0]
    building, zone_id = zone
    if len(leading) > 1 and zone_scores[zone] - zone_scores[leading[1]] < 12:
        return result("site_alias_ambiguous", False, zones=[item[1] for item in leading[:4]]), []
    choices = [row for _, row in ranked if (row["payload"]["building"], row["payload"]["zone_id"]) == zone]
    selected = _current(choices)
    facts = {(row["payload"]["kind"], tuple(row["payload"]["window"])) for row in selected}
    if len(facts) != 1:
        return result("notice_lineage_conflict", False, building=building), selected
    kind, (start, end) = next(iter(facts))
    visit = question["visit_hour"]
    state = "closure_notice_found" if start <= visit < end and kind != "reopened" else "outside_posted_window"
    return result(state, True, building=building, zone=zone_id, confidence=zone_scores[zone],
                  notice=selected[0]["payload"]["notice_number"], window=[start, end]), selected


def narrow(scored):
    """Recall renamed notices only on an already matched stable room lineage."""
    def lineage(row):
        payload = row["payload"]
        return payload["building"], payload["zone_id"]

    links = {lineage(row) for score, row in scored if score > 1}
    return [(score, row) for score, row in scored if lineage(row) in links]
