"""Matching maths, kept free of the database so it can be tested on its own.

Three users:
- Startup Finding and the initial table allocation share one priority order: ROUND before
  PREFERENCE. A startup with no completed round (Round 0) always comes before a startup with one
  (Round 1), and inside a round the investor's preference 1, 2, 3, then the implicit "Other".
- The initial table allocation solves the whole arena at once (an optimal assignment, Hungarian
  method), so it does not just give the first startup in the queue to the first free table.
- The Day 1.1 / Day 1.2 split ranks startups by how well the checked-in investors' preferences
  cover their sector, with investor capacity running down as startups are picked.
"""
from dataclasses import dataclass, field

# Preference rank used for an investor with no preferences or "Sector Agnostic": every sector is
# as good as a first choice for them.
ANY_SECTOR_RANK = 1
NO_MATCH_RANK = 99


def round_group(rounds_completed):
    """Round 0 (no meeting yet), Round 1, then a rare Round 2+ group, in that order."""
    return min(int(rounds_completed or 0), 2)


def priority_key(rounds_completed, pref_rank):
    """Sort key for a startup in front of one investor: round first, then preference.

    (Round 0, Pref 1) < (Round 0, Pref 2) < (Round 0, Pref 3) < (Round 0, Other)
      < (Round 1, Pref 1) < ... < (Round 1, Other) < outside the investor's sectors.
    """
    return (round_group(rounds_completed), pref_rank if pref_rank is not None else NO_MATCH_RANK)


# --------------------------------------------------------------------------- table allocation score

# The gaps make the score respect priority_key across the whole arena: a step in round (100) is
# worth more than any change of preference (at most 4 steps of 10), which is worth more than the
# queue bonus (under 10). A match outside the investor's sectors is always below any match inside.
ROUND_STEP = 100
PREF_STEP = 10
QUEUE_BONUS_MAX = 5
IN_SECTOR_BASE = 1000
OFF_SECTOR_BASE = 100


def pair_score(rounds_completed, pref_rank, queue_index, queue_len):
    """How good one startup is for one table. Higher is better."""
    bonus = QUEUE_BONUS_MAX * (1 - queue_index / max(queue_len, 1))  # first come, first served inside a tie
    g = round_group(rounds_completed)
    if pref_rank is None:
        return OFF_SECTOR_BASE - g * PREF_STEP + bonus / 10
    return IN_SECTOR_BASE - g * ROUND_STEP - pref_rank * PREF_STEP + bonus


def best_assignment(scores):
    """Best assignment of rows to columns: as many pairs as possible, then the highest total.
    scores[r][c] is a number, or None if not allowed.

    Returns {row: column}. Each row gets at most one column and each column at most one row. Rows
    are tables and columns startups, so with more startups than tables every table that has any
    allowed startup gets one. Hungarian method, O(n^2 m): about 40 x 40 x 600 for this event.
    """
    n = len(scores)
    if not n:
        return {}
    m = len(scores[0])
    if not m:
        return {}
    transpose = n > m
    if transpose:
        scores = [[scores[r][c] for r in range(n)] for c in range(m)]
        n, m = m, n
    finite = [v for row in scores for v in row if v is not None]
    top = max(finite) if finite else 0
    forbidden = (top + 1) * (n + 1) * 10 + 1  # bigger than any total of allowed costs

    def cost(i, j):
        v = scores[i][j]
        return forbidden if v is None else top - v

    INF = float("inf")
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)  # p[j] = row matched to column j (1-based), 0 = none
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = cost(i0 - 1, j - 1) - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if not j0:
                break
    out = {}
    for j in range(1, m + 1):
        i = p[j]
        if i and scores[i - 1][j - 1] is not None:
            if transpose:
                out[j - 1] = i - 1
            else:
                out[i - 1] = j - 1
    return out


# --------------------------------------------------------------------------- Day 1.1 / Day 1.2 split

# How much one checked-in investor's interest in a sector is worth, by the rank of that sector in
# their preferences. Rank 4 is the implicit "Other". An investor with no preferences or "Sector
# Agnostic" counts the same as a third preference for every sector.
PREF_WEIGHT = {1: 3.0, 2: 2.0, 3: 1.0, 4: 0.5}
AGNOSTIC_WEIGHT = 1.0


@dataclass
class InvestorSupply:
    key: object  # investor id
    name: str
    ranks: dict  # sector_id -> rank (1-3, or 4 for the implicit Other)
    any_sector: bool = False
    remaining: int = 0

    def weight(self, sector_id):
        if self.any_sector:
            return AGNOSTIC_WEIGHT
        r = self.ranks.get(sector_id)
        return PREF_WEIGHT.get(r, 0.0) if r else 0.0


@dataclass
class DaySplit:
    morning: list = field(default_factory=list)  # [(candidate key, score, [(investor name, rank)])]
    capacity: int = 0
    target: int = 0
    stopped_reason: str = ""


def split_day(candidates, investors, target, meetings_per_investor, meetings_per_startup):
    """Pick up to `target` candidates for the morning, best investor coverage first.

    candidates: [(key, sector_id)] in tie-break order (earliest at the opening ceremony first).
    investors:  [InvestorSupply] for the investors checked in now.
    Each investor can take `meetings_per_investor` meetings in the slot. A startup is worth the sum
    of its best `meetings_per_startup` investor weights (preference weight x share of meetings the
    investor has left); once picked it uses up one meeting from each of them. So a sector that only
    a few investors want stops being picked as those investors fill up, and the morning list follows
    real demand across all sectors instead of filling up with one.
    Startups with no investor left for their sector are never picked.
    """
    out = DaySplit()
    for inv in investors:
        inv.remaining = meetings_per_investor
    out.capacity = (len(investors) * meetings_per_investor) // max(meetings_per_startup, 1)
    out.target = min(target, len(candidates), out.capacity)
    queues = {}
    for key, sector_id in candidates:
        queues.setdefault(sector_id, []).append(key)
    while len(out.morning) < out.target:
        best = None
        for sector_id, keys in queues.items():
            if not keys:
                continue
            # An investor's interest counts in proportion to the meetings they have left, so a busy
            # investor pulls in fewer extra startups and the picks spread over every sector in demand.
            offers = sorted(((inv.weight(sector_id) * inv.remaining / meetings_per_investor, i)
                             for i, inv in enumerate(investors)
                             if inv.remaining > 0 and inv.weight(sector_id) > 0), reverse=True)
            top = offers[:meetings_per_startup]
            score = sum(w for w, _ in top)
            # Ties: the sector with more startups still waiting, then the earliest startup.
            rank = (score, len(keys))
            if score > 0 and (best is None or rank > best[0]):
                best = (rank, sector_id, top)
        if best is None:
            out.stopped_reason = "no_investor_left"
            break
        (score, _), sector_id, top = best
        key = queues[sector_id].pop(0)
        for _, i in top:
            investors[i].remaining -= 1
        out.morning.append((key, round(score, 2),
                            [(investors[i].name, None if investors[i].any_sector else investors[i].ranks.get(sector_id))
                             for _, i in top]))
    else:
        out.stopped_reason = "full"
    return out
