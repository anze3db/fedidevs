import datetime as dt
from io import StringIO

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from model_bakery import baker

from accounts.models import LANGUAGES, Account, AccountLookup, Instance
from confs.models import Conference
from posts.models import Post
from starter_packs.models import StarterPack
from stats.management.commands.dailypackstats import starter_pack_stats
from stats.models import Daily, DailySite, FollowAllClick, FollowClick, store_daily_stats
from stats.weekly_report import build_weekly_report, send_weekly_report


# Create your tests here.
class TestStats(TestCase):
    def test_all_daily_lang_stats(self):
        for lang in LANGUAGES:
            self.assertTrue(
                hasattr(Daily, lang.code + "_accounts"),
                f"{lang.code} missing from Daily model.",
            )

    def test_store_daily_stats(self):
        store_daily_stats()
        daily = Daily.objects.get(date=timezone.now().date())

        self.assertEqual(daily.total_accounts, 0)
        self.assertEqual(daily.python_accounts, 0)

    def test_store_daily_stats_with_accounts(self):
        account = Account.objects.create(
            account_id="2",
            instance="fosstodon.org",
            username="fosstest",
            acct="fosstest",
            display_name="Test Foss",
            locked=False,
            bot=False,
            discoverable=True,
            group=False,
            created_at="2021-01-01T00:00:00.000000+00:00",
            last_status_at="2021-01-01T00:00:00.000000+00:00",
            last_sync_at="2021-01-01T00:00:00.000000+00:00",
            followers_count=0,
            following_count=0,
            statuses_count=0,
            note="",
            url="https://fosstodon.org/@fosstest",
            avatar="https://fosstodon.org/@fosstest/avatar",
            avatar_static="https://fosstodon.org/@fosstest/avatar",
            header="https://fosstodon.org/@fosstest/header",
            header_static="https://fosstodon.org/@fosstest/header",
            emojis=[],
            roles=[],
            fields=[],
        )
        AccountLookup.objects.create(account=account, language="python\n")

        store_daily_stats()
        daily = Daily.objects.get(date=timezone.now().date())

        self.assertEqual(daily.total_accounts, 1)
        self.assertEqual(daily.python_accounts, 1)

    def test_posts_from_yesterday_are_updated(self):
        today = timezone.now()
        yesterday = today - dt.timedelta(days=1)

        yesterday_stats = Daily.objects.create(
            date=yesterday.date(),
            total_accounts=2,
            python_accounts=1,
            javascript_accounts=1,
            rust_accounts=0,
            ruby_accounts=0,
            golang_accounts=0,
            java_accounts=0,
            kotlin_accounts=0,
            scala_accounts=0,
            swift_accounts=0,
            csharp_accounts=0,
            fsharp_accounts=0,
            dotnet_accounts=0,
            cpp_accounts=0,
            linux_accounts=0,
            haskell_accounts=0,
            ocaml_accounts=0,
            nix_accounts=0,
            opensource_accounts=0,
            php_accounts=0,
        )
        account = Account.objects.create(
            account_id="2",
            instance="fosstodon.org",
            username="fosstest",
            acct="fosstest",
            display_name="Test Foss",
            locked=False,
            bot=False,
            discoverable=True,
            group=False,
            created_at="2021-01-01T00:00:00.000000+00:00",
            last_status_at="2021-01-01T00:00:00.000000+00:00",
            last_sync_at="2021-01-01T00:00:00.000000+00:00",
            followers_count=0,
            following_count=0,
            statuses_count=0,
            note="",
            url="https://fosstodon.org/@fosstest",
            avatar="https://fosstodon.org/@fosstest/avatar",
            avatar_static="https://fosstodon.org/@fosstest/avatar",
            header="https://fosstodon.org/@fosstest/header",
            header_static="https://fosstodon.org/@fosstest/header",
            emojis=[],
            roles=[],
            fields=[],
        )
        AccountLookup.objects.create(account=account, language="python\n")
        Post.objects.create(
            account=account,
            post_id="0",
            url="https://fosstodon.org/@fosstest/1",
            created_at=yesterday.isoformat(),
            content="Hello, world!",
            reblog=False,
            sensitive=False,
            spoiler_text="",
            visibility="public",
            language="python",
            emojis=[],
            replies_count=0,
            reblogs_count=0,
            favourites_count=0,
            mentions=[],
            tags=[],
        )
        Post.objects.create(
            account=account,
            post_id="1",
            url="https://fosstodon.org/@fosstest/1",
            created_at=today.isoformat(),
            content="Hello, world!",
            reblog=False,
            sensitive=False,
            spoiler_text="",
            visibility="public",
            language="python",
            replies_count=0,
            reblogs_count=0,
            favourites_count=0,
            emojis=[],
            mentions=[],
            tags=[],
        )
        store_daily_stats()

        # make sure this doesn't change
        yesterday_stats.refresh_from_db()
        self.assertEqual(yesterday_stats.total_posts, 0)
        self.assertEqual(yesterday_stats.python_posts, 0)
        self.assertEqual(yesterday_stats.total_accounts, 2)

        today_stats = Daily.objects.get(date=today.date())
        self.assertEqual(today_stats.total_posts, 2)
        self.assertEqual(today_stats.python_posts, 2)
        self.assertEqual(today_stats.total_accounts, 1)


