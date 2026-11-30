from collections import Counter, defaultdict
from datetime import datetime, timedelta

from services.agent_payload import identity


TIMESTAMP_TOLERANCE = timedelta(milliseconds=510)
SNAPSHOT_LIMIT = 12


def snapshot_entries(exchanges):
    return [{"key": key, "at": when.isoformat(), "text": identity(lead),
             "reply": identity(bot) if bot is not None else None} for when, key, lead, bot in exchanges]


def _ordered(entries):
    times = [datetime.fromisoformat(row["at"]) for row in entries]
    return times if all(a <= b for a, b in zip(times, times[1:])) else None


def align_snapshots(current, previous_snapshots, exact):
    """Return safe positional matches. Targets and their neighbors must agree across snapshots."""
    times = _ordered(current)
    if times is None or len(current) < 3:
        return {}
    texts = Counter(row["text"] for row in current)
    keys = Counter(row["key"] for row in current)
    occupied = {target for target in exact.values()}
    candidates = defaultdict(set)
    nearby = defaultdict(set)
    for previous in previous_snapshots:
        evidence_by_text = defaultdict(list)
        for row in previous:
            evidence_by_text[row["text"]].append((datetime.fromisoformat(row["at"]), row["id"]))
        for i, row in enumerate(current):
            nearby[row["key"]].update(target for when, target in evidence_by_text[row["text"]]
                                      if abs(times[i] - when) <= TIMESTAMP_TOLERANCE)
        old_times = _ordered(previous)
        if old_times is None or len(previous) < 3:
            continue
        old_texts = Counter(row["text"] for row in previous)
        old_keys = Counter(row["id"] for row in previous)

        def compatible(i, j):
            new, old = current[i], previous[j]
            return (new["text"] == old["text"]
                    and abs(times[i] - old_times[j]) <= TIMESTAMP_TOLERANCE
                    and (new["reply"] is None or old["reply"] is None or new["reply"] == old["reply"])
                    and exact.get(new["key"], old["id"]) == old["id"])

        def anchor(i, j):
            new, old = current[i], previous[j]
            return compatible(i, j) and (exact.get(new["key"]) == old["id"] or (
                new["reply"] is not None and new["reply"] == old["reply"]
                and texts[new["text"]] == old_texts[old["text"]] == 1
            ))

        for i, new in enumerate(current):
            if new["key"] in exact or keys[new["key"]] != 1 or texts[new["text"]] != 1:
                continue
            for j, old in enumerate(previous):
                if (old["id"] in occupied or old_keys[old["id"]] != 1 or old_texts[old["text"]] != 1
                        or not compatible(i, j)):
                    continue
                if i > 0 and j > 0 and i+1 < len(current) and j+1 < len(previous):
                    neighbors = ((i-1, j-1), (i+1, j+1))
                elif (i == len(current)-1 and j == len(previous)-1 and i >= 2 and j >= 2
                      and ((old["reply"] is None) != (new["reply"] is None))):
                    # A pending/completed tail may arrive in either order.
                    neighbors = ((i-2, j-2), (i-1, j-1))
                else:
                    continue
                distinct = {new["text"], *(current[a]["text"] for a, _ in neighbors)}
                if len(distinct) == 3 and all(anchor(a, b) for a, b in neighbors):
                    candidates[new["key"]].add(old["id"])
    counts = Counter(target for options in candidates.values() for target in options)
    return {key: next(iter(options)) for key, options in candidates.items()
            if len(options) == 1 and nearby[key] == options and counts[next(iter(options))] == 1}
