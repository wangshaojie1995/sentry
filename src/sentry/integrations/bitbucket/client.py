from __future__ import annotations

import base64
import datetime
import logging
import math
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from requests import PreparedRequest
from scm import actions as scm_actions
from scm.errors import SCMCodedError
from scm.types import FileExistsProtocol, GetFileContentProtocol

from sentry.integrations.bitbucket.utils import get_bitbucket_key
from sentry.integrations.client import ApiClient
from sentry.integrations.models.integration import Integration
from sentry.integrations.services.integration.model import RpcIntegration
from sentry.integrations.source_code_management.constants import SYNC_DEADLINE_SECONDS
from sentry.integrations.source_code_management.repository import RepositoryClient
from sentry.integrations.types import IntegrationProviderSlug
from sentry.integrations.utils.atlassian_connect import get_query_hash
from sentry.models.organization import Organization
from sentry.models.repository import Repository
from sentry.scm.errors import to_api_error
from sentry.scm.factory import new as make_scm
from sentry.scm.factory import uses_scm_platform
from sentry.shared_integrations.exceptions import ApiError, ApiPaginationTruncated
from sentry.shared_integrations.response import MappingApiResponse
from sentry.utils import jwt
from sentry.utils.concurrent import ContextPropagatingThreadPoolExecutor
from sentry.utils.hashlib import md5_text
from sentry.utils.patch_set import FileChange, patch_to_file_changes

logger = logging.getLogger(__name__)

# Webhook creation uses the same Bitbucket rate limit, so keep this small.
REPOSITORY_LIST_MAX_WORKERS = 5
# Leave time for requests still running and for the sync's work after the listing.
REPOSITORY_LIST_TIME_LIMIT_SECONDS = SYNC_DEADLINE_SECONDS - 2 * 60


class BitbucketAPIPath:
    """
    All UUID's must be surrounded by curlybraces.

    repo is the fully qualified slug containing 'username/repo_slug'

    repo_slug - repository slug or UUID
    username - username or UUID
    """

    issue = "/2.0/repositories/{repo}/issues/{issue_id}"
    issues = "/2.0/repositories/{repo}/issues"
    issue_comments = "/2.0/repositories/{repo}/issues/{issue_id}/comments"

    repository = "/2.0/repositories/{repo}"
    repositories = "/2.0/repositories/{username}"
    workspace_hooks = "/2.0/workspaces/{workspace}/hooks"
    repository_commits = "/2.0/repositories/{repo}/commits/{revision}"
    repository_diff = "/2.0/repositories/{repo}/diff/{spec}"
    repository_hook = "/2.0/repositories/{repo}/hooks/{uid}"
    repository_hooks = "/2.0/repositories/{repo}/hooks"

    source = "/2.0/repositories/{repo}/src/{sha}/{path}"


