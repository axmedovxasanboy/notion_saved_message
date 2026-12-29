"""The "In order" feed mode — working through the archive post by post.

In this mode the daily feed stops sampling and instead serves the archive as a
queue: channel by channel, in the same order the Channels screen lists them,
and inside a channel by post date (following the "Posts order" setting). Posts
that belong to no channel (poems, user quotes) come last.

* **A post leaves the queue when it has a tag, or when it is gone.** Tagging is
  mandatory, so "has at least one tag" *is* the done state: there is no separate
  "reviewed" flag that could disagree with it. Clearing a post's tags puts it
  back in the queue, and a post tagged before this mode existed is already done.
  Favoriting, retitling, moving or merging an untagged post makes the bot ask
  for the tags right away (`tags.require_tags`).

* **The current post is sticky.** `User.review_post_id` pins the post being
  served, so it returns at every slot until it is dealt with, even if a newly
  forwarded post would sort ahead of it.
"""

from typing import Optional

from bot.model.bot_models import User, UserPosts
from bot.services import tags_service, user_service
from container import services

MODE_RANDOM = "random"
MODE_SEQUENTIAL = "sequential"
MODES = (MODE_RANDOM, MODE_SEQUENTIAL)


def is_sequential(user: Optional[User]) -> bool:
    return user is not None and user.feed_mode == MODE_SEQUENTIAL


def current_post(chat_id: str) -> Optional[UserPosts]:
    """The post to serve now: the pinned one while it still needs a tag,
    otherwise the next in the queue (which becomes the pinned one).
    None when every post is tagged."""
    user = user_service.get_user_by_chat_id(chat_id)
    if user is None:
        return None

    if user.review_post_id is not None and needs_tag(user.review_post_id):
        return services.db.get_post_by_id(user.review_post_id)

    post = services.db.next_untagged_post(sort_order=user.posts_sort_order or "desc")
    user.review_post_id = post.id if post is not None else None
    user_service.save_or_update_user(user=user)
    return post


def is_current(user: Optional[User], post_id: int) -> bool:
    """True when `post_id` is the post the "In order" feed is waiting on."""
    return is_sequential(user) and user.review_post_id == post_id


def needs_tag(post_id: int) -> bool:
    """True while the post exists and has no tag, i.e. it is still in the queue."""
    return not tags_service.get_tags(post_id) and services.db.get_post_by_id(post_id) is not None


def remaining() -> int:
    """How many posts are still in the queue."""
    return services.db.count_untagged_posts()
