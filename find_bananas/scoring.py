"""Scoring and comparison with other players.

Score (unchanged from the original game): the sum, over the three rounds, of
the distance between the guess and the real count. 0 is perfect; lower is
better. Every player of an edition sees the same images, so comparing raw
scores within one edition is fair.

Comparison: among the *ranked* plays of the same edition (completed in time,
see game.py), a player's position is reported as "top X %", where
X = ceil(100 * (number of strictly better players + 1) / number of players).
Ties share the best position. Below RANKING_MIN_PLAYERS ranked plays, no
percentile is shown: the number of players so far is shown instead.

Scores are small integers, so the distribution of an edition is kept as a
histogram {score: players}, built with one GROUP BY query and cached for a
short time. Computing a percentile is then a sum over that histogram,
whatever the number of players.
"""

import math

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count

from .models import Play

HISTOGRAM_CACHE_SECONDS = 30


def round_gap(guess: int, count: int) -> int:
    return abs(guess - count)


def total_score(rounds: list[dict]) -> int:
    return sum(round_gap(r["guess"], r["count"]) for r in rounds)


TIERS = ("green", "yellow", "orange", "red")


def tier(gap: int, limits) -> str:
    """Colour of a gap given the (green, yellow, orange) upper limits.
    The same rule is applied to the total with the summed limits."""
    gap = abs(gap)
    for name, limit in zip(TIERS, limits):
        if gap <= limit:
            return name
    return "red"


def bananas_seen(plays) -> int:
    """Total number of bananas shown to a player: every round image served,
    finished or not, over all their plays."""
    from .models import EditionRound

    shown = {}
    for edition_id, rounds in plays.values_list("edition_id", "rounds"):
        shown[edition_id] = max(shown.get(edition_id, 0), len(rounds))
    if not shown:
        return 0
    total = 0
    for edition_id, index, count in EditionRound.objects.filter(edition_id__in=shown).values_list(
        "edition_id", "index", "count"
    ):
        if index <= shown[edition_id]:
            total += count
    return total


def average_gap_per_round(all_rounds) -> list[dict]:
    """Average distance to the real count, round by round, over a player's
    completed games. `all_rounds` is an iterable of Play.rounds lists."""
    sums: dict[int, int] = {}
    counts: dict[int, int] = {}
    for rounds in all_rounds:
        for index, r in enumerate(rounds, start=1):
            if r.get("guess") is None or r.get("count") is None:
                continue
            sums[index] = sums.get(index, 0) + round_gap(r["guess"], r["count"])
            counts[index] = counts.get(index, 0) + 1
    return [{"index": i, "average": round(sums[i] / counts[i], 1)} for i in sorted(counts)]


def _histogram_cache_key(edition_id: int) -> str:
    return f"score-histogram:{edition_id}"


def score_histogram(edition_id: int, use_cache: bool = True) -> dict[int, int]:
    key = _histogram_cache_key(edition_id)
    if use_cache:
        cached = cache.get(key)
        if cached is not None:
            return cached
    rows = (
        Play.objects.filter(edition_id=edition_id, ranked=True, score__isnull=False)
        .values("score")
        .annotate(n=Count("id"))
    )
    histogram = {row["score"]: row["n"] for row in rows}
    cache.set(key, histogram, HISTOGRAM_CACHE_SECONDS)
    return histogram


def ranking_for(play: Play) -> dict:
    """Comparison data for a completed play, ready to send to the page."""
    histogram = score_histogram(play.edition_id, use_cache=True)
    # A play that has just finished may not be in the cached histogram yet.
    if play.ranked and histogram.get(play.score, 0) == 0:
        histogram = dict(histogram)
        histogram[play.score] = 1
    players = sum(histogram.values())
    data = {
        "players": players,
        "min_players": settings.RANKING_MIN_PLAYERS,
        "ranked": play.ranked,
        "top_percent": None,
        "beaten_percent": None,
    }
    if not play.ranked or players < settings.RANKING_MIN_PLAYERS:
        return data
    better = sum(n for score, n in histogram.items() if score < play.score)
    worse = sum(n for score, n in histogram.items() if score > play.score)
    data["top_percent"] = max(1, min(100, math.ceil(100 * (better + 1) / players)))
    data["beaten_percent"] = math.floor(100 * worse / players)
    return data


LEADERBOARD_SIZE = 10


def _ranked_plays(edition_id: int):
    """Ranked plays of an edition, best first. At equal score, the one who
    finished first comes first, so every player has a distinct position."""
    return Play.objects.filter(edition_id=edition_id, ranked=True, score__isnull=False).order_by(
        "score", "completed_at", "id"
    )


def position_for(play: Play) -> dict:
    """{"position": n or None (not ranked), "players": ranked players today}."""
    from django.db.models import Q

    plays = _ranked_plays(play.edition_id)
    position = None
    if play.ranked and play.score is not None:
        ahead = Q(score__lt=play.score)
        if play.completed_at is not None:
            ahead |= Q(score=play.score, completed_at__lt=play.completed_at)
            ahead |= Q(score=play.score, completed_at=play.completed_at, id__lt=play.id)
        else:  # only in old or hand-made data
            ahead |= Q(score=play.score, id__lt=play.id)
        position = plays.filter(ahead).count() + 1
    return {"position": position, "players": plays.count()}


def leaderboard_for(play: Play) -> dict:
    """The day's position of a completed play and the top 10, for the result
    screen. Positions change during the day as other people play.

    Players are shown by username when they have one, otherwise anonymously.
    `you` marks the row of `play`; when it is not in the top 10 it is added
    after it as `me`.
    """
    data = position_for(play)

    def row(rank, p):
        name = p.user.username if p.user_id and p.user.username else None
        return {"position": rank, "name": name, "score": p.score, "you": p.pk == play.pk}

    plays = _ranked_plays(play.edition_id).select_related("user")[:LEADERBOARD_SIZE]
    data["top"] = [row(i, p) for i, p in enumerate(plays, start=1)]
    data["me"] = row(data["position"], play) if data["position"] and data["position"] > LEADERBOARD_SIZE else None
    return data
