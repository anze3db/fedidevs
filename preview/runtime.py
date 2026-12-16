"""Runs inside Pyodide. No production settings, credentials or database."""

# ruff: noqa: E402
import datetime as dt
import json
import os
import zoneinfo
from pathlib import Path

zoneinfo.reset_tzpath([str(Path("zones").resolve())])

import django
from django.conf import settings

os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"  # single synchronous browser thread
settings.configure(
    SECRET_KEY=os.urandom(32),
    ROOT_URLCONF="fedidevs.urls",
    ALLOWED_HOSTS=["testserver"],
    CACHES={key: {"BACKEND": "django.core.cache.backends.dummy.DummyCache"} for key in ("default", "memory")},
    STATIC_URL="/static/",
    TIME_ZONE="UTC",
    USE_I18N=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=[
        "django.contrib." + name
        for name in ("admin", "auth", "contenttypes", "sessions", "messages", "staticfiles", "humanize")
    ]
    + [
        "django_cotton.apps.SimpleAppConfig",
        "heroicons",
        "tailwind",
        "theme",
        "accounts",
        "starter_packs",
        "mastodon_auth",
        "stats",
        "posts",
        "confs",
        "announcements",
    ],
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
    TEMPLATES=[
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "OPTIONS": {
                "loaders": ["django_cotton.cotton_loader.Loader", "django.template.loaders.app_directories.Loader"],
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                ],
                "builtins": [
                    "django_cotton.templatetags.cotton",
                    "heroicons.templatetags.heroicons",
                    "django.templatetags.i18n",
                ],
            },
        }
    ],
)
django.setup()
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.utils import timezone

from accounts.models import Account, AccountLookup, Instance
from confs.models import Conference
from mastodon_auth.models import AccountAccess
from mastodon_auth.models import Instance as AuthInstance
from starter_packs.models import StarterPack, StarterPackAccount
from stats.models import store_daily_stats

with connection.schema_editor() as editor:
    for model in apps.get_models():
        editor.create_model(model)

now = timezone.now()
host = "social.example"
server = Instance.objects.create(
    instance=host, domain=host, thumbnail={}, languages=["en"], configuration={}, registrations={}, rules=[]
)
auth = AuthInstance.objects.create(url="https://" + host)
people = []
users = []
for i, name in enumerate(
    [
        "Mira Chen",
        "Leo Costa",
        "Ada Park",
        "Jo Silva",
        "Nora Wolf",
        "Sam Reed",
        "Iris Dias",
        "Emil Khan",
        "Luz Cruz",
        "Max Kim",
        "Ari Fox",
        "Uma Patel",
    ]
):
    username = name.split()[0].lower()
    handle = f"@{username}@{host}"
    topic = ["Python and Django", "Rust and Linux", "JavaScript and React"][i % 3]
    avatar = f"/avatar/{i}"
    person = Account.objects.create(
        account_id=str(i + 1),
        instance=host,
        instance_model=server,
        username=username,
        username_at_instance=handle,
        acct=handle[1:],
        display_name=name,
        locked=False,
        bot=False,
        discoverable=True,
        group=False,
        noindex=False,
        created_at=now - dt.timedelta(days=400),
        last_status_at=now - dt.timedelta(hours=i),
        last_sync_at=now,
        followers_count=3200 - i * 167,
        following_count=50 + i,
        statuses_count=200 + i * 50,
        note=f"Building open source tools with {topic}.",
        url=f"https://{host}/@{username}",
        avatar=avatar,
        avatar_static=avatar,
        emojis=[],
        roles=[],
        fields=[],
        search=f"{name} {topic}",
    )
    AccountLookup.objects.create(
        account=person,
        language=topic.lower().replace(" and ", "\n") + "\n",
        text=person.search,
        followers_count=person.followers_count,
        following_count=person.following_count,
        statuses_count=person.statuses_count,
        account_type="H",
        follower_type="B" if i % 2 else "C",
    )
    user = User.objects.create_user(username=handle)
    AccountAccess.objects.create(user=user, account=person, instance=auth)
    users.append(user)
    people.append(person)

for i, title in enumerate(
    [
        "Python & Django",
        "Rust systems",
        "Frontend friends",
        "Lisbon builders",
        "Open source maintainers",
        "Web accessibility",
    ]
):
    owner = users[i % 4]
    members = people[i % 3 :: 3] if i < 3 else people[i : i + 6]
    pack = StarterPack.objects.create(
        title=title,
        slug=f"demo-{i}",
        description="Meet developers sharing their work, projects and lessons learned.",
        languages=["pt" if i == 3 else "en"],
        created_by=owner,
        published_at=now,
        num_accounts=len(members),
    )
    pack.owners.add(owner)
    for member in members:
        StarterPackAccount.objects.create(starter_pack=pack, account=member, created_by=owner)
Conference.objects.create(
    name="Python by the Sea",
    slug="python-sea",
    tags="#PythonSea",
    location="Lisbon",
    start_date=now.date() + dt.timedelta(days=7),
    end_date=now.date() + dt.timedelta(days=9),
    approved_at=now,
    description="Three days of community talks and sprints.",
)
store_daily_stats()
client = Client(headers={"host": "testserver", "accept": "text/html"})
client.force_login(users[0])


def visit(path, body=None):
    if any(
        part in path.split("?")[0].split("/")
        for part in ("moved-account", "follow", "remote-follow", "admin", "subscribe", "mastodon_logout")
    ):
        return json.dumps({"error": "External services and admin are disabled in this demo."})
    response = client.get(path, follow=True) if body is None else client.post(path, json.loads(body), follow=True)
    return json.dumps(
        {
            "html": response.content.decode(),
            "path": response.wsgi_request.get_full_path(),
            "status": response.status_code,
            "redirect": response.get("HX-Redirect"),
        }
    )


if __name__ == "__main__":
    paths = [
        "/starter-packs/",
        "/starter-packs/?tab=your",
        "/starter-packs/?tab=containing",
        "/?q=",
        "/python/",
        "/django/",
        "/rust/",
        "/linux/",
        "/javascript/",
        "/react/",
        "/conferences/",
        "/python-sea/",
        "/faq/",
        *(f"/s/{pack.slug}/" for pack in StarterPack.objects.all()),
    ]
    pages = {path: json.loads(visit(path)) for path in paths}
    for path, page in pages.items():
        if page["status"] != 200:
            raise ValueError(path)
    print(json.dumps(pages))  # noqa: T201
