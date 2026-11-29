"""The weekly stats email sent to the site admin every Monday."""

import datetime as dt
from dataclasses import dataclass

from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db.models import Count
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from accounts.models import FRAMEWORKS, LANGUAGES, AccountLookup, Instance
from confs.models import Conference
from starter_packs.models import StarterPack
from stats.models import Daily, DailySite, FollowAllClick, FollowClick

SITE_URL = "https://fedidevs.com"
FROM_EMAIL = "anze@fedidevs.com"
RECIPIENTS = ["anze@pecar.me"]

TOP_ACCOUNTS = 10
TOP_STARTER_PACKS = 5
TOP_COMMUNITIES = 5
MAX_LISTED_INSTANCES = 15


@dataclass
class Metric:
    label: str
    value: int
    previous: int | None = None
    hint: str = ""

    @property
    def delta(self) -> int | None:
        if self.previous is None:
            return None
        return self.value - self.previous

    @property
    def percent(self) -> int | None:
        if not self.previous:
            return None
        return round(self.delta * 100 / self.previous)

    @property
    def trend(self) -> str:
        if not self.delta:
            return "flat"
        return "up" if self.delta > 0 else "down"


def absolute_url(path: str) -> str:
    return f"{SITE_URL}{path}"


def build_weekly_report(now: dt.datetime | None = None) -> dict:
    """Collect everything the weekly email shows for the 7 days ending at today's midnight."""
    now = now or timezone.now()
    week_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = week_end - dt.timedelta(days=7)
    prev_week_start = week_start - dt.timedelta(days=7)
    this_week = {"created_at__gte": week_start, "created_at__lt": week_end}
    last_week = {"created_at__gte": prev_week_start, "created_at__lt": week_start}

    site_week_ago = DailySite.objects.filter(date__lte=week_start.date()).order_by("-date").first()
    daily_now = Daily.objects.filter(date__lte=week_end.date()).order_by("-date").first()
    daily_week_ago = Daily.objects.filter(date__lte=week_start.date()).order_by("-date").first()

    active_users = User.objects.filter(is_active=True)
    new_users = active_users.filter(date_joined__gte=week_start, date_joined__lt=week_end).count()
    new_users_prev = active_users.filter(date_joined__gte=prev_week_start, date_joined__lt=week_start).count()
    follows = FollowClick.objects.filter(**this_week).count()
    follows_prev = FollowClick.objects.filter(**last_week).count()
    follow_alls = FollowAllClick.objects.filter(**this_week).count()
    follow_alls_prev = FollowAllClick.objects.filter(**last_week).count()

    starter_packs = StarterPack.objects.filter(deleted_at__isnull=True)
    new_starter_packs = list(starter_packs.filter(**this_week).select_related("created_by").order_by("created_at"))
    new_starter_packs_prev = starter_packs.filter(**last_week).count()

    instances = Instance.objects.filter(deleted_at__isnull=True)
    new_instances = list(instances.filter(**this_week).order_by("domain").values_list("domain", flat=True))

    headline = [
        Metric("New users", new_users, new_users_prev, f"{active_users.count():,} total"),
        Metric(
            "Weekly active users",
            active_users.filter(last_login__gte=week_start).count(),
            site_week_ago.weekly_active_users if site_week_ago else None,
        ),
        Metric("Follows", follows, follows_prev, f"{FollowClick.objects.count():,} all time"),
        Metric("Follow-all clicks", follow_alls, follow_alls_prev),
        Metric("New starter packs", len(new_starter_packs), new_starter_packs_prev, f"{starter_packs.count():,} total"),
        Metric(
            "Indexed accounts",
            daily_now.total_accounts if daily_now else 0,
            daily_week_ago.total_accounts if daily_week_ago and daily_week_ago != daily_now else None,
        ),
    ]

    top_accounts = (
        AccountLookup.objects.filter(weekly_followers_count__gt=0)
        .select_related("account")
        .order_by("-weekly_followers_count")[:TOP_ACCOUNTS]
    )

    top_starter_packs = [
        (sp, absolute_url(reverse("share_starter_pack", kwargs={"starter_pack_slug": sp.slug})))
        for sp in starter_packs.filter(weekly_follows__gt=0).order_by("-weekly_follows")[:TOP_STARTER_PACKS]
    ]

    conferences = Conference.objects.annotate(num_posts=Count("posts"))
    today = week_end.date()

    return {
        "week_start": week_start.date(),
        "week_end": (week_end - dt.timedelta(days=1)).date(),
        "site_url": SITE_URL,
        "headline": headline,
        "new_users": new_users,
        "follows": follows,
        "top_accounts": top_accounts,
        "top_starter_packs": top_starter_packs,
        "new_starter_packs": [
            (sp, absolute_url(reverse("share_starter_pack", kwargs={"starter_pack_slug": sp.slug})))
            for sp in new_starter_packs
        ],
        "communities": community_growth(daily_now, daily_week_ago),
        "upcoming_conferences": conference_links(
            conferences.filter(
                approved_at__isnull=False, start_date__gte=today, start_date__lt=today + dt.timedelta(days=7)
            )
        ),
        "finished_conferences": conference_links(
            conferences.filter(approved_at__isnull=False, end_date__gte=week_start.date(), end_date__lt=today)
        ),
        "pending_conferences": conference_links(
            conferences.filter(approved_at__isnull=True, archived_date__isnull=True, end_date__gte=today)
        ),
        "new_instances": new_instances[:MAX_LISTED_INSTANCES],
        "new_instances_count": len(new_instances),
        "more_instances_count": max(len(new_instances) - MAX_LISTED_INSTANCES, 0),
        "total_instances": instances.count(),
    }


def community_growth(daily_now: Daily | None, daily_week_ago: Daily | None) -> list[dict]:
    """The languages/frameworks that gained the most indexed accounts over the week."""
    if not daily_now or not daily_week_ago or daily_now == daily_week_ago:
        return []
    growth = []
    for lang in LANGUAGES + FRAMEWORKS:
        current = getattr(daily_now, f"{lang.code}_accounts", 0)
        delta = current - getattr(daily_week_ago, f"{lang.code}_accounts", 0)
        if delta > 0:
            growth.append({"name": lang.name, "emoji": lang.emoji, "total": current, "delta": delta})
    return sorted(growth, key=lambda g: g["delta"], reverse=True)[:TOP_COMMUNITIES]


def conference_links(conferences) -> list[tuple[Conference, str]]:
    return [
        (conf, absolute_url(reverse("conference", kwargs={"conference_slug": conf.slug})))
        for conf in conferences.order_by("start_date")
    ]


def weekly_report_subject(context: dict) -> str:
    start, end = context["week_start"], context["week_end"]
    period = f"{start:%b} {start.day} - {end:%b} {end.day}"
    return f"Fedidevs weekly: {context['new_users']:,} new users, {context['follows']:,} follows ({period})"


def render_weekly_report(context: dict) -> tuple[str, str, str]:
    return (
        weekly_report_subject(context),
        render_to_string("emails/weekly_report.txt", context),
        render_to_string("emails/weekly_report.html", context),
    )


def send_weekly_report(now: dt.datetime | None = None) -> None:
    subject, text, html = render_weekly_report(build_weekly_report(now))
    message = EmailMultiAlternatives(subject, text, FROM_EMAIL, RECIPIENTS)
    message.attach_alternative(html, "text/html")
    message.send(fail_silently=False)
