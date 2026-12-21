import logging
from typing import Any
from urllib.parse import urlparse

from gidgetlab import routing, sansio

from hubcast.clients.github.client import GitHubClient
from hubcast.clients.gitlab.client import GitLabClient
from hubcast.exceptions import HubcastError
from hubcast.logging import update_log_context
from hubcast.web.github.messages import MANUAL_JOB_TITLE, PLAY_JOB_ACTION

log = logging.getLogger(__name__)

# https://docs.github.com/en/rest/guides/using-the-rest-api-to-interact-with-checks#about-check-suites
# https://docs.gitlab.com/api/pipelines/#list-project-pipelines -> status description
# not mapping all statuses to avoid churn in posting updates
GITLAB_TO_GITHUB_STATUS = {
    "pending": "queued",
    "running": "in_progress",
    "failed": "failure",
    "canceled": "cancelled",  # Not a typo, GitHub with two Ls
    "skipped": "skipped",
    "success": "success",
}


class GitLabRouter(routing.Router):
    """
    Custom router to better handle logging of errors
    """

    async def dispatch(self, event: sansio.Event, *args: Any, **kwargs: Any) -> None:
        try:
            await super().dispatch(event, *args, **kwargs)
        except HubcastError as e:
            e.log(log)
        except Exception:
            log.exception("Failed to process GitLab webhook event")


router = GitLabRouter()


def _job_check_name(gh_check_name: str, job_name: str, child_name: str | None) -> str:
    """Name of a job's check: "<check name> / <child pipeline> / <job>"."""
    name = job_name
    if child_name:
        name = f"{child_name} / {name}"
    if gh_check_name:
        name = f"{gh_check_name} / {name}"
    return name


async def _relay_manual_jobs(
    gh: GitHubClient,
    jobs: list[dict[str, Any]],
    sha: str,
    project_url: str,
    gh_check_name: str,
    child_name: str | None,
) -> None:
    """Post a check with a button to start it for each manual job."""
    for job in jobs:
        job_url = f"{project_url}/-/jobs/{job['id']}"
        await gh.set_check_status(
            sha,
            _job_check_name(gh_check_name, job["name"], child_name),
            # blocking jobs must not count as passing
            "neutral" if job.get("allow_failure") else "action_required",
            title=MANUAL_JOB_TITLE,
            summary=f"[View this job on {urlparse(job_url).netloc}]({job_url})",
            details_url=job_url,
            actions=[
                {
                    "label": "Run job",
                    "description": "Start manual job",
                    "identifier": PLAY_JOB_ACTION,
                }
            ],
        )
        log.info("Relayed manual job", extra={"job_id": job["id"]})


# STATUS RELAYS


def _is_external_pipeline(data: dict[str, Any]) -> bool:
    """Return True if the pipeline or job was triggered from another GitLab project.

    https://docs.gitlab.com/ci/pipelines/downstream_pipelines
    """
    # will be populated if there's an upstream pipeline
    source_pipeline = data.get("source_pipeline")
    if not source_pipeline:
        return False
    upstream_project_id = source_pipeline["project"]["id"]
    return upstream_project_id != data["project"]["id"]


# To post status back to GitHub, we need to find the sha of the source commit from GitLab.
# This is trivial for regular pipelines but requires extra checks for MR pipelines.
# GitLab creates two types of MR pipelines:
# - regular: pipeline_sha is the source branch HEAD
# - merged results: pipeline_sha is a synthetic merge commit whose parents are [target HEAD, source HEAD]


