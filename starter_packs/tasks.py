"""Potatoq workers only import each app's `tasks.py`, so tasks defined in
other modules must be re-exported here for the worker to register them."""

from starter_packs.follows import process_follow, resume_queues
from starter_packs.moves import detect_account_moves
from starter_packs.views import follow_bg, update_starter_pack_splash_images

__all__ = ["detect_account_moves", "follow_bg", "process_follow", "resume_queues", "update_starter_pack_splash_images"]
