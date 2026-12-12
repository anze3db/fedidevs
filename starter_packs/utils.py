import logging

from django.utils.translation import gettext as _
from mastodon import (
    Mastodon,
    MastodonAPIError,
    MastodonBadGatewayError,
    MastodonError,
    MastodonInternalServerError,
    MastodonNetworkError,
    MastodonNotFoundError,
    MastodonRatelimitError,
    MastodonServiceUnavailableError,
    MastodonUnauthorizedError,
    MastodonVersionError,
)

from accounts.misskey_api import MisskeyError, follow_user, resolve_actor_id, show_user

logger = logging.getLogger(__name__)


class FollowError(Exception):
    """Exception raised when account resolution or follow operation fails."""

    pass


class MoveCheckError(Exception):
    """The user's instance couldn't tell us whether an account has moved."""


def mastodon_moved_to_id(mastodon: Mastodon, instance_url: str, user: str, domain: str) -> str | None:
    """Ask the logged-in user's own Mastodon instance where `user@domain` moved to.

    Returns the id, local to that instance, of the account `user@domain` moved
    to, or None if it doesn't exist there or hasn't moved. The user's instance
    has processed the Move (it hosts the move target), so this works even when
    the old instance is gone or only answers signed requests.

    Raises:
        MoveCheckError: if the instance can't be asked.
    """
    acct = user if domain.lower() == instance_url.lower() else f"{user}@{domain}"
    try:
        try:
            old_account = mastodon.account_lookup(acct=acct)
        except MastodonNotFoundError, MastodonVersionError:
            results = mastodon.account_search(q=f"@{user}@{domain}", resolve=True, limit=1)
            if not results or results[0]["acct"].lower() != acct.lower():
                return None
            old_account = results[0]
    except MastodonError as e:
        logger.info("Could not look up %s@%s on %s", user, domain, instance_url)
        raise MoveCheckError from e
    moved = old_account.get("moved")
    return str(moved["id"]) if moved else None


def misskey_moved_to_id(instance_url: str, token: str, user: str, domain: str) -> str | None:
    """Misskey-family counterpart of mastodon_moved_to_id (`movedTo` on users/show)."""
    host = None if domain.lower() == instance_url.lower() else domain
    try:
        old_account = show_user(instance_url, token, user, host)
    except MisskeyError as e:
        logger.info("Could not look up %s@%s on %s", user, domain, instance_url)
        raise MoveCheckError from e
    moved_to = (old_account or {}).get("movedTo")
    return str(moved_to) if moved_to else None


def resolve_and_follow_misskey(instance_url: str, token: str, account) -> None:
    """Resolve and follow an account from a Misskey-family instance (native API).

    Native counterpart of resolve_and_follow_account: resolve the target's
    ActivityPub actor URI to a local user id via /api/ap/show, then follow it
    via /api/following/create.

    Raises:
        FollowError: if the account can't be resolved or the follow fails.
    """
    uri = account.activitypub_id or account.url
    user_id = resolve_actor_id(instance_url, token, uri)
    if not user_id:
        logger.info("Could not resolve %s on %s", account.username_at_instance, instance_url)
        raise FollowError(_("Account not found on instance"))
    try:
        follow_user(instance_url, token, user_id)
    except MisskeyError as e:
        logger.info("Misskey follow failed for %s: %s", account.username_at_instance, e)
        raise FollowError(_("Failed to follow")) from e


def resolve_and_follow_account(mastodon: Mastodon, account, instance):
    """
    Resolve an account on a specific Mastodon instance and follow it.

    Args:
        mastodon: Mastodon API client instance
        account: Account object with username_at_instance, instance, account_id, url attributes
        instance: Instance object with url attribute

    Raises:
        FollowError: If account resolution or follow operation fails
    """
    # Determine the account ID to follow
    if account.instance == instance.url:
        account_id = account.account_id
    else:
        try:
            local_account = mastodon.account_lookup(acct=account.username_at_instance)
        except (MastodonNotFoundError, MastodonVersionError, MastodonInternalServerError) as e:
            # Attempt to resolve through search:
            try:
                local_accounts = mastodon.account_search(q=account.username_at_instance, resolve=True, limit=1)
            except MastodonServiceUnavailableError as inner_e:
                logger.info("Service unavailable when searching for %s", account.username_at_instance)
                raise FollowError(_("Service unavailable")) from inner_e
            except MastodonRatelimitError as inner_e:
                raise FollowError(_("Rate limited")) from inner_e
            except Exception as inner_e:
                logger.info("Unknown error when searching for %s", account.username_at_instance)
                raise FollowError(_("Unknown error")) from inner_e
            if not local_accounts:
                logger.info("Account not found on instance %s", account.username_at_instance)
                raise FollowError(_("Account not found on instance")) from e
            local_account = local_accounts[0]
            if local_account["acct"].lower() != account.username_at_instance[1:]:
                logger.info(
                    "Account mismatch %s %s",
                    account.username_at_instance[1:],
                    local_account["acct"],
                )
                raise FollowError(_("Account not found")) from e
        except MastodonUnauthorizedError as e:
            logger.info("Not authorized %s", account.username_at_instance)
            raise FollowError(_("Not Authorized")) from e
        except MastodonRatelimitError as e:
            raise FollowError(_("Rate limited")) from e
        except MastodonNetworkError as e:
            logger.info("Network error when looking up %s", account.username_at_instance)
            raise FollowError(_("Network error")) from e
        except MastodonAPIError as e:
            logger.info("Unknown error when looking up %s", account.username_at_instance)
            raise FollowError(_("Failed to follow")) from e
        except MastodonError as e:
            logger.info("Unknown error when looking up %s", account.username_at_instance)
            raise FollowError(_("Failed to follow")) from e
        account_id = local_account["id"]

    # Follow the account
    try:
        mastodon.account_follow(account_id)
    except MastodonUnauthorizedError as e:
        raise FollowError(_("Unauthorized")) from e
    except MastodonNotFoundError as e:
        raise FollowError(_("Account not found")) from e
    except MastodonNetworkError as e:
        logger.info("Network error when following %s", account.username_at_instance)
        raise FollowError(_("Network error")) from e
    except MastodonRatelimitError as e:
        raise FollowError(_("Rate limited")) from e
    except MastodonError as e:
        # We weren't able to follow the user. Maybe the account was moved?
        try:
            local_account = mastodon.account_lookup(acct=account.username_at_instance)
        except MastodonNotFoundError as inner_e:
            logger.info("Account not found on instance %s", account.username_at_instance)
            raise FollowError(_("Account not found")) from inner_e
        except MastodonBadGatewayError as inner_e:
            logger.info("Bad gateway when checking moved for %s", account.username_at_instance)
            raise FollowError(
                _("Mastodon instance responded with a bad gateway error, please try again later")
            ) from inner_e
        except MastodonError as inner_e:
            logger.info("Unknown error when checking moved for %s", account.username_at_instance)
            raise FollowError(_("Failed to follow")) from inner_e
        if moved := local_account.get("moved"):
            account.moved = moved
            account.save(update_fields=("moved",))
            logger.info("Account %s moved", account.username_at_instance)
            raise FollowError(_("Account has moved")) from e

        logger.info("Unknown error when following %s (%s)", account.username_at_instance, str(e), exc_info=True)
        raise FollowError(_("Failed to follow")) from e