@router.register("Pipeline Hook")
async def pipeline_status_relay(
    event: sansio.Event,
    gh: GitHubClient,
    gl: GitLabClient,
    gh_check_name: str,
    check_types: list,
    *args,
    ignore_external_statuses: bool = False,
    **kwargs,
) -> None:
    """Relay status of a GitLab pipeline back to GitHub."""

    pipeline_status = event.data["object_attributes"]["status"]
    status = GITLAB_TO_GITHUB_STATUS.get(pipeline_status)

    pipeline_id = event.data["object_attributes"]["id"]
    pipeline_source = event.data["object_attributes"]["source"]
    project = event.data["project"]["path_with_namespace"]
    sha = event.data["object_attributes"]["sha"]

    update_log_context(pipeline_id=pipeline_id, sha=sha)

    is_child_pipeline = pipeline_source == "parent_pipeline"

    event_type = "child-pipelines" if is_child_pipeline else "pipeline"
    relay_pipeline = status is not None and event_type in check_types

    # manual jobs don't emit a Job Hook when they become playable, so find them here.
    # "jobs" is required as their status is relayed by job_status_relay once started
    manual_jobs = []
    if "jobs" in check_types:
        builds = event.data.get("builds", [])
        manual_jobs = [build for build in builds if build["status"] == "manual"]

    # nothing to report: neither the pipeline nor any manual jobs
    if not relay_pipeline and not manual_jobs:
        log.info("Skipped pipeline status relay", extra={"status": pipeline_status})
        return

    if ignore_external_statuses and _is_external_pipeline(event.data):
        log.info("Skipped external pipeline status relay")
        return

    if event.data.get("merge_request"):
        # Fetch the pipeline from the API to get the correct ref (which may include /merge suffix)
        pipeline = await gl.get_pipeline(project, pipeline_id)
        ref = pipeline.get("ref", "")

        if ref.endswith("/merge"):
            # MR merge pipelines use a synthetic merge commit, so report the source
            # commit status back to GitHub instead.
            commit_info = await gl.get_commit(project, sha)
            sha = commit_info["parent_ids"][1]

    pipeline_url = event.data["object_attributes"]["url"]
    pipeline_name = event.data["object_attributes"].get("name") or pipeline_id

    if manual_jobs:
        nest = is_child_pipeline and "child-pipelines" in check_types
        await _relay_manual_jobs(
            gh,
            manual_jobs,
            sha,
            event.data["project"]["web_url"],
            gh_check_name,
            pipeline_name if nest else None,
        )

    # manual jobs have been relayed if needed
    if not relay_pipeline:
        return

    if is_child_pipeline:
        name = f"{gh_check_name} / {pipeline_name}"
    else:
        name = gh_check_name

    update_log_context(check_name=name, check_status=status)
    await gh.set_check_status(
        sha,
        name,
        status,
        title="External pipeline run",
        summary=f"[View this pipeline on {urlparse(pipeline_url).netloc}]({pipeline_url})",
        details_url=pipeline_url,
    )

    log.info("Relayed pipeline status")


@router.register("Job Hook")
async def job_status_relay(
    event: sansio.Event,
    gh: GitHubClient,
    gl: GitLabClient,
    gh_check_name: str,
    check_types: list,
    *args,
    ignore_external_statuses: bool = False,
    **kwargs,
) -> None:
    """Relay status of a GitLab job back to GitHub."""
    job_status = event.data["build_status"]
    status = GITLAB_TO_GITHUB_STATUS.get(job_status)
    check_title_suffix = ""

    # if a job does not succeed and allow_failure is enabled in the job's GitLab definition,
    # relay the job's GitHub status as "neutral"
    # we do this after the GL->GH status matching as GL does not have a neutral status
    if event.data.get("build_allow_failure") and status == "failure":  # GH status
        # neutral doesn't affect the failure
        status = "neutral"
        check_title_suffix = ": allowed to fail"

    if not status:
        log.info("Skipped job status relay", extra={"status": job_status})
        return

    project = event.data["project"]["path_with_namespace"]
    ref = event.data.get("ref", "")
    sha = event.data["sha"]

    if ignore_external_statuses and _is_external_pipeline(event.data):
        log.info("Skipped external job status relay", extra={"status": status})
        return

    if ref.startswith("refs/merge-requests/") and ref.endswith("/merge"):
        # MR merge jobs use a synthetic merge commit, so report the source
        # commit status back to GitHub instead.
        commit_info = await gl.get_commit(project, sha)
        sha = commit_info["parent_ids"][1]

    job_id = event.data["build_id"]
    job_name = event.data["build_name"]

    update_log_context(job_id=job_id, job_name=job_name, sha=sha)

    child_name = None
    if "child-pipelines" in check_types:
        pipeline_id = event.data["pipeline_id"]
        pipeline = await gl.get_pipeline(project, pipeline_id)

        pipeline_source = pipeline.get("source", "")
        if pipeline_source == "parent_pipeline":
            child_name = pipeline.get("name") or pipeline_id

    repository_url = event.data["project"]["web_url"]
    job_url = f"{repository_url}/-/jobs/{job_id}"

    name = _job_check_name(gh_check_name, job_name, child_name)
    update_log_context(check_name=name, check_status=status)

    await gh.set_check_status(
        sha,
        name,
        status,
        title=f"External job run{check_title_suffix}",
        summary=f"[View this job on {urlparse(job_url).netloc}]({job_url})",
        details_url=job_url,
    )

    log.info("Relayed job status")
