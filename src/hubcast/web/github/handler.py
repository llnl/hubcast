import logging

from aiohttp import web
from aiojobs.aiohttp import spawn
from gidgethub import sansio

from hubcast.account_map.abc import AccountMap, SourceUser
from hubcast.clients.github.client import GitHubClientFactory
from hubcast.clients.gitlab.client import GitLabClientFactory
from hubcast.exceptions import HubcastError
from hubcast.logging import update_log_context

from .routes import router

log = logging.getLogger(__name__)


class GitHubHandler:
    def __init__(
        self,
        webhook_secret: str,
        account_map: AccountMap,
        github_client_factory: GitHubClientFactory,
        gitlab_client_factory: GitLabClientFactory,
    ):
        self.webhook_secret = webhook_secret
        self.account_map = account_map
        self.gh = github_client_factory
        self.gl = gitlab_client_factory

    async def handle(self, request: web.Request) -> web.Response:
        try:
            # read the GitHub webhook payload
            body = await request.read()
            event = sansio.Event.from_http(
                request.headers, body, secret=self.webhook_secret
            )

            # Set request metadata in context
            update_log_context(delivery_id=event.delivery_id, event_type=event.event)

            log.info("GitHub webhook received")

            # GitHub will notify when a repo installs the Hubcast app; we don't need to handle
            if event.event in ("installation", "installation_repositories"):
                log.info("Skipping handling of event")
                return web.Response(status=200)

            sender = event.data["sender"]
            github_user = SourceUser(login=sender["login"], id=sender["id"])
            gh_repo_org = event.data["repository"]["owner"]["login"]
            gh_repo_name = event.data["repository"]["name"]

            update_log_context(
                src_user=github_user.login,
                src_repo_org=gh_repo_org,
                src_repo_name=gh_repo_name,
            )

            # events that relate to a pull request
            # (e.g. pull_request, review_comment, etc...)
            if pr := event.data.get("pull_request"):
                update_log_context(pull_request_id=pr["number"])
            # events that relate to pull requests and use the issues backend
            # (e.g. issue_comment events for comments on a PR)
            elif (issue := event.data.get("issue")) and "pull_request" in issue:
                update_log_context(pull_request_id=issue["number"])

            gitlab_user = await self.account_map(github_user)

            if gitlab_user is None:
                log.info("Unauthorized GitHub user")
                return web.Response(status=200)

            update_log_context(dest_user=gitlab_user)
            log.info("User authorized")

            gh = self.gh.create_client(gh_repo_org, gh_repo_name)
            gl = self.gl.create_client(gitlab_user)

            await spawn(request, router.dispatch(event, gh, gl, gitlab_user))

            # return a "Success"
            return web.Response(status=200)
        except HubcastError as e:
            e.log(log)
            return web.Response(status=500)
        except Exception:
            log.exception("Failed to handle Github webhook")
            return web.Response(status=500)