class TestStarterPackStats(TestCase):
    def test_starter_pack_stats(self):
        # Create a test starter pack using baker
        self.starter_pack = baker.make(StarterPack)

        # Create test users with baker
        self.user1 = baker.make(User)
        self.user2 = baker.make(User)
        self.user3 = baker.make(User)
        self.user4 = baker.make(User)

        # Set up current time for consistent testing
        self.now = timezone.now()
        self.yesterday = self.now - dt.timedelta(days=1)
        self.last_week = self.now - dt.timedelta(days=6)
        self.last_month = self.now - dt.timedelta(days=25)

        # User 1 clicked multiple times
        baker.make(
            FollowAllClick, starter_pack=self.starter_pack, user=self.user1, created_at=self.now - dt.timedelta(hours=1)
        )
        baker.make(
            FollowAllClick, starter_pack=self.starter_pack, user=self.user1, created_at=self.now - dt.timedelta(hours=2)
        )

        # User 2 clicked once this week
        baker.make(FollowAllClick, starter_pack=self.starter_pack, user=self.user2, created_at=self.last_week)

        # User 3 clicked once this month
        baker.make(FollowAllClick, starter_pack=self.starter_pack, user=self.user3, created_at=self.last_month)

        # User 4 clicked outside the monthly window
        baker.make(
            FollowAllClick, starter_pack=self.starter_pack, user=self.user4, created_at=self.now - dt.timedelta(days=40)
        )

        starter_pack_stats()
        self.starter_pack.refresh_from_db()

        self.assertEqual(self.starter_pack.daily_follows, 1)  # Only user1 in the last day
        self.assertEqual(self.starter_pack.weekly_follows, 2)  # user1 and user2 in the last week
        self.assertEqual(self.starter_pack.monthly_follows, 3)  # user1, user2, and user3 in the last month


# A Monday morning: the report covers Mon Nov 23 - Sun Nov 29.
REPORT_NOW = dt.datetime(2026, 11, 30, 3, 0, tzinfo=dt.UTC)
THIS_WEEK = REPORT_NOW - dt.timedelta(days=3)
LAST_WEEK = REPORT_NOW - dt.timedelta(days=10)


def make_daily(date, **counts):
    zeroes = {field.name: 0 for field in Daily._meta.fields if field.name.endswith(("_accounts", "_posts"))}
    return Daily.objects.create(date=date, **(zeroes | counts))


