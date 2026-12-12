import logging
import re
import time
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.postgres.search import SearchQuery
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.functions import Coalesce, Lower, NullIf
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from mastodon import (
    MastodonError,
    MastodonRatelimitError,
    MastodonUnauthorizedError,
)
from potatoq import shared_task
from potatoq.exceptions import MaxRetriesExceededError

from accounts.management.commands.crawlone import crawlone
from accounts.misskey_api import detect_software
from accounts.models import Account, Instance
from mastodon_auth.models import AccountAccess, AccountFollowing
from mastodon_auth.oauth import Mastodon
from starter_packs.models import (
    COMMON_LANGUAGE_CODES,
    LANGUAGE_CHOICES,
    MAX_LANGUAGES,
    MAX_OWNERS,
    MAX_PINNED_ACCOUNTS,
    PACK_LANGUAGES,
    StarterPack,
    StarterPackAccount,
    StarterPackInvitation,
)
from starter_packs.remote_follow import get_subscribe_url, parse_handle
from starter_packs.splash_images import get_splash_image_signature, render_splash_image
from starter_packs.utils import (
    FollowError,
    MoveCheckError,
    mastodon_moved_to_id,
    misskey_moved_to_id,
    resolve_and_follow_account,
    resolve_and_follow_misskey,
)
from stats.models import FollowAllClick

logger = logging.getLogger(__name__)
username_regex = re.compile(r"^@?([\w0-9._%+-]+)@([\w0-9.-]+\.[\w]{2,})$", re.IGNORECASE | re.UNICODE)


def get_editable_pack(request, slug, **extra):
    """Fetch a starter pack the current user is allowed to edit (an owner), or 404.

    Permission is membership in `owners` — not `created_by`. Filtering the M2M by a
    single user yields at most one row (the through table is unique per pair).
    """
    return get_object_or_404(StarterPack, slug=slug, owners=request.user, **extra)


def pack_header_avatars(pack_ids, limit):
    """Map `starter_pack_id` -> up to `limit` `{avatar, handle, name}` dicts for the
    gradient headers (discoverable accounts on live instances). `handle`/`name`
    feed the per-avatar hover tooltip.

    One bounded query for all packs, grouped/capped in Python — avoids per-card
    N+1 and the ORM's lack of a clean "top N rows per group".
    """
    by_pack = defaultdict(list)
    if not pack_ids:
        return by_pack
    rows = (
        StarterPackAccount.objects.filter(
            starter_pack_id__in=pack_ids,
            account__discoverable=True,
            account__instance_model__isnull=False,
            account__instance_model__deleted_at__isnull=True,
        )
        .order_by("starter_pack_id", "created_at")
        .values_list(
            "starter_pack_id",
            "account__avatar_static",
            "account__username_at_instance",
            "account__display_name",
        )
    )
    for pack_id, avatar, handle, name in rows:
        if avatar and len(by_pack[pack_id]) < limit:
            by_pack[pack_id].append({"avatar": avatar, "handle": handle, "name": name})
    return by_pack


def starter_packs(request):
    tab = request.GET.get("tab")
    if tab not in ("community", "your", "containing"):
        tab = "community"

    order_by = request.GET.get("order_by", "latest")
    if order_by not in ("popular_day", "popular_week", "popular_month", "latest", "oldest"):
        order_by = "latest"

    # Map the order_by parameter to actual database fields
    order_by_mapping = {
        "latest": ["-created_at"],
        "oldest": ["created_at"],
        "popular_day": ["-daily_follows", "-created_at"],
        "popular_week": ["-weekly_follows", "-created_at"],
        "popular_month": ["-monthly_follows", "-created_at"],
    }
    db_order_by = order_by_mapping[order_by]

    starter_packs = StarterPack.objects.none()
    if tab == "community":
        starter_packs = StarterPack.objects.filter(published_at__isnull=False)
    elif tab == "your" and not request.user.is_anonymous:
        # Packs you own (includes ones others added you to), not just ones you created.
        starter_packs = StarterPack.objects.filter(owners=request.user)
    elif tab == "containing" and not request.user.is_anonymous:
        starter_packs = StarterPack.objects.filter(
            id__in=StarterPackAccount.objects.filter(account=request.user.accountaccess.account).values(
                "starter_pack_id"
            )
        )
    elif tab == "containing" and request.GET.get("username"):
        username = request.GET.get("username").lower()
        if username[0] != "@":
            username = "@" + username
        starter_packs = StarterPack.objects.filter(
            id__in=StarterPackAccount.objects.filter(account__username_at_instance=username).values("starter_pack_id")
        )

    starter_packs = (
        starter_packs.filter(
            deleted_at__isnull=True,
        )
        .order_by(*db_order_by)
        .prefetch_related("created_by__accountaccess__account", "owners__accountaccess__account")
    )

    if q := request.GET.get("q", "").replace("\x00", "").strip():
        starter_packs = starter_packs.filter(
            Q(title__icontains=q)
            | Q(description__icontains=q)
            | Q(created_by__username__icontains=q)
            | Q(created_by__accountaccess__account__display_name__icontains=q)
        )

    # Keep only packs tagged with the requested language, when a known code is given.
    language = request.GET.get("language", "")
    if language in {code for code, _name in LANGUAGE_CHOICES}:
        starter_packs = starter_packs.filter(languages__contains=[language])
    else:
        language = ""

    # Only offer languages in the filter that at least one published pack actually
    # uses (plus the current selection, so an active filter stays visible).
    used_language_codes = {language} if language else set()
    for pack_languages in StarterPack.objects.filter(published_at__isnull=False, deleted_at__isnull=True).values_list(
        "languages", flat=True
    ):
        used_language_codes.update(pack_languages)
    filter_languages = [lang for lang in PACK_LANGUAGES if lang.code in used_language_codes]

    paginator = Paginator(starter_packs, 30)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    # A few account avatars per card for the gradient header (one query total).
    avatars = pack_header_avatars([pack.id for pack in page_obj], limit=6)
    for pack in page_obj:
        pack.header_avatars = avatars.get(pack.id, [])

    # Pending owner invitations addressed to the logged-in user, shown for in-app
    # accept/decline (there are no notifications).
    pending_invitations = []
    if not request.user.is_anonymous:
        pending_invitations = list(
            StarterPackInvitation.objects.filter(invited_user=request.user, starter_pack__deleted_at__isnull=True)
            .select_related("starter_pack", "invited_by__accountaccess__account")
            .order_by("created_at")
        )

    return render(
        request,
        "starter_packs.html",
        {
            "page": "starter_packs",
            "page_url": reverse("starter_packs"),
            "page_title": _("Mastodon Starter Pack Directory | Fedidevs"),
            "page_description": _(
                "Discover, create, and share Mastodon starter packs to help new users find interesting accounts to follow."
            ),
            "page_header": "FEDIDEVS",
            "page_image": static("og-starterpacks.png"),
            "page_subheader": "",
            "starter_packs": page_obj,
            "pending_invitations": pending_invitations,
            "containing_username": request.GET.get("username", ""),
            "pack_languages": filter_languages,
            "selected_language": language,
        },
    )


