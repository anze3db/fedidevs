"""One durable, paced follow queue per signed-in user."""

import logging
from datetime import timedelta
from time import time

from django.db import transaction
from django.db.models import Count, F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from mastodon import MastodonRatelimitError, MastodonUnauthorizedError
from potatoq import shared_task

from accounts.models import Account
from mastodon_auth.models import AccountAccess, AccountFollowing
from mastodon_auth.oauth import Mastodon
from starter_packs.models import FollowQueue, PackFollow
from starter_packs.utils import FollowError, resolve_and_follow_account, resolve_and_follow_misskey
from stats.models import FollowClick

logger = logging.getLogger(__name__)
INTERVAL = 5
MAX_RETRIES = 3
Status = PackFollow.Status


def targets(access, pack):
    return Account.objects.filter(
        starterpackaccount__starter_pack=pack, discoverable=True, instance_model__deleted_at__isnull=True
    ).exclude(pk=access.account_id)


@transaction.atomic
def enqueue(access, pack=None, *, target=None, legacy_start=None):
    queue, _ = FollowQueue.objects.select_for_update().get_or_create(user_id=access.user_id)
    accounts = (
        [target] if target else list(targets(access, pack).filter(pk__gte=legacy_start or 0).order_by("pk").only("url"))
    )
    existing = queue.packfollow_set.filter(account_id__in=[a.pk for a in accounts])
    seen = set(existing.values_list("account_id", flat=True))
    following = set(
        AccountFollowing.objects.filter(account_id=access.account_id, url__in=[a.url for a in accounts]).values_list(
            "url", flat=True
        )
    )
    # The old task wrote optimistic AccountFollowing rows before any API calls.
    # Its resume cursor is the first target still owed a request.
    if legacy_start is not None:
        following.clear()
    new = [
        PackFollow(
            queue=queue,
            account=a,
            direct=target is not None,
            status=Status.DONE if a.url in following else Status.PENDING,
        )
        for a in accounts
        if a.pk not in seen
    ]
    added = sum(item.status == Status.PENDING for item in new)
    if added:
        start_queue(queue, timezone.now())
    PackFollow.objects.bulk_create(new)
    if pack:
        pack.packfollow_set.add(*existing)
    elif not new:
        existing.update(direct=True)
    return added


def start_queue(queue, now):
    """Call under the queue lock before adding pending work."""
    if not queue.packfollow_set.filter(status=Status.PENDING).exists():
        queue.started_at = now
        queue.save(update_fields=["started_at"])
    if queue.next_run <= now:
        transaction.on_commit(lambda: process_follow.delay(queue.pk), robust=True)


@transaction.atomic
def retry_failed(user, item_id=None):
    queue = FollowQueue.objects.select_for_update().filter(user=user).first()
    if not queue:
        return 0
    failed = queue.packfollow_set.filter(status=Status.FAILED)
    if item_id is not None:
        failed = failed.filter(pk=item_id)
    if not failed.exists():
        return 0
    now = timezone.now()
    start_queue(queue, now)
    return failed.update(status=Status.PENDING, reason="", retries=0, retried_at=now)


@shared_task
def resume_queues():
    """Recover lost dispatches, interrupted workers and long rate-limit pauses."""
    for pk in (
        FollowQueue.objects.filter(next_run__lte=timezone.now(), packfollow__status=Status.PENDING)
        .values_list("pk", flat=True)
        .distinct()
    ):
        process_follow.delay(pk)


def send_follow(access, account):
    instance = access.instance
    if instance.is_misskey:
        resolve_and_follow_misskey(instance.url, access.access_token, account)
        return
    client = Mastodon(
        api_base_url=instance.url,
        client_id=instance.client_id,
        client_secret=instance.client_secret,
        access_token=access.access_token,
        user_agent="fedidevs",
        ratelimit_method="throw",
        request_timeout=5,
        version_check_mode="none",
    )
    try:
        resolve_and_follow_account(client, account, instance)
    except FollowError as error:
        if not isinstance(error.__cause__, MastodonRatelimitError):
            raise
        return min(max((client.ratelimit_reset or 0) - time(), 60), 86400)


@shared_task
def process_follow(queue_id):
    # Claim one slot, releasing the row lock before any network I/O.
    with transaction.atomic():
        queue = FollowQueue.objects.select_for_update().filter(pk=queue_id, next_run__lte=timezone.now()).first()
        if not queue:
            return
        pending = queue.packfollow_set.filter(status=Status.PENDING)
        item = pending.select_related("account").order_by(Coalesce("retried_at", "created_at"), "pk").first()
        if not item:
            return
        lease = timezone.now() + timedelta(minutes=2)
        queue.next_run = lease
        queue.paused_until = None
        queue.save(update_fields=["next_run", "paused_until"])

    pause = None
    revoked = False
    try:
        access = AccountAccess.objects.select_related("instance").get(user_id=queue.user_id)
        account = item.account
        if (
            (not item.direct and not account.discoverable)
            or account.pk == access.account_id
            or not Account.objects.filter(pk=account.pk, instance_model__deleted_at__isnull=True).exists()
        ):
            raise FollowError("Account unavailable")
        if not AccountFollowing.objects.filter(
            account_id=access.account_id, url=account.url, updated_at__gte=item.created_at
        ).exists():
            pause = send_follow(access, account)
        if pause:
            item.retries += 1
            if item.retries > MAX_RETRIES:
                raise FollowError("Rate limit exceeded after three retries")
        else:
            item.status = Status.DONE
    except (FollowError, AccountAccess.DoesNotExist) as exc:
        revoked = isinstance(exc, AccountAccess.DoesNotExist) or isinstance(exc.__cause__, MastodonUnauthorizedError)
        item.status = Status.FAILED
        item.reason = "Access revoked. Please sign in again." if revoked else str(exc)
    except Exception:
        logger.exception("Unexpected failure processing pack follow %s", item.pk)
        item.status = Status.FAILED
        item.reason = "Unexpected error contacting your instance"

    with transaction.atomic():
        if not FollowQueue.objects.select_for_update().filter(pk=queue_id, next_run=lease).exists():
            return
        if item.status == Status.DONE:
            AccountFollowing.objects.get_or_create(account_id=access.account_id, url=account.url)
            if pending.filter(pk=item.pk, direct=True).exists():
                FollowClick.objects.create(user_id=queue.user_id, url=account.url)
        if revoked:
            pending.update(status=Status.FAILED, reason=item.reason)
        else:
            item.save(update_fields=["status", "reason", "retries"])
        queue.next_run = timezone.now() + timedelta(seconds=pause or INTERVAL)
        queue.paused_until = queue.next_run if pause else None
        queue.save(update_fields=["next_run", "paused_until"])
        if not pause and pending.exists():
            transaction.on_commit(lambda: process_follow.apply_async(args=(queue_id,), countdown=INTERVAL), robust=True)


def follow_progress(user, current=False):
    if not user.is_authenticated:
        return None
    items = PackFollow.objects.filter(queue__user=user)
    if current:
        items = items.filter(Q(created_at__gte=F("queue__started_at")) | Q(retried_at__gte=F("queue__started_at")))
    counts = items.aggregate(
        total=Count("pk"),
        pending=Count("pk", filter=Q(status="pending")),
        failed=Count("pk", filter=Q(status="failed")),
    )
    counts["finished"] = counts["total"] - counts["pending"]
    counts["done"] = counts["finished"] - counts["failed"]
    if counts["pending"]:
        counts["paused_until"] = user.followqueue.paused_until
    return counts