class TestWeeklyReport(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = baker.make(User, username="packmaker", date_joined=THIS_WEEK)
        baker.make(User, date_joined=THIS_WEEK)
        baker.make(User, date_joined=LAST_WEEK, last_login=THIS_WEEK)
        baker.make(User, date_joined=LAST_WEEK - dt.timedelta(days=30), is_active=False)

        baker.make(FollowClick, user=cls.user, created_at=THIS_WEEK, _quantity=3)
        baker.make(FollowClick, user=cls.user, created_at=LAST_WEEK, _quantity=2)
        baker.make(FollowClick, user=cls.user, created_at=REPORT_NOW - dt.timedelta(hours=1))

        cls.popular_pack = baker.make(
            StarterPack,
            title="Pythonistas",
            slug="pythonistas",
            created_by=cls.user,
            created_at=LAST_WEEK,
            published_at=LAST_WEEK,
            weekly_follows=7,
        )
        baker.make(FollowAllClick, user=cls.user, starter_pack=cls.popular_pack, created_at=THIS_WEEK)
        cls.new_pack = baker.make(
            StarterPack, title="Rustaceans", slug="rustaceans", created_by=cls.user, created_at=THIS_WEEK
        )
        baker.make(StarterPack, created_by=cls.user, created_at=THIS_WEEK, deleted_at=THIS_WEEK)

        cls.grower = baker.make(
            Account,
            username="grower",
            acct="grower@fosstodon.org",
            display_name="Fast Grower",
            url="https://fosstodon.org/@grower",
            followers_count=1234,
        )
        baker.make(AccountLookup, account=cls.grower, weekly_followers_count=56)
        baker.make(AccountLookup, account=baker.make(Account), weekly_followers_count=0)

        baker.make(Instance, instance="new.social", domain="new.social", created_at=THIS_WEEK)
        baker.make(Instance, instance="old.social", domain="old.social", created_at=LAST_WEEK)

        today = REPORT_NOW.date()
        cls.upcoming = baker.make(
            Conference,
            name="PyCon Upcoming",
            slug="pycon-upcoming",
            start_date=today + dt.timedelta(days=2),
            end_date=today + dt.timedelta(days=4),
            approved_at=LAST_WEEK,
        )
        cls.finished = baker.make(
            Conference,
            name="RustConf Finished",
            slug="rustconf-finished",
            start_date=today - dt.timedelta(days=6),
            end_date=today - dt.timedelta(days=4),
            approved_at=LAST_WEEK,
        )
        cls.pending = baker.make(
            Conference,
            name="DjangoCon Pending",
            slug="djangocon-pending",
            start_date=today + dt.timedelta(days=60),
            end_date=today + dt.timedelta(days=62),
            approved_at=None,
        )

        week_start = (REPORT_NOW - dt.timedelta(days=7)).date()
        make_daily(week_start, total_accounts=100, python_accounts=40, rust_accounts=10)
        make_daily(today, total_accounts=130, python_accounts=45, rust_accounts=30)
        baker.make(
            DailySite,
            date=week_start,
            weekly_active_users=4,
            total_users=0,
            daily_active_users=0,
            monthly_active_users=0,
            total_follows=0,
            daily_follows=0,
            weekly_follows=0,
            monthly_follows=0,
        )

    def test_headline_compares_with_the_previous_week(self):
        report = build_weekly_report(REPORT_NOW)
        metrics = {metric.label: metric for metric in report["headline"]}

        self.assertEqual((metrics["New users"].value, metrics["New users"].previous), (2, 1))
        self.assertEqual(metrics["New users"].hint, "3 total")
        self.assertEqual((metrics["Weekly active users"].value, metrics["Weekly active users"].previous), (1, 4))
        self.assertEqual(metrics["Weekly active users"].trend, "down")
        self.assertEqual((metrics["Follows"].value, metrics["Follows"].previous), (3, 2))
        self.assertEqual(metrics["Follows"].percent, 50)
        self.assertEqual((metrics["Follow-all clicks"].value, metrics["Follow-all clicks"].previous), (1, 0))
        self.assertIsNone(metrics["Follow-all clicks"].percent)
        self.assertEqual((metrics["New starter packs"].value, metrics["New starter packs"].previous), (1, 1))
        self.assertEqual(metrics["New starter packs"].trend, "flat")
        self.assertEqual((metrics["Indexed accounts"].value, metrics["Indexed accounts"].previous), (130, 100))

    def test_lists(self):
        report = build_weekly_report(REPORT_NOW)

        self.assertEqual(report["week_start"], dt.date(2026, 11, 23))
        self.assertEqual(report["week_end"], dt.date(2026, 11, 29))
        self.assertEqual([lookup.account for lookup in report["top_accounts"]], [self.grower])
        self.assertEqual([pack for pack, _ in report["top_starter_packs"]], [self.popular_pack])
        self.assertEqual(report["new_starter_packs"], [(self.new_pack, "https://fedidevs.com/s/rustaceans/")])
        self.assertEqual(
            [(c["name"], c["delta"], c["total"]) for c in report["communities"]], [("Rust", 20, 30), ("Python", 5, 45)]
        )
        self.assertEqual([c for c, _ in report["upcoming_conferences"]], [self.upcoming])
        self.assertEqual([c for c, _ in report["finished_conferences"]], [self.finished])
        self.assertEqual([c for c, _ in report["pending_conferences"]], [self.pending])
        self.assertEqual(report["new_instances"], ["new.social"])
        self.assertEqual(report["total_instances"], 2)

    def test_send_weekly_report(self):
        send_weekly_report(REPORT_NOW)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "Fedidevs weekly: 2 new users, 3 follows (Nov 23 - Nov 29)")
        self.assertEqual(message.to, ["anze@pecar.me"])
        self.assertIn("+56 grower@fosstodon.org", message.body)
        self.assertIn("https://fedidevs.com/pycon-upcoming/", message.body)
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertIn("Fast Grower", html)
        self.assertIn('href="https://fedidevs.com/s/pythonistas/"', html)
        self.assertIn("1 awaiting review", html)
        self.assertIn("new.social", html)

    def test_dry_run_prints_without_sending(self):
        out = StringIO()
        call_command("weeklyreport", "--dry-run", stdout=out)

        self.assertIn("FEDIDEVS WEEKLY", out.getvalue())
        self.assertEqual(mail.outbox, [])


class TestEmptyWeeklyReport(TestCase):
    def test_renders_without_any_data(self):
        send_weekly_report(REPORT_NOW)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Fedidevs weekly: 0 new users, 0 follows (Nov 23 - Nov 29)")
        self.assertIn("No follower growth this week.", message.body)
        self.assertIn("No new instances this week.", message.alternatives[0][0])


class TestDailyAccountStats(TestCase):
    def test_stores_site_stats_without_sending_email(self):
        user = baker.make(User, date_joined=timezone.now())
        baker.make(FollowClick, user=user)

        call_command("dailyaccountstats")

        site = DailySite.objects.get(date=timezone.now().date())
        self.assertEqual(site.total_users, 1)
        self.assertEqual(site.total_follows, 1)
        self.assertEqual(mail.outbox, [])