class BitbucketApiClient(ApiClient, RepositoryClient):
    """
    The API Client for the Bitbucket Integration

    NOTE: repo is the fully qualified slug containing 'username/repo_slug'
    """

    integration_name = IntegrationProviderSlug.BITBUCKET.value
    base_url = "https://api.bitbucket.org"

    # Bitbucket Cloud defaults to pagelen=10 and caps at 100.
    page_size = 100
    page_number_limit = 1000

    def __init__(self, integration: RpcIntegration | Integration) -> None:
        self.shared_secret = integration.metadata["shared_secret"]
        # subject is probably the clientKey
        self.subject = integration.external_id

        super().__init__(
            integration_id=integration.id,
            verify_ssl=True,
            logging_context=None,
        )

    def request(self, *args: Any, **kwargs: Any) -> Any:
        """The Bitbucket client doesn't use scm-platform's credentials_set, so drop it."""
        kwargs.pop("credentials_set", None)
        return super().request(*args, **kwargs)

    def finalize_request(self, prepared_request: PreparedRequest) -> PreparedRequest:
        assert prepared_request.url is not None
        assert prepared_request.method is not None
        path = prepared_request.url[len(self.base_url) :]
        url_params = dict(parse_qs(urlsplit(path).query))
        path = path.split("?")[0]
        jwt_payload = {
            "iss": get_bitbucket_key(),
            "iat": datetime.datetime.now(datetime.timezone.utc),
            "exp": datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=5 * 60),
            "qsh": get_query_hash(
                uri=path, method=prepared_request.method.upper(), query_params=url_params
            ),
            "sub": self.subject,
        }
        encoded_jwt = jwt.encode(jwt_payload, self.shared_secret)
        prepared_request.headers["Authorization"] = f"JWT {encoded_jwt}"
        return prepared_request

    def get_issue(self, repo: str, issue_id: str) -> MappingApiResponse:
        response: MappingApiResponse = self.get_mapping(
            BitbucketAPIPath.issue.format(repo=repo, issue_id=issue_id)
        )
        return response

    def get_workspace_hooks(self, workspace: str) -> MappingApiResponse:
        return self.get_mapping(BitbucketAPIPath.workspace_hooks.format(workspace=workspace))

    def create_issue(self, repo: str, data: Mapping[str, object]) -> MappingApiResponse:
        response: MappingApiResponse = self.post_mapping(
            path=BitbucketAPIPath.issues.format(repo=repo), data=data
        )
        return response

    def search_issues(self, repo: str, query: str) -> dict[str, Any]:
        # Query filters can be found here:
        # https://developer.atlassian.com/bitbucket/api/2/reference/meta/filtering#supp-endpoints
        return self.get_mapping(path=BitbucketAPIPath.issues.format(repo=repo), params={"q": query})

    def create_comment(
        self, repo: str, issue_id: str, data: Mapping[str, object]
    ) -> MappingApiResponse:
        # Call the method as below:
        # client.create_comment('repo', '1', {"content": {"raw": "Whatever you're commenting."}})
        # https://developer.atlassian.com/bitbucket/api/2/reference/resource/repositories/%7Busername%7D/%7Brepo_slug%7D/issues/%7Bissue_id%7D/comments#post
        response: MappingApiResponse = self.post_mapping(
            path=BitbucketAPIPath.issue_comments.format(repo=repo, issue_id=issue_id), data=data
        )
        return response

    def get_repo(self, repo: str) -> MappingApiResponse:
        response: MappingApiResponse = self.get_mapping(
            BitbucketAPIPath.repository.format(repo=repo)
        )
        return response

    def get_repos(
        self,
        username: str,
        page_number_limit: int | None = None,
        raise_on_page_limit: bool = False,
    ) -> list[dict[str, Any]]:
        path = BitbucketAPIPath.repositories.format(username=username)

        def fetch_page(page_number: int) -> RepositoryPage[dict[str, Any]]:
            params: dict[str, Any] = {
                "pagelen": self.page_size,
                "sort": "created_on",
                # Bitbucket counts the repos only when asked, so ask once.
                "fields": "next,size,values.uuid,values.full_name"
                if page_number == 1
                else "next,values.uuid,values.full_name",
            }
            if page_number > 1:
                params["page"] = page_number
            resp = self.get_mapping(path, params=params)
            return RepositoryPage(
                items=resp.get("values", []), total=resp.get("size"), has_next="next" in resp
            )

        return get_repository_pages(
            fetch_page,
            key=lambda repo: repo["uuid"],
            page_size=self.page_size,
            page_number_limit=page_number_limit,
            raise_on_page_limit=raise_on_page_limit,
        )

    def search_repositories(self, username: str, query: str) -> MappingApiResponse:
        response: MappingApiResponse = self.get_mapping(
            path=BitbucketAPIPath.repositories.format(username=username), params={"q": query}
        )
        return response

    def create_hook(self, repo: str, data: Mapping[str, object]) -> MappingApiResponse:
        response: MappingApiResponse = self.post_mapping(
            path=BitbucketAPIPath.repository_hooks.format(repo=repo), data=data
        )
        return response

    def get_hooks(self, repo: str) -> MappingApiResponse:
        response: MappingApiResponse = self.get_mapping(
            path=BitbucketAPIPath.repository_hooks.format(repo=repo)
        )
        return response

    def delete_hook(self, repo: str, hook_id: str) -> dict[str, object]:
        response: dict[str, object] = self.delete_mapping(
            path=BitbucketAPIPath.repository_hook.format(repo=repo, uid=hook_id)
        )
        return response

    def get_commit_filechanges(self, repo: str, sha: str) -> list[FileChange]:
        resp = self.get(
            BitbucketAPIPath.repository_diff.format(repo=repo, spec=sha), allow_text=True
        )
        return patch_to_file_changes(resp.text)

    def zip_commit_data(
        self, repo: str, commit_list: Sequence[MutableMapping[str, object]]
    ) -> Sequence[MutableMapping[str, object]]:
        for commit in commit_list:
            sha = cast(str, commit["hash"])
            commit.update({"patch_set": self.get_commit_filechanges(repo, sha)})
        return commit_list

    def get_last_commits(self, repo: str, end_sha: str) -> Sequence[Mapping[str, object]]:
        # return api request that fetches last ~30 commits
        # see https://developer.atlassian.com/bitbucket/api/2/reference/resource/repositories/%7Busername%7D/%7Brepo_slug%7D/commits/%7Brevision%7D
        # using end_sha as parameter
        data = self.get_mapping(
            BitbucketAPIPath.repository_commits.format(repo=repo, revision=end_sha)
        )
        return self.zip_commit_data(repo, data["values"])

    def compare_commits(
        self, repo: str, start_sha: str, end_sha: str
    ) -> Sequence[Mapping[str, object]]:
        # where start_sha is oldest and end_sha is most recent
        # see
        # https://developer.atlassian.com/bitbucket/api/2/reference/resource/repositories/%7Busername%7D/%7Brepo_slug%7D/commits/%7Brevision%7D
        commits: list[dict[str, Any]] = []
        done = False

        url = BitbucketAPIPath.repository_commits.format(repo=repo, revision=end_sha)

        while not done and len(commits) < 90:
            data = self.get_mapping(url)

            for commit in data["values"]:
                if commit["hash"] == start_sha:
                    done = True
                    break
                commits.append(commit)

            # move page forward
            try:
                url = data["next"]
            except KeyError:
                break

        return self.zip_commit_data(repo, commits)

    def check_file(self, repo: Repository, path: str, version: str | None) -> object | None:
        if self._uses_scm_platform(repo):
            return self._check_file_with_scm(repo, path, version)
        return self.head_cached(
            path=BitbucketAPIPath.source.format(
                repo=repo.name,
                sha=version,
                path=path,
            ),
        )

    def get_file(
        self, repo: Repository, path: str, ref: str | None, codeowners: bool = False
    ) -> str:
        if self._uses_scm_platform(repo):
            return self._get_file_with_scm(repo, path, ref)
        response = self.get_cached(
            path=BitbucketAPIPath.source.format(
                repo=repo.name,
                sha=ref,
                path=path,
            ),
            allow_redirects=True,
            raw_response=True,
        )
        return response.text

    def _uses_scm_platform(self, repo: Repository) -> bool:
        organization = Organization.objects.get_from_cache(id=repo.organization_id)
        return uses_scm_platform(organization, self.integration_name)

    def _scm_cache_key(self, repo: Repository, path: str, ref: str, kind: str) -> str:
        # Every Bitbucket integration shares the cache prefix, so key by repository.
        return f"{self.get_cache_prefix()}{kind}:{repo.id}:{md5_text(ref, path).hexdigest()}"

    def _check_file_with_scm(self, repo: Repository, path: str, version: str | None) -> bool | None:
        """True if the file exists, else None. Only hits are cached, as with head_cached."""
        if version is None:
            return None
        cache_key = self._scm_cache_key(repo, path, version, "scm-file-exists")
        if self.check_cache(cache_key):
            return True
        try:
            scm = make_scm(repo.organization_id, repo.id, referrer="check-file")
            assert isinstance(scm, FileExistsProtocol)
            exists = scm_actions.file_exists(scm, path, version)
        except SCMCodedError as e:
            raise to_api_error(e) from e
        if not exists:
            return None
        self.set_cache(cache_key, True, self.cache_time)
        return True

    def _get_file_with_scm(self, repo: Repository, path: str, ref: str | None) -> str:
        if ref is None:
            raise ApiError("A file can't be read without a ref.", code=404)
        cache_key = self._scm_cache_key(repo, path, ref, "scm-file-content")
        if (cached := self.check_cache(cache_key)) is not None:
            return cached
        try:
            scm = make_scm(repo.organization_id, repo.id, referrer="get-file")
            assert isinstance(scm, GetFileContentProtocol)
            content = scm_actions.get_file_content(scm, path, ref)["data"]["content"]
        except SCMCodedError as e:
            raise to_api_error(e) from e
        text = base64.b64decode(content).decode("utf-8", errors="replace")
        self.set_cache(cache_key, text, self.cache_time)
        return text