class StarterPackForm(forms.ModelForm):
    languages = forms.MultipleChoiceField(choices=LANGUAGE_CHOICES, required=False)

    class Meta:
        model = StarterPack
        fields = ["title", "description", "languages"]

    def clean_languages(self):
        # MultipleChoiceField already validates each code against the choices; we
        # only need to enforce the count cap here.
        languages = self.cleaned_data["languages"]
        if len(languages) > MAX_LANGUAGES:
            raise forms.ValidationError(_("You can select up to %(max)d languages.") % {"max": MAX_LANGUAGES})
        return languages


@login_required
def add_accounts_to_starter_pack(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    try:
        access_account = request.user.accountaccess.account
    except AccountAccess.DoesNotExist:
        access_account = None
    accounts = (
        Account.objects.filter()
        .prefetch_related("instance_model")
        .annotate(
            in_starter_pack=Exists(
                StarterPackAccount.objects.filter(
                    starter_pack=starter_pack,
                    account_id=OuterRef("pk"),
                )
            ),
            is_pinned=Exists(
                StarterPackAccount.objects.filter(starter_pack=starter_pack, account=OuterRef("pk"), pinned=True),
            ),
            is_followed=Exists(
                AccountFollowing.objects.filter(account=access_account, url=OuterRef("url")),
            ),
        )
        .order_by("-is_followed", "-followers_count")
    )
    is_username = False
    if q := request.GET.get("q", "").replace("\x00", "").strip():
        search = q.lower()
        if search[0] != "@":
            search = "@" + search
        if username_regex.match(search):
            logger.info("Searching for username %s", search)
            is_username = True
            instance_name = search.split("@")[2]
            if Instance.objects.filter(instance=instance_name, deleted_at__isnull=False).exists():
                logger.info("Instance is deleted")
                return render(
                    request,
                    "add_accounts.html",
                    {
                        "page": "starter_packs",
                        "page_title": _("Add accounts to your starter pack"),
                        "page_description": "Add accounts to your starter pack to help new users find interesting accounts to follow.",
                        "page_header": "FEDIDEVS",
                        "page_subheader": "",
                        "q": q,
                        "is_username": is_username,
                        "num_accounts": StarterPackAccount.objects.filter(
                            account__discoverable=True, starter_pack=starter_pack
                        ).count(),
                        "accounts": accounts,
                        "starter_pack": starter_pack,
                        "deleted_instance": instance_name,
                    },
                )
            account = crawlone(user=search[1:])
            if account:
                accounts = accounts.filter(
                    username_at_instance=account.username_at_instance,
                )
        else:
            logger.info("Using full text search for %s", search)
            accounts = accounts.filter(
                search=SearchQuery(search, search_type="websearch"),
                instance_model__isnull=False,
                instance_model__deleted_at__isnull=True,
            )

    paginator = Paginator(accounts.order_by("-followers_count"), 50)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "add_accounts_list.html" if "HX-Request" in request.headers else "add_accounts.html",
        {
            "page": "starter_packs",
            "page_title": _("Add accounts to your starter pack"),
            "page_description": "Add accounts to your starter pack to help new users find interesting accounts to follow.",
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            "q": q,
            "is_username": is_username,
            "num_accounts": StarterPackAccount.objects.filter(
                account__discoverable=True, starter_pack=starter_pack
            ).count(),
            "accounts": page_obj,
            "starter_pack": starter_pack,
        },
    )


