"""Taking over the starter packs of an account that moved to a new one.

Proof of ownership is the fediverse move itself: only the owner of the old account
can point it at a new one, and the new account has to list the old one as an alias
(`alsoKnownAs`) first. We ask the logged-in user's own instance, with their token,
where the old account moved to, and only hand packs over if it's their account.
"""

import logging

from django.contrib.auth.models import User
from django.db import transaction
from potatoq import shared_task

from accounts.activitypub import fetch_also_known_as
from mastodon_auth.models import AccountAccess
from mastodon_auth.oauth import Mastodon
from starter_packs.models import DetectedAccountMove, StarterPack, StarterPackInvitation
from starter_packs.utils import MoveCheckError, mastodon_moved_to_id, misskey_moved_to_id

logger = logging.getLogger(__name__)


def has_moved_to(account_access, user, domain):
    """Whether `user@domain` moved to `account_access`'s account, per its instance.

    Raises:
        MoveCheckError: if the instance can't be asked.
    """
    instance = account_access.instance
    if instance.is_misskey:
        moved_to = misskey_moved_to_id(instance.url, account_access.access_token, user, domain)
    else:
        mastodon = Mastodon(
            api_base_url=instance.url,
            client_id=instance.client_id,
            client_secret=instance.client_secret,
            access_token=account_access.access_token,
            user_agent="fedidevs",
            ratelimit_method="throw",
        )
        moved_to = mastodon_moved_to_id(mastodon, instance.url, user, domain)
    return moved_to == str(account_access.account.account_id)


@transaction.atomic
def transfer_starter_packs(packs, old_user, new_user):
    """Hand `old_user`'s place as owner (and creator) of `packs` to `new_user`."""
    for pack in packs:
        pack.owners.remove(old_user)
        pack.owners.add(new_user)
    pack_ids = [pack.id for pack in packs]
    StarterPack.objects.filter(id__in=pack_ids, created_by=old_user).update(created_by=new_user)
    # new_user is an owner now, so their pending invitations to these packs are moot.
    StarterPackInvitation.objects.filter(starter_pack_id__in=pack_ids, invited_user=new_user).delete()
    DetectedAccountMove.objects.filter(old_user=old_user, new_user=new_user).delete()


@shared_task
def detect_account_moves(user_id: int):
    """Record the accounts that moved to `user_id`'s account and still own starter packs.

    Candidates are the account's ActivityPub aliases; each is confirmed with the
    user's instance before it's recorded (and offered in a banner).
    """
    account_access = AccountAccess.objects.select_related("account", "instance").get(user_id=user_id)
    actor_url = account_access.account.activitypub_id
    if not actor_url:
        return
    aliases = fetch_also_known_as(actor_url)
    if not aliases:
        return
    old_users = (
        User.objects.filter(
            accountaccess__account__activitypub_id__in=aliases,
            owned_starter_packs__isnull=False,
            owned_starter_packs__deleted_at__isnull=True,
        )
        .exclude(pk=user_id)
        .distinct()
    )
    for old_user in old_users:
        user, __, domain = old_user.username.removeprefix("@").partition("@")
        try:
            moved = has_moved_to(account_access, user, domain)
        except MoveCheckError:
            continue
        if moved:
            DetectedAccountMove.objects.get_or_create(old_user=old_user, new_user_id=user_id)
            logger.info("Detected move of %s to %s", old_user.username, account_access.user.username)
