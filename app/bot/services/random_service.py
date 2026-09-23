"""Picking a genuinely random post — "surprise me" over the whole archive.

Two things separate this from a bare `random.choice(all_posts)`:

1. **Entropy source.** `random.SystemRandom` draws from the OS CSPRNG
   (`os.urandom`) instead of Mersenne Twister, and its `choice()` uses
   rejection sampling, so there is no modulo bias and no seed to predict.

2. **Shuffle deck, not independent draws.** Independent draws repeat far
   sooner than intuition expects (the birthday problem), which reads as "the
   random is broken". Instead every post records when it was last shown
   (`UserPosts.last_shown_at`, persisted, so redeploys don't reset it), and a
   pick is drawn uniformly from only the least-recently-shown slice of the
   archive. A post that was just shown drops to the back of the line and can't
   come back until most of the archive has had its turn.

Every post has equal odds. An earlier version gave every *channel* equal odds
first; with many one-post channels that made those few posts come back every
few days while posts in big channels barely surfaced.
"""

import logging
from datetime import datetime
from random import SystemRandom
from typing import Optional

from bot.model.bot_models import utcnow_naive
from bot.text_utils import esc
from container import services

_log = logging.getLogger(__name__)

# OS-backed CSPRNG. Instantiated once; it holds no seed state to reuse.
_rng = SystemRandom()

# Share of the archive, least recently shown first, that a pick is drawn from.
# A post just shown can't return for at least (1 - this) * archive-size picks;
# smaller is more regular, larger feels more random. On average every post
# still comes round once per archive-size picks either way.
_POOL_FRACTION = 0.25


def _pool_size(total_posts: int) -> int:
    return max(1, round(total_posts * _POOL_FRACTION))


def pick_random_post_id() -> Optional[int]:
    """Return a post id drawn uniformly from the least-recently-shown slice.

    Never-shown posts count as the oldest. Posts tied with the slice's
    cut-off are all included rather than trimmed by id, so on a fresh archive
    (everything never shown) the draw is over the whole unseen set instead of
    whichever ids happen to sort first.

    Returns None only when the archive holds no posts at all.
    """
    rows = services.db.list_post_ids_with_last_shown()
    if not rows:
        return None

    rows.sort(key=lambda row: _age_key(row[1]))
    cutoff = _age_key(rows[_pool_size(len(rows)) - 1][1])
    candidates = [post_id for post_id, shown in rows if _age_key(shown) <= cutoff]

    post_id = _rng.choice(candidates)
    services.db.mark_post_shown(post_id, utcnow_naive())
    return post_id


def _age_key(shown: Optional[datetime]):
    # `sorted()` can't compare None with datetime; never-shown sorts first.
    return (shown is not None, shown or datetime.min)


def pick_random_post():
    """Fetch a random post row, or None when the archive is empty.

    Tolerates a post disappearing between the id draw and the fetch (a delete
    racing a press) by retrying a bounded number of times.
    """
    for _ in range(5):
        post_id = pick_random_post_id()
        if post_id is None:
            return None
        post = services.db.get_post_by_id(post_id)
        if post is not None:
            return post
        _log.info("Random pick hit a vanished post id %s; retrying", post_id)
    return None


# ----- Presentation ----------------------------------------------------------

def source_description(post) -> str:
    """HTML fragment naming where a post came from, e.g.
    '<b>Zafna</b> (@zafna_blog)'. Shared by the Random screen and the daily
    feed so both label a pick identically."""
    from bot.services import channel_service  # local: avoids an import cycle

    if post.channel_id is not None:
        channel = channel_service.get_channel(post.channel_id)
        if channel is not None:
            return f"<b>{esc(channel.name)}</b> ({esc(channel_service.visible_id(channel))})"
    source = post.source_user_name or post.source_user_username
    if source:
        return f"<b>{esc(source)}</b>"
    return "<i>an unknown source</i>"


def source_label(post) -> str:
    """Plain-text origin for a callback toast (no HTML, 200-char Telegram cap)."""
    from bot.services import channel_service  # local: avoids an import cycle

    if post.channel_id is not None:
        channel = channel_service.get_channel(post.channel_id)
        if channel is not None:
            return f"🎲 {channel.name}"[:200]
    if post.source_user_name:
        return f"🎲 {post.source_user_name}"[:200]
    return "🎲 Random post"