@login_required
def review_starter_pack(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    try:
        access_account = request.user.accountaccess.account
    except AccountAccess.DoesNotExist:
        access_account = None
    accounts = (
        Account.objects.prefetch_related("instance_model")
        .annotate(
            in_starter_pack=Exists(
                StarterPackAccount.objects.filter(
                    starter_pack=starter_pack,
                    account_id=OuterRef("pk"),
                )
            ),
            is_pinned=Exists(
                StarterPackAccount.objects.filter(starter_pack=starter_pack, account=OuterRef("pk"), pinned=True),
            ),
            is_followed=Exists(
                AccountFollowing.objects.filter(account=access_account, url=OuterRef("url")),
            ),
        )
        .filter(
            starterpackaccount__starter_pack=starter_pack,
            in_starter_pack=True,
            instance_model__isnull=False,
            instance_model__deleted_at__isnull=True,
        )
        .order_by("-is_followed", "-followers_count")
    )

    paginator = Paginator(accounts, 50)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "review_starter_pack_list.html" if "HX-Request" in request.headers else "review_starter_pack.html",
        {
            "page": "starter_packs",
            "page_title": _("Review your starter pack"),
            "page_description": _("Review your starter pack to make sure everything is in order."),
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            "review": True,
            "num_accounts": StarterPackAccount.objects.filter(
                account__discoverable=True, starter_pack=starter_pack
            ).count(),
            "accounts": page_obj,
            "starter_pack": starter_pack,
        },
    )


