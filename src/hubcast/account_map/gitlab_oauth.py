import logging
from urllib.parse import urlencode

import aiohttp
import gidgetlab

from hubcast.clients.gitlab.api import GitLabAPI
from hubcast.exceptions import HubcastError

from .abc import AccountMap, SourceUser

log = logging.getLogger(__name__)


class GitlabOauthMap(AccountMap):
    """
    Maps destination GitLab users to external accounts linked via OAuth.

    Example: when GitHub is configured as an OAuth provider, users can link their GitHub and GitLab accounts.
    Incoming GitHub push events are then resolved to the corresponding GitLab user using this map.
    This map is agnostic to which provider is used.

    Attributes:
    ----------
    gitlab_url: str
        URL of the destination GitLab instance
    access_token: str
        GitLab access token; must be created by an administrator with the `read_api` scope
    oauth_provider: str
        name of the provider used to map accounts,
        see https://docs.gitlab.com/integration/omniauth for options
    requester: str
        user-agent string to use for GitLab API requests
    """

    def __init__(
        self, gitlab_url: str, access_token: str, oauth_provider: str, requester: str
    ):
        self.gitlab_url = gitlab_url
        self.access_token = access_token
        self.oauth_provider = oauth_provider
        self.requester = requester

    async def __call__(self, source_user: SourceUser) -> str | None:
        """
        Queries list of all GitLab users for a match of external uid and oauth_provider.

        Returns username of the matched GitLab user, None if not found.
        """
        try:
            async with aiohttp.ClientSession() as session:
                gl = GitLabAPI(
                    session,
                    access_token=self.access_token,
                    url=self.gitlab_url,
                    requester=self.requester,
                )

                # https://docs.gitlab.com/api/users/#as-an-administrator
                query = urlencode(
                    {"extern_uid": source_user.id, "provider": self.oauth_provider}
                )
                users = await gl.getitem(f"/users?{query}")
        except (gidgetlab.GitLabException, aiohttp.ClientError, TimeoutError) as e:
            raise HubcastError(
                f"GitLab OAuth account lookup failed: {e}",
                source_uid=source_user.id,
                provider=self.oauth_provider,
            ) from e

        if not users:
            log.debug(
                "No GitLab account linked",
                extra={
                    "source_uid": source_user.id,
                    "provider": self.oauth_provider,
                },
            )
            return None

        # an external identity can only be linked to a single GitLab account
        return users[0]["username"]