@dataclass(frozen=True)
class RepositoryPage[T]:
    items: list[T]
    # The workspace's repo count. Only the first page needs it.
    total: int | None = None
    has_next: bool = False


def get_repository_pages[T](
    fetch_page: Callable[[int], RepositoryPage[T]],
    key: Callable[[T], str],
    page_size: int,
    page_number_limit: int | None,
    raise_on_page_limit: bool,
) -> list[T]:
    """
    List a workspace's repos from pages that `fetch_page` returns oldest first.

    With the repo count from page 1, the other pages are fetched in parallel from the
    last page back, so the newest repos come first if the time limit stops the listing.
    Without the count, pages are fetched one at a time from page 1.
    """
    max_pages = BitbucketApiClient.page_number_limit
    if page_number_limit is not None:
        max_pages = max(1, min(page_number_limit, max_pages))
    deadline = time.monotonic() + REPOSITORY_LIST_TIME_LIMIT_SECONDS

    first = fetch_page(1)
    pages = {1: first.items}
    if first.total is None:
        page = first
        while page.has_next and len(pages) < max_pages and time.monotonic() < deadline:
            page = fetch_page(len(pages) + 1)
            pages[len(pages) + 1] = page.items
        truncated = page.has_next
    else:
        last_page = max(1, math.ceil(first.total / page_size))
        to_fetch = iter(range(last_page, 1, -1)[: max_pages - 1])
        with ContextPropagatingThreadPoolExecutor(
            thread_name_prefix=__name__, max_workers=REPOSITORY_LIST_MAX_WORKERS
        ) as executor:
            running: dict[Future[RepositoryPage[T]], int] = {}

            def start_next() -> None:
                if time.monotonic() < deadline and (n := next(to_fetch, None)) is not None:
                    running[executor.submit(fetch_page, n)] = n

            for _ in range(REPOSITORY_LIST_MAX_WORKERS):
                start_next()
            while running:
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    pages[running.pop(future)] = future.result().items
                    start_next()
        truncated = len(pages) < last_page

    # Repos created or deleted during the listing move the later pages, so a repo can
    # show up on two pages.
    repos: dict[str, T] = {}
    for page_number in sorted(pages):
        for repo in pages[page_number]:
            repos.setdefault(key(repo), repo)
    output = list(repos.values())
    if raise_on_page_limit and truncated:
        raise ApiPaginationTruncated(output)
    return output