@login_required
def edit_starter_pack(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    if request.method == "POST":
        form = StarterPackForm(request.POST, instance=starter_pack)
        if form.is_valid():
            form.save()
            if (
                get_splash_image_signature(starter_pack) != starter_pack.splash_image_signature
                and starter_pack.published_at is not None
            ):
                starter_pack.splash_image_needs_update = True
                starter_pack.save(update_fields=["splash_image_needs_update"])
                transaction.on_commit(
                    lambda: update_starter_pack_splash_images.delay(starter_pack_slug=starter_pack.slug)
                )
            return redirect("edit_accounts_starter_pack", starter_pack_slug=starter_pack.slug)
    else:
        form = StarterPackForm(instance=starter_pack)

    return render(
        request,
        "create_starter_pack.html",
        {
            "page": "starter_packs",
            "page_title": _("Edit your starter pack"),
            "page_description": _("Edit your starter pack to help new users find interesting accounts to follow."),
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            "form": form,
            "pack_languages": PACK_LANGUAGES,
            "common_languages": COMMON_LANGUAGE_CODES,
            "selected_languages": form["languages"].value() or [],
            "max_languages": MAX_LANGUAGES,
            "starter_pack": starter_pack,
        },
    )


def owners_manager_context(starter_pack, q="", owners_error=None):
    """Context for the owners management page/partial (owners_manager.html).

    `owners` is the current owner list; `invitations` are pending owner
    invitations; `search_results` are logged-in fedidevs users (those with an
    AccountAccess) matching `q`, excluding current owners and already-invited users.
    """
    owners = list(starter_pack.owners.select_related("accountaccess__account").order_by("username"))
    invitations = list(
        starter_pack.invitations.select_related("invited_user__accountaccess__account").order_by("created_at")
    )
    taken_ids = [owner.id for owner in owners] + [inv.invited_user_id for inv in invitations]

    search_results = []
    if q:
        search_results = list(
            AccountAccess.objects.select_related("account")
            .filter(
                Q(account__username_at_instance__icontains=q)
                | Q(account__display_name__icontains=q)
                | Q(account__search=SearchQuery(q, search_type="websearch"))
            )
            .exclude(user_id__in=taken_ids)
            .order_by("-account__followers_count")[:20]
        )

    return {
        "starter_pack": starter_pack,
        "owners": owners,
        "owner_count": len(owners),
        "invitations": invitations,
        "max_owners": MAX_OWNERS,
        # Pending invitations count toward the cap so a pack can't over-invite.
        "can_add": len(owners) + len(invitations) < MAX_OWNERS,
        "search_results": search_results,
        "q": q,
        "owners_error": owners_error,
    }


@login_required
def manage_owners(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    q = request.GET.get("q", "").replace("\x00", "").strip()
    # On a live-search request, only the results region is swapped.
    if "HX-Request" in request.headers:
        return render(request, "owners_search_results.html", owners_manager_context(starter_pack, q))
    return render(
        request,
        "manage_owners.html",
        {
            "page": "starter_packs",
            "page_title": _("Manage owners"),
            "page_description": _("Add or remove people who can edit this starter pack."),
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            **owners_manager_context(starter_pack, q),
        },
    )


@require_POST
@login_required
def invite_owner(request, starter_pack_slug, user_id):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    q = request.POST.get("q", "").replace("\x00", "").strip()
    error = None
    if not AccountAccess.objects.filter(user_id=user_id).exists():
        error = _("That person hasn't logged into Fedidevs yet, so they can't be invited.")
    elif starter_pack.owners.filter(pk=user_id).exists():
        pass  # already an owner — no-op
    elif starter_pack.invitations.filter(invited_user_id=user_id).exists():
        pass  # already invited — no-op
    elif starter_pack.owners.count() + starter_pack.invitations.count() >= MAX_OWNERS:
        error = _("This starter pack already has the maximum number of owners and pending invitations.")
    else:
        StarterPackInvitation.objects.create(
            starter_pack=starter_pack, invited_user_id=user_id, invited_by=request.user
        )

    return render(request, "owners_updated.html", owners_manager_context(starter_pack, q, error))


@require_POST
@login_required
def cancel_invitation(request, starter_pack_slug, user_id):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    q = request.POST.get("q", "").replace("\x00", "").strip()
    starter_pack.invitations.filter(invited_user_id=user_id).delete()
    return render(request, "owners_updated.html", owners_manager_context(starter_pack, q))


@require_POST
@login_required
def remove_owner(request, starter_pack_slug, user_id):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    q = request.POST.get("q", "").replace("\x00", "").strip()
    if starter_pack.owners.count() <= 1:
        # The last owner can't be removed — a pack always has at least one editor.
        error = _("A starter pack must have at least one owner.")
        return render(request, "owners_updated.html", owners_manager_context(starter_pack, q, error))

    starter_pack.owners.remove(user_id)

    if user_id == request.user.id:
        # You removed yourself: you can no longer edit this pack, so leave the page.
        response = HttpResponse()
        response["HX-Redirect"] = "/"
        return response

    return render(request, "owners_updated.html", owners_manager_context(starter_pack, q))


@require_POST
@login_required
def accept_invitation(request, starter_pack_slug):
    starter_pack = get_object_or_404(StarterPack, slug=starter_pack_slug, deleted_at__isnull=True)
    invitation = get_object_or_404(StarterPackInvitation, starter_pack=starter_pack, invited_user=request.user)
    if starter_pack.owners.count() >= MAX_OWNERS:
        messages.error(request, _("This starter pack already has the maximum number of owners."))
        return redirect("starter_packs")
    starter_pack.owners.add(request.user)
    invitation.delete()
    messages.success(request, _("You are now an owner of this starter pack."))
    return redirect("share_starter_pack", starter_pack_slug=starter_pack.slug)


@require_POST
@login_required
def decline_invitation(request, starter_pack_slug):
    starter_pack = get_object_or_404(StarterPack, slug=starter_pack_slug, deleted_at__isnull=True)
    StarterPackInvitation.objects.filter(starter_pack=starter_pack, invited_user=request.user).delete()
    return redirect("starter_packs")


class MovedAccountForm(forms.Form):
    old_handle = forms.CharField(max_length=255)

    def clean_old_handle(self):
        parsed = parse_handle(self.cleaned_data["old_handle"])
        if not parsed:
            raise forms.ValidationError(_("Enter your old account as username@instance.org."))
        user, domain = parsed
        return user.lower(), domain.lower()


def moved_to_id(account_access, user, domain):
    """The id (on the logged-in user's instance) of the account `user@domain` moved to."""
    instance = account_access.instance
    if instance.is_misskey:
        return misskey_moved_to_id(instance.url, account_access.access_token, user, domain)
    mastodon = Mastodon(
        api_base_url=instance.url,
        client_id=instance.client_id,
        client_secret=instance.client_secret,
        access_token=account_access.access_token,
        user_agent="fedidevs",
        ratelimit_method="throw",
    )
    return mastodon_moved_to_id(mastodon, instance.url, user, domain)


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


@login_required
def moved_account(request):
    """Take over the starter packs of an account that moved to the logged-in one.

    Proof of ownership is the fediverse move itself: only the owner of the old
    account can point it at a new one (and the new account has to list the old one
    as an alias first). We ask the logged-in user's own instance, with their token,
    where the old account moved to and only proceed if it's this account.
    """
    form = MovedAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user, domain = form.cleaned_data["old_handle"]
        old_handle = f"@{user}@{domain}"
        account_access = request.user.accountaccess
        old_user = User.objects.filter(username=old_handle).exclude(pk=request.user.pk).first()
        packs = list(StarterPack.objects.filter(owners=old_user, deleted_at__isnull=True)) if old_user else []

        error = None
        if not packs:
            error = _("%(handle)s doesn't own any starter packs.") % {"handle": old_handle}
        else:
            try:
                if moved_to_id(account_access, user, domain) != str(account_access.account.account_id):
                    error = _(
                        "%(handle)s hasn't moved to %(current)s. Move your old account to this one first, then try again."
                    ) % {"handle": old_handle, "current": request.user.username}
            except MoveCheckError:
                error = _("Your instance couldn't look up %(handle)s right now, please try again later.") % {
                    "handle": old_handle
                }

        if error:
            form.add_error("old_handle", error)
        else:
            transfer_starter_packs(packs, old_user, request.user)
            logger.info("Moved %d starter packs from %s to %s", len(packs), old_handle, request.user.username)
            messages.success(
                request,
                ngettext(
                    "You now own %(count)d starter pack from %(handle)s.",
                    "You now own %(count)d starter packs from %(handle)s.",
                    len(packs),
                )
                % {"count": len(packs), "handle": old_handle},
            )
            return redirect(reverse("starter_packs") + "?tab=your")

    return render(
        request,
        "moved_account.html",
        {
            "page": "starter_packs",
            "page_title": _("Moved your account?"),
            "form": form,
        },
    )


@login_required
def create_starter_pack(request):
    if request.method == "POST":
        form = StarterPackForm(request.POST)
        if form.is_valid():
            starter_pack = form.save(commit=False)
            starter_pack.created_by = request.user
            starter_pack.save()
            starter_pack.owners.add(request.user)
            starter_pack.slug = urlsafe_base64_encode(str(starter_pack.id).encode())
            starter_pack.save(update_fields=["slug"])
            if get_splash_image_signature(starter_pack) != starter_pack.splash_image_signature:
                starter_pack.splash_image_needs_update = True
                starter_pack.save(update_fields=["splash_image_needs_update"])
                transaction.on_commit(
                    lambda: update_starter_pack_splash_images.delay(starter_pack_slug=starter_pack.slug)
                )
            try:
                starter_pack.save()
                return redirect("edit_accounts_starter_pack", starter_pack_slug=starter_pack.slug)
            except IntegrityError:
                form.add_error(
                    "title",
                    forms.ValidationError(_("You already have a starter pack with this title.")),
                )
    else:
        form = StarterPackForm()

    return render(
        request,
        "create_starter_pack.html",
        {
            "page": "starter_packs",
            "page_title": _("Create a new starter pack"),
            "page_description": _("Create a new starter pack to help new users find interesting accounts to follow."),
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            "form": form,
            "pack_languages": PACK_LANGUAGES,
            "common_languages": COMMON_LANGUAGE_CODES,
            "selected_languages": form["languages"].value() or [],
            "max_languages": MAX_LANGUAGES,
        },
    )


@transaction.atomic
@login_required
def publish_starter_pack(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug)
    if request.method == "POST":
        if starter_pack.published_at:
            starter_pack.published_at = None
            starter_pack.splash_image_needs_update = False
        else:
            starter_pack.published_at = timezone.now()
            if get_splash_image_signature(starter_pack) != starter_pack.splash_image_signature:
                starter_pack.splash_image_needs_update = True
                transaction.on_commit(
                    lambda: update_starter_pack_splash_images.delay(starter_pack_slug=starter_pack.slug)
                )
        starter_pack.save(update_fields=["published_at", "updated_at", "splash_image_needs_update"])

    response = HttpResponse()
    response["HX-Redirect"] = reverse("share_starter_pack", kwargs={"starter_pack_slug": starter_pack.slug})
    return response


@transaction.atomic
@login_required
def toggle_account_to_starter_pack(request, starter_pack_slug, account_id):
    # Check ownership first (M2M join), then take the row lock by pk — applying
    # SELECT ... FOR UPDATE across the owners join is not portable.
    editable = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    starter_pack = get_object_or_404(StarterPack.objects.select_for_update(), pk=editable.pk)
    account = get_object_or_404(Account, id=account_id)
    if StarterPackAccount.objects.filter(starter_pack=starter_pack, account_id=account_id).exists():
        # Deleting the row also drops its `pinned` flag; re-adding starts unpinned.
        StarterPackAccount.objects.filter(
            starter_pack=starter_pack,
            account_id=account_id,
        ).delete()
        account.in_starter_pack = False
    else:
        if StarterPackAccount.objects.filter(starter_pack=starter_pack).count() >= 150:
            return render(
                request,
                "starter_pack_stats.html",
                {
                    "starter_pack": starter_pack,
                    "num_accounts": StarterPackAccount.objects.filter(starter_pack=starter_pack).count(),
                    "error": _("You have reached the maximum number of accounts in a starter pack."),
                },
            )
        if not account.can_add_to_starter_pack:
            return render(
                request,
                "starter_pack_stats.html",
                {
                    "starter_pack": starter_pack,
                    "num_accounts": StarterPackAccount.objects.filter(starter_pack=starter_pack).count(),
                    "error": _("The account cannot be added to the starter pack due to privacy settings."),
                },
            )
        StarterPackAccount.objects.create(
            starter_pack=starter_pack,
            account_id=account_id,
            created_by=request.user,
        )
        account.in_starter_pack = True
    starter_pack.num_accounts = StarterPackAccount.objects.filter(
        starter_pack=starter_pack, account__discoverable=True
    ).count()
    starter_pack.save(update_fields=["num_accounts"])
    if (
        get_splash_image_signature(starter_pack) != starter_pack.splash_image_signature
        and starter_pack.published_at is not None
    ):
        starter_pack.splash_image_needs_update = True
        starter_pack.save(update_fields=["splash_image_needs_update"])
        transaction.on_commit(lambda: update_starter_pack_splash_images.delay(starter_pack_slug=starter_pack.slug))

    account.is_pinned = False
    return render(
        request,
        "starter_pack_stats.html",
        {
            "starter_pack": starter_pack,
            "review": request.POST.get("review"),
            "num_accounts": StarterPackAccount.objects.filter(starter_pack=starter_pack).count(),
            # Swapped out-of-band so the row's pin button matches the new membership state.
            "pin_button_account": account,
        },
    )


def get_preferred_format(request):
    # Check which one of the data formats we can supply (HTML, JSON, ActivityPub)
    # best matches the client's request. There may be a `format` query parameter
    # asking for a specific one. If there isn't, we use HTTP content negotiation
    # to react to the client's `Accept` header. If after that there is still no
    # clear preference, we default to HTML.
    # See also: https://www.w3.org/TR/activitypub/#retrieving-objects

    if request.GET.get("format") in ["activitypub", "json", "html"]:
        return request.GET["format"]

    # Order matters here: If the request has no `Accept` header at all, the function
    # `get_preferred_type` will return the first type instead of `None`. So as our
    # fallback format, `text/html` must be listed first.
    available_types = [
        "text/html",
        "application/json",
        'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
        "application/activity+json",
    ]
    preferred_type = request.get_preferred_type(available_types)
    result = "text/html"  # Default
    if preferred_type in [
        'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
        "application/activity+json",
    ]:
        result = "activitypub"
    elif preferred_type == "application/json":
        result = "json"

    return result


# Sort options for the accounts on a starter pack page (?order_by=). The
# `starterpackaccount` path reuses the join filtered to this pack, so
# `recently_added` orders by when the account was added to *this* pack.
# `created_at` on the through row is only tracked since 2024-11 (see #123), so
# packs older than that sort their early members in near-insertion order.
ACCOUNT_ORDER_BY = {
    "followers": ("-followers_count", "-id"),
    "recently_added": ("-starterpackaccount__created_at", "-id"),
    "last_active": (F("last_status_at").desc(nulls_last=True), "-id"),
    "newest_account": ("-created_at", "-id"),
    "alphabetical": (Lower(Coalesce(NullIf("display_name", Value("")), "username")), "id"),
}


def share_starter_pack(request, starter_pack_slug):
    starter_pack = get_object_or_404(StarterPack, slug=starter_pack_slug, deleted_at__isnull=True)
    order_by = request.GET.get("order_by", "followers")
    if order_by not in ACCOUNT_ORDER_BY:
        order_by = "followers"
    accounts = (
        Account.objects.filter(
            starterpackaccount__starter_pack=starter_pack,
            instance_model__isnull=False,
            instance_model__deleted_at__isnull=True,
            discoverable=True,
        )
        .select_related("accountlookup", "instance_model")
        .annotate(
            is_pinned=Exists(
                StarterPackAccount.objects.filter(starter_pack=starter_pack, account=OuterRef("pk"), pinned=True),
            )
        )
        # Pinned accounts always come first, for every viewer and every sort option:
        .order_by("-is_pinned", *ACCOUNT_ORDER_BY[order_by])
    )

    if get_preferred_format(request) == "json":
        data = {
            "url": request.build_absolute_uri(
                reverse("share_starter_pack", kwargs={"starter_pack_slug": starter_pack.slug})
            ),
            "title": starter_pack.title,
            "description": starter_pack.description,
            "created_by": starter_pack.created_by.username,
            "created_at": starter_pack.created_at,
            "updated_at": starter_pack.updated_at,
            "published_at": starter_pack.published_at,
            "daily_follows": starter_pack.daily_follows,
            "weekly_follows": starter_pack.weekly_follows,
            "monthly_follows": starter_pack.monthly_follows,
            "accounts": [
                {
                    "name": account.name,
                    "handle": account.username_at_instance,
                    "url": account.url,
                    "activitypub_id": account.activitypub_id,
                    "created_at": account.created_at,
                    "followers_count": account.followers_count,
                    "following_count": account.following_count,
                    "statuses_count": account.statuses_count,
                    "bot": account.bot,
                    "discoverable": account.discoverable,
                    "locked": account.locked,
                    "noindex": account.noindex,
                    "avatar": account.avatar,
                    "header": account.avatar,
                }
                for account in accounts
            ],
        }
        if starter_pack.splash_image:
            data["splash_image"] = request.build_absolute_uri(starter_pack.splash_image.url)
        response = JsonResponse(data, status=200, content_type="application/json; charset=utf-8")
        return response
    elif get_preferred_format(request) == "activitypub":
        author = starter_pack.created_by.accountaccess.account
        # Accounts without a stored ActivityPub ID are left out (and the author's
        # attributedTo, which is optional) rather than failing the whole pack. The
        # nightly `webfinger` backfill fills them in over time.
        activitypub_ids = list(accounts.values_list("activitypub_id", flat=True))
        items = [activitypub_id for activitypub_id in activitypub_ids if activitypub_id]
        if missing := len(activitypub_ids) - len(items):
            logger.info("Starter pack %s: %d accounts without an ActivityPub ID left out", starter_pack.slug, missing)
        if starter_pack.splash_image:
            splash_image_uri = starter_pack.splash_image.url
        else:
            splash_image_uri = static("og-starterpack.png")
        data = {
            "@context": "https://www.w3.org/ns/activitystreams",
            "type": "Collection",
            "id": request.build_absolute_uri(
                reverse("share_starter_pack", kwargs={"starter_pack_slug": starter_pack.slug})
            ),
            "name": re.sub(r":\w+:", "", starter_pack.title).strip(),
            "summary": starter_pack.description,
            "published": starter_pack.created_at,
            "updated": starter_pack.updated_at,
            "image": {
                "type": "Image",
                "mediaType": "image/png",
                "url": request.build_absolute_uri(splash_image_uri),
                # In The ActivityPub ecosystem, the `summary` property is commonly used for image
                # alt text (analogous to the HTML `alt` attribute). We want to emphasize for other
                # implementers and consumers that this is possible here. However, we supply an empty
                # string as our alt text because our starter pack splash images are presumed to be
                # “either decorative or supplemental to the rest of the content, redundant with
                # some other information in the document” (WHATWG HTML Living Standard on what it
                # means when the alt attribute is the empty string). That is, people who do not see
                # the image lose no information since the title and content of the starter pack are
                # right here in the same document.
                "summary": "",
            },
            "generator": {
                "type": "Application",
                "name": "Fedidevs",
                "url": request.build_absolute_uri("/"),
            },
            "totalItems": len(items),
            "items": items,
        }
        if author.activitypub_id:
            data["attributedTo"] = author.activitypub_id
        else:
            logger.info("Starter pack %s: author has no ActivityPub ID, attributedTo left out", starter_pack.slug)
        response = JsonResponse(data, status=200, content_type="application/activity+json; charset=utf-8")
        return response

    if request.user.is_authenticated:
        # Annotate whether the current request user is following the account:
        try:
            access_account = request.user.accountaccess.account
        except AccountAccess.DoesNotExist:
            access_account = None

        accounts = accounts.annotate(
            is_following=Exists(
                AccountFollowing.objects.filter(account=access_account, url=OuterRef("url")),
            )
        )

    paginator = Paginator(accounts, 50)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    owners = list(starter_pack.owners.select_related("accountaccess__account").order_by("username"))
    is_owner = request.user.is_authenticated and any(owner.id == request.user.id for owner in owners)
    header_avatars = pack_header_avatars([starter_pack.id], limit=18).get(starter_pack.id, [])

    return render(
        request,
        "starter_pack_accounts.html" if "HX-Request" in request.headers else "share_starter_pack.html",
        {
            "page_title": re.sub(r":\w+:", "", starter_pack.title).strip() + _(" - Mastodon Starter Pack"),
            "page": "starter_packs",
            "page_url": reverse("share_starter_pack", kwargs={"starter_pack_slug": starter_pack_slug}),
            "page_header": "FEDIDEVS",
            "page_subheader": "",
            "page_image": starter_pack.splash_image.url if starter_pack.splash_image else static("og-starterpack.png"),
            "page_description": starter_pack.description,
            "starter_pack": starter_pack,
            "order_by": order_by,
            # Adds the handle-based remote-follow option to the auth modal
            # (login_form.html) for visitors whose server has no OAuth/MiAuth.
            "remote_follow_url": reverse("remote_follow_starter_pack", kwargs={"starter_pack_slug": starter_pack.slug}),
            "is_owner": is_owner,
            "owners": owners,
            "header_avatars": header_avatars,
            "num_accounts": starter_pack.num_accounts,
            "num_hidden_accounts": Account.objects.exclude(
                discoverable=True, instance_model__isnull=False, instance_model__deleted_at__isnull=True
            )
            .filter(starterpackaccount__starter_pack=starter_pack)
            .count(),
            "accounts": page_obj,
        },
    )


@login_required
@require_POST
def toggle_pin_in_starter_pack(request, starter_pack_slug, account_id):
    starter_pack = get_editable_pack(request, starter_pack_slug, deleted_at__isnull=True)
    starter_pack_account = (
        StarterPackAccount.objects.select_related("account")
        .filter(starter_pack=starter_pack, account_id=account_id)
        .first()
    )
    if starter_pack_account is None:
        # The account was removed from the pack (e.g. in another tab) after the
        # button was rendered — swap in the disabled state instead of 404ing.
        account = get_object_or_404(Account, pk=account_id)
        account.is_pinned = False
        account.in_starter_pack = False
        return render(
            request,
            "starter_pack_pin_button.html",
            {"account": account, "starter_pack": starter_pack},
        )

    pin_limit_reached = False
    if starter_pack_account.pinned:
        starter_pack_account.pinned = False
        starter_pack_account.save(update_fields=["pinned"])
    elif StarterPackAccount.objects.filter(starter_pack=starter_pack, pinned=True).count() >= MAX_PINNED_ACCOUNTS:
        pin_limit_reached = True
    else:
        starter_pack_account.pinned = True
        starter_pack_account.save(update_fields=["pinned"])

    account = starter_pack_account.account
    account.is_pinned = starter_pack_account.pinned
    account.in_starter_pack = True

    return render(
        request,
        "starter_pack_pin_button.html",
        {
            "account": account,
            "starter_pack": starter_pack,
            "pin_limit_reached": pin_limit_reached,
            "max_pinned_accounts": MAX_PINNED_ACCOUNTS,
        },
    )


@login_required
def delete_starter_pack(request, starter_pack_slug):
    starter_pack = get_editable_pack(request, starter_pack_slug)
    if request.method == "POST":
        starter_pack.deleted_at = timezone.now()
        starter_pack.save(update_fields=["deleted_at"])
    else:
        return render(
            request,
            "delete_starter_pack.html",
            {
                "page": "starter_packs",
                "starter_pack": starter_pack,
            },
        )

    return redirect("starter_packs")


@login_required
def follow_starter_pack(request, starter_pack_slug):
    starter_pack = get_object_or_404(StarterPack, slug=starter_pack_slug, deleted_at__isnull=True)
    account_access = request.user.accountaccess
    instance = account_access.instance
    if not instance.is_misskey:
        # Check the token before claiming success: if the user revoked our
        # access on their instance, follow_bg would silently fail every follow.
        mastodon = Mastodon(
            api_base_url=instance.url,
            client_id=instance.client_id,
            client_secret=instance.client_secret,
            access_token=account_access.access_token,
            user_agent="fedidevs",
        )
        try:
            mastodon.account_verify_credentials()
        except MastodonUnauthorizedError:
            logger.info("follow_starter_pack token revoked for %s", request.user.username)
            auth_logout(request)
            messages.error(
                request,
                _(
                    "Your instance no longer allows fedidevs to follow accounts for you. "
                    "Please log in again to follow this starter pack."
                ),
            )
            return redirect("share_starter_pack", starter_pack_slug=starter_pack.slug)
        except MastodonError:
            logger.info("follow_starter_pack could not verify credentials for %s", request.user.username)
            messages.error(request, _("Couldn't reach your instance. Please try again later."))
            return redirect("share_starter_pack", starter_pack_slug=starter_pack.slug)

    accounts = Account.objects.filter(
        starterpackaccount__starter_pack=starter_pack,
        instance_model__deleted_at__isnull=True,
    ).select_related("accountlookup", "instance_model")
    account_following = []
    for account in accounts:
        account_following.append(AccountFollowing(account=account_access.account, url=account.url))

    AccountFollowing.objects.bulk_create(account_following, ignore_conflicts=True)
    transaction.on_commit(lambda: follow_bg.delay(request.user.id, starter_pack_slug))
    FollowAllClick.objects.create(user=request.user, starter_pack=starter_pack)
    messages.success(request, _("Following all accounts in the starter pack. 🎉"))

    return redirect("share_starter_pack", starter_pack_slug=starter_pack.slug)


@require_POST
def remote_follow_starter_pack(request, starter_pack_slug):
    """Follow a starter pack from servers our OAuth/MiAuth login can't reach.

    The visitor gives their fediverse handle; we resolve their server's OStatus
    subscribe template via WebFinger and redirect them to it with this pack's
    URL (which doubles as its ActivityPub Collection id) as the ``uri`` param.
    Whether a whole Collection can be imported is up to their server — the
    WordPress ActivityPub plugin supports it, Mastodon does not (Mastodon users
    get the OAuth login instead).
    """
    starter_pack = get_object_or_404(StarterPack, slug=starter_pack_slug, deleted_at__isnull=True)
    pack_url = reverse("share_starter_pack", kwargs={"starter_pack_slug": starter_pack.slug})

    parsed = parse_handle(request.POST.get("handle", ""))
    if not parsed:
        messages.error(request, _("Please enter a fediverse handle like @you@example.social."))
        return redirect(pack_url)

    user, domain = parsed
    if (detect_software(domain) or "").lower() == "mastodon":
        # Mastodon can't follow an ActivityPub Collection, so its
        # authorize_interaction page would just fail. Point them at the login.
        messages.error(
            request,
            _(
                "%(domain)s runs Mastodon, which can't follow a starter pack with a remote follow. "
                "Remote follow currently only works with WordPress sites using the ActivityPub plugin."
            )
            % {"domain": domain},
        )
        return redirect(pack_url)

    # The pack URL must match the Collection id served by share_starter_pack
    # (same build_absolute_uri) so servers that verify the fetched object's id
    # against the requested uri accept it.
    subscribe_url = get_subscribe_url(user, domain, request.build_absolute_uri(pack_url))
    if not subscribe_url:
        messages.error(
            request,
            _(
                "Couldn't find a remote follow endpoint for %(handle)s. "
                "Check the handle, or sign in with your instance instead."
            )
            % {"handle": f"@{user}@{domain}"},
        )
        return redirect(pack_url)

    return redirect(subscribe_url)


@shared_task
def update_starter_pack_splash_images(starter_pack_slug: str):
    starter_pack = StarterPack.objects.get(slug=starter_pack_slug)
    render_splash_image(starter_pack=starter_pack, host_attribution="fedidevs.com")


# Mastodon limits follows (400 a day per account), so a big pack can run out of
# follows part way. Rather than sleep until the limit resets (past the task's time
# limit), follow_bg reschedules itself from the account it stopped at.
FOLLOW_BG_MIN_RETRY_DELAY = 60
FOLLOW_BG_MAX_RETRY_DELAY = 24 * 60 * 60


def ratelimit_retry_delay(mastodon) -> float:
    """Seconds until the client's rate limit resets, kept within sane bounds."""
    delay = mastodon.ratelimit_reset - time.time()
    return min(max(delay, FOLLOW_BG_MIN_RETRY_DELAY), FOLLOW_BG_MAX_RETRY_DELAY)


@shared_task(bind=True)
def follow_bg(self, user_id: int, starter_pack_slug: str, start_from_id: int = 0):
    user = User.objects.get(pk=user_id)
    account_access = user.accountaccess
    instance = account_access.instance

    mastodon = None
    if not instance.is_misskey:
        mastodon = Mastodon(
            api_base_url=instance.url,
            client_id=instance.client_id,
            client_secret=instance.client_secret,
            access_token=account_access.access_token,
            user_agent="fedidevs",
            ratelimit_method="throw",
        )

    starter_pack_accounts = Account.objects.filter(
        starterpackaccount__starter_pack__slug=starter_pack_slug,
        instance_model__deleted_at__isnull=True,
        discoverable=True,
        pk__gte=start_from_id,
    ).order_by("pk")

    for account in starter_pack_accounts:
        if account == account_access.account:
            # Skip self
            continue

        try:
            if instance.is_misskey:
                resolve_and_follow_misskey(instance.url, account_access.access_token, account)
            else:
                resolve_and_follow_account(mastodon, account, instance)
        except FollowError as e:
            if isinstance(e.__cause__, MastodonUnauthorizedError):
                # The token was revoked; every remaining follow would fail too.
                logger.info("%s token unauthorized, stopping follow_bg", user.username)
                break
            if isinstance(e.__cause__, MastodonRatelimitError):
                delay = ratelimit_retry_delay(mastodon)
                logger.info("%s rate limited, resuming follow_bg in %ds", user.username, delay)
                try:
                    self.retry(kwargs={"start_from_id": account.pk}, countdown=delay)
                except MaxRetriesExceededError:
                    logger.info("%s still rate limited, giving up on follow_bg", user.username)
                    break
            logger.info("%s failed to follow in bg %s", user.username, account.username_at_instance, exc_info=True)
            continue
