"""Minimal Azure DevOps REST client for the bug-fix factory: WIQL pickup
query, work-item field reads, and draft pull request creation.

Authentication mirrors the proven pattern from shellservices-cleanup-factory
(AzureCliCredential -> InteractiveBrowserCredential, AAD-first, PAT only as
an explicit opt-in fallback via AZDO_PAT + AZDO_ALLOW_PAT_FALLBACK=1) —
reimplemented here (not imported) so this project is self-contained, with
its own named token cache so it never collides with the cleanup factory's.
"""
from __future__ import annotations

import logging
import os
import random
import shutil
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests
from azure.identity import AzureCliCredential, InteractiveBrowserCredential, TokenCachePersistenceOptions

from .config import Settings

if logging.getLogger("azure.identity").level == logging.NOTSET:
    logging.getLogger("azure.identity").setLevel(logging.ERROR)

ADO_RESOURCE_ID = "499b84ac-1321-427f-aa17-267ca6975798"
ADO_SCOPE = f"{ADO_RESOURCE_ID}/.default"
TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})
MAX_TRANSIENT_RETRIES = 3

_TOKEN_CACHE_OPTIONS = TokenCachePersistenceOptions(
    name="shellservice-bugfix-factory",
    allow_unencrypted_storage=False,
)


def _azure_cli_installed() -> bool:
    return shutil.which("az") is not None


class WriteOperationDisabledError(RuntimeError):
    pass


class AdoAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class PullRequestDetail:
    pull_request_id: int
    title: str
    description: str
    source_ref_name: str
    target_ref_name: str
    status: str
    is_draft: bool
    url: str


class AdoClient:
    def __init__(self, settings: Settings, timeout_seconds: int = 30, allow_pat_fallback: bool = False):
        self._settings = settings
        self._timeout = timeout_seconds
        self._allow_pat_fallback = allow_pat_fallback or os.environ.get(
            "AZDO_ALLOW_PAT_FALLBACK", ""
        ).strip().lower() in ("1", "true", "yes")
        self.last_auth_method: str | None = None
        self._cli_credential: AzureCliCredential | None = None
        self._browser_credential: InteractiveBrowserCredential | None = None
        self._cached_token: str | None = None
        self._cached_token_expires_on: float = 0.0
        self._token_lock = threading.Lock()

    def _get_entra_bearer_token(self) -> str | None:
        with self._token_lock:
            now = time.time()
            if self._cached_token and now < (self._cached_token_expires_on - 60):
                return self._cached_token

            if self._cli_credential is None and _azure_cli_installed():
                self._cli_credential = AzureCliCredential()
            cli_token = None
            if self._cli_credential is not None:
                try:
                    cli_token = self._cli_credential.get_token(ADO_SCOPE)
                except Exception:
                    cli_token = None

            if cli_token is not None:
                self.last_auth_method = "entra:AzureCliCredential"
                self._cached_token = cli_token.token
                self._cached_token_expires_on = getattr(cli_token, "expires_on", 0) or 0
                return self._cached_token

            if self._browser_credential is None:
                self._browser_credential = InteractiveBrowserCredential(
                    cache_persistence_options=_TOKEN_CACHE_OPTIONS,
                )
            browser_token = self._browser_credential.get_token(ADO_SCOPE)
            self.last_auth_method = "entra:InteractiveBrowserCredential"
            self._cached_token = browser_token.token
            self._cached_token_expires_on = getattr(browser_token, "expires_on", 0) or 0
            return self._cached_token

    def _auth_for_request(self) -> tuple[dict[str, str] | None, tuple[str, str] | None]:
        bearer_token = self._get_entra_bearer_token()
        if bearer_token:
            return {"Authorization": f"Bearer {bearer_token}"}, None
        if self._allow_pat_fallback and self._settings.pat:
            self.last_auth_method = "pat_fallback"
            return None, ("", self._settings.pat)
        raise AdoAuthError(
            "No Microsoft Entra ID credential is available, and PAT fallback is disabled. "
            "Run 'az login', complete an interactive sign-in, or set AZDO_ALLOW_PAT_FALLBACK=1 "
            "with AZDO_PAT set."
        )

    def _org_url(self) -> str:
        ado = self._settings.azure_devops
        return f"{ado.base_url}/{ado.organization}"

    def _base_repo_url(self) -> str:
        ado = self._settings.azure_devops
        return f"{self._org_url()}/{ado.project}/_apis/git/repositories/{ado.repository}"

    def _request_with_retry(self, do_request) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                response = do_request()
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
                last_exc = exc
                if attempt >= MAX_TRANSIENT_RETRIES:
                    raise
                time.sleep(self._backoff(attempt))
                continue
            if response.status_code not in TRANSIENT_STATUS_CODES:
                response.raise_for_status()
                return response
            last_exc = requests.HTTPError(f"{response.status_code} transient error for url: {response.url}",
                                          response=response)
            if attempt >= MAX_TRANSIENT_RETRIES:
                break
            time.sleep(self._backoff(attempt, response))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _backoff(attempt: int, response: requests.Response | None = None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    return max(0.0, float(retry_after))
                except ValueError:
                    pass
        return min(2 ** attempt, 4) + random.uniform(0, 0.25)

    def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        def _do() -> requests.Response:
            headers, basic_auth = self._auth_for_request()
            return requests.get(url, headers=headers, auth=basic_auth, params=params, timeout=self._timeout)
        return self._request_with_retry(_do).json()

    def _post(self, url: str, json_body: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
        def _do() -> requests.Response:
            headers, basic_auth = self._auth_for_request()
            request_headers = dict(headers) if headers else {}
            request_headers["Content-Type"] = "application/json"
            return requests.post(url, headers=request_headers, auth=basic_auth, params=params, json=json_body,
                                 timeout=self._timeout)
        return self._request_with_retry(_do).json()

    # -- work items (read-only) --------------------------------------------

    def query_pickup_bugs(self) -> list[int]:
        """Runs `azure_devops.pickup_wiql` and returns matching work item IDs."""
        ado = self._settings.azure_devops
        url = f"{self._org_url()}/{ado.project}/_apis/wit/wiql"
        data = self._post(url, {"query": ado.pickup_wiql}, params={"api-version": ado.api_version})
        return [int(item["id"]) for item in data.get("workItems", [])]

    def get_work_item(self, work_item_id: int) -> dict[str, Any]:
        ado = self._settings.azure_devops
        url = f"{self._org_url()}/_apis/wit/workitems/{work_item_id}"
        return self._get(url, params={"api-version": ado.api_version})

    # -- pull requests (write-gated) ----------------------------------------

    def find_pull_requests_by_source_branch(self, branch_name: str, status: str = "all") -> list[PullRequestDetail]:
        ado = self._settings.azure_devops
        url = f"{self._base_repo_url()}/pullrequests"
        data = self._get(url, params={
            "searchCriteria.sourceRefName": f"refs/heads/{branch_name}",
            "searchCriteria.status": status,
            "api-version": ado.api_version,
        })
        results = []
        for pr in data.get("value", []):
            pr_id = pr["pullRequestId"]
            results.append(PullRequestDetail(
                pull_request_id=pr_id, title=pr.get("title") or "", description=pr.get("description") or "",
                source_ref_name=pr.get("sourceRefName") or "", target_ref_name=pr.get("targetRefName") or "",
                status=pr.get("status") or "unknown", is_draft=bool(pr.get("isDraft", False)),
                url=self._pull_request_web_url(pr_id),
            ))
        return results

    def _pull_request_web_url(self, pull_request_id: int) -> str:
        ado = self._settings.azure_devops
        return f"{ado.base_url}/{ado.organization}/{ado.project}/_git/{ado.repository}/pullrequest/{pull_request_id}"

    def _guard_write(self, operation: str) -> None:
        if not self._settings.safety.write_enabled:
            raise WriteOperationDisabledError(
                f"Write operation '{operation}' is disabled (safety.write_enabled=false)."
            )

    def create_pull_request(self, source_branch: str, target_branch: str, title: str, description: str,
                            is_draft: bool = True) -> PullRequestDetail:
        self._guard_write("create_pull_request")
        ado = self._settings.azure_devops
        url = f"{self._base_repo_url()}/pullrequests"
        body = {
            "sourceRefName": f"refs/heads/{source_branch}",
            "targetRefName": f"refs/heads/{target_branch}",
            "title": title, "description": description, "isDraft": is_draft,
        }
        data = self._post(url, body, params={"api-version": ado.api_version})
        pr_id = data["pullRequestId"]
        return PullRequestDetail(
            pull_request_id=pr_id, title=data.get("title") or title, description=data.get("description") or description,
            source_ref_name=data.get("sourceRefName") or body["sourceRefName"],
            target_ref_name=data.get("targetRefName") or body["targetRefName"],
            status=data.get("status") or "active", is_draft=bool(data.get("isDraft", is_draft)),
            url=self._pull_request_web_url(pr_id),
        )

    def list_pr_threads(self, pull_request_id: int) -> list[dict[str, Any]]:
        """Return PR discussion threads, including comments and thread
        status. Read-only; callers decide which comments are actionable."""
        ado = self._settings.azure_devops
        url = f"{self._base_repo_url()}/pullRequests/{pull_request_id}/threads"
        data = self._get(url, params={"api-version": ado.api_version})
        return list(data.get("value", []))

    def reply_to_pr_thread(self, pull_request_id: int, thread_id: int,
                           content: str, parent_comment_id: int) -> dict[str, Any]:
        """Reply in an existing PR thread. This is a visible write and is
        guarded by safety.write_enabled."""
        self._guard_write("reply_to_pr_thread")
        ado = self._settings.azure_devops
        url = f"{self._base_repo_url()}/pullRequests/{pull_request_id}/threads/{thread_id}/comments"
        return self._post(
            url,
            {"content": content, "parentCommentId": parent_comment_id},
            params={"api-version": ado.api_version},
        )
