"""Land a change on the protected main through a pull request, as the ruleset requires.

    land.py land BRANCH MESSAGE FILE...   commit FILEs (as in the work tree) on a new BRANCH from main
                                         through the forge API (GitHub signs it), open a PR, let its CI
                                         run and squash-merge when CLEAN; print the merge commit
    land.py merge NUMBER                  let CI run on an open release PR and squash-merge it when CLEAN
    land.py resume                        resume and settle leftover cycle PRs that an earlier cycle left open
    land.py unreleased                    find a merged release on main without its tag or published release
    land.py acknowledged COMMIT           verify the release PR merged as COMMIT is marked autorelease: tagged

A pull request the job token opens starts pull_request CI runs that wait for approval
(action_required), and only pull_request runs count as the PR's required checks. This script approves
such runs, fail closed, for the allow-listed workflows only when the PR's author is
github-actions[bot], its head is in this repository, its head commit was made in this cycle
(CYCLE_STARTED) and every changed path is on the cycle's allow-list; anything else is reported and
left waiting. A refused approval stops the cycle.

Standard library and gh only, with the job's token. Every wait is bounded; any other state fails.
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = os.environ["GITHUB_REPOSITORY"]
# The workflows whose pull_request runs report required checks; the cycle approves only these
# (allow-list, fail closed).
PR_WORKFLOWS = (
    ".github/workflows/ci.yml",
    ".github/workflows/codeql.yml",
)
BOT = "github-actions[bot]"
# Every path a cycle pull request may change: the record of the run, the release PR's version files
# and the catalog. A pull request touching any other path is not approved.
ALLOWED = {
    "cycle/last-run.txt",
    "version.txt",
    "CHANGELOG.md",
    ".release-please-manifest.json",
    "catalog/manifest.json",
}
POLLS, PAUSE = 60, 10  # at most ten minutes for each wait
# Newest runs read per workflow; a run older than this page counts as not appeared (fail closed).
RUN_PAGE = 100
RUN_POLLS = 120  # twenty minutes: codeql.yml's timeout-minutes
THREAD_PAGE = 100
THREAD_PAGES = 10
# Leftover cycle PRs one resume settles; more stops the cycle. Bounded so the waits fit the job timeout.
MAX_LEFTOVERS = 2
LEFTOVER = re.compile(r"^cycle/(\d+)-change$")
# Two dispatch-run.sh calls in recovery: each can spend 60s dispatching and 1800s + 10s in wait-run.sh
# (1810s) = 1870s (3740s for both), rounded up to 5m.
RECOVERY_SECONDS = 65 * 60
SHA = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
RELEASE_TITLE = re.compile(r"chore\(main\): release \d+\.\d+\.\d+", re.ASCII)


def worst_case_seconds(polls, run_polls, pause, leftovers):
    """Count polling sleeps across resume, land, merge and land. API call time is separate.

    resume settles at most `leftovers` PRs, each wait_for_head + runs appear + wait_for_run +
    merge_when_clean = (3 * polls + run_polls) * pause; land, merge and the second land each wait
    runs appear + wait_for_run + merge_when_clean = (2 * polls + run_polls) * pause.
    """
    return (leftovers * (3 * polls + run_polls) + 3 * (2 * polls + run_polls)) * pause


WORST_CASE_SECONDS = worst_case_seconds(POLLS, RUN_POLLS, PAUSE, MAX_LEFTOVERS)


def gh(*arguments, data=None):
    """Execute a gh CLI command with optional input and return stripped stdout."""
    done = subprocess.run(["gh", *arguments], input=data, capture_output=True, check=False, timeout=120)
    if done.returncode:
        raise SystemExit(f"gh {' '.join(arguments[:2])} failed: {done.stderr.decode().strip()[:300]}")
    return done.stdout.decode().strip()


def api(path, *arguments):
    """Call the GitHub REST API via gh and return parsed JSON or None."""
    output = gh("api", path, *arguments)
    return json.loads(output) if output else None


def signed_commit(branch, base, message, files):
    """Commit the files on branch, whose head is base, through createCommitOnBranch; return the commit."""
    additions = [{"path": name, "contents": base64.b64encode(content).decode()} for name, content in files.items()]
    headline, _, body = message.partition("\n")
    query = "mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { commit { oid } } }"
    variables = {
        "input": {
            "branch": {"repositoryNameWithOwner": REPO, "branchName": branch},
            "expectedHeadOid": base,
            "message": {"headline": headline, "body": body.strip()},
            "fileChanges": {"additions": additions},
        }
    }
    answer = json.loads(
        gh("api", "graphql", "--input", "-", data=json.dumps({"query": query, "variables": variables}).encode())
    )
    return answer["data"]["createCommitOnBranch"]["commit"]["oid"]


def ci_state(run, jobs):
    """Pure evaluation of CI run and jobs state: 'pending', 'success', or a failure string."""
    if run.get("status") == "completed" and run.get("conclusion") != "action_required":
        if run.get("conclusion") == "success":
            return "success"
        return f"concluded {run.get('conclusion')}"
    if len(jobs) >= 100:
        return "100 jobs or more"
    if jobs and all(job.get("status") == "completed" for job in jobs):
        allowed = {"success", "skipped", "neutral"}
        failed = [job.get("name", "unnamed") for job in jobs if job.get("conclusion") not in allowed]
        if not failed:
            return "success"
        return f"failed jobs: {', '.join(failed)}"
    if run.get("conclusion") == "action_required":
        return "action_required"
    return "pending"


def run_jobs(run_id):
    """The jobs of the run's latest attempt; their states stand in when the run's own status lags."""
    data = api(f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100")
    if data["total_count"] >= 100:
        raise SystemExit(f"run {run_id} has {data['total_count']} jobs, more than one page")
    return data["jobs"]


def refusal(pr, started):
    """Why the cycle may not approve CI for this PR, or None when it may."""
    if pr["user"]["login"] != BOT:
        return f"author is {pr['user']['login']}, not {BOT}"
    if pr["head"]["repo"]["full_name"] != REPO:
        return f"head is in {pr['head']['repo']['full_name']}"
    files = api(f"repos/{REPO}/pulls/{pr['number']}/files?per_page=100")
    outside = sorted(item["filename"] for item in files if item["filename"] not in ALLOWED)
    if len(files) >= 100 or outside:
        return "paths outside the cycle's allow-list: " + (", ".join(outside) or "100 files or more")
    committed = api(f"repos/{REPO}/commits/{pr['head']['sha']}")["commit"]["committer"]["date"]
    if committed < started:
        return f"head commit {pr['head']['sha']} was made at {committed}, before this cycle started"
    return None


def pull_request_runs(sha):
    """Return newest pull_request runs for sha, in PR_WORKFLOWS order, from unfiltered pages.

    Forge filtered run lists persistently missed run 42712678951 on 2026-11-10;
    the unfiltered list held it. Filter the newest page locally instead.
    """
    best_by_path = {}
    for path in PR_WORKFLOWS:
        data = api(f"repos/{REPO}/actions/workflows/{Path(path).name}/runs?per_page={RUN_PAGE}")
        if len(data["workflow_runs"]) > RUN_PAGE:
            raise SystemExit(f"workflow {path} returned {len(data['workflow_runs'])} runs, more than one page")
        for run in data["workflow_runs"]:
            if run.get("head_sha") != sha or run.get("event") != "pull_request" or run.get("path") != path:
                continue
            if path not in best_by_path or run["id"] > best_by_path[path]["id"]:
                best_by_path[path] = run
    return [best_by_path[path] for path in PR_WORKFLOWS if path in best_by_path]


def missing_workflows(sha):
    """Return allow-listed workflow paths without a pull_request run for sha."""
    present = {run["path"] for run in pull_request_runs(sha)}
    return [path for path in PR_WORKFLOWS if path not in present]


def wait_for_head(number, sha):
    """Wait until the PR's head ref matches sha, bounded; return the PR."""
    seen = None
    for _ in range(POLLS):
        pr = api(f"repos/{REPO}/pulls/{number}")
        seen = pr["head"]["sha"]
        if seen == sha:
            return pr
        time.sleep(PAUSE)
    raise SystemExit(f"PR #{number}: head is {seen}, not the rebuilt {sha}")


def _evaluate_runs(runs, number):
    """Evaluate jobs and CI state for each run; fail immediately on unhandled state."""
    states = {}
    for run in runs:
        jobs = run_jobs(run["id"])
        state = ci_state(run, jobs)
        if state not in ("pending", "action_required", "success"):
            raise SystemExit(f"PR #{number}: CI {state}: {run['html_url']}")
        states[run["path"]] = state
    return states


def _timeout(number, sha, runs_by_path, run_states):
    """Raise SystemExit describing which workflow runs failed to complete in time."""
    not_done = []
    for path in PR_WORKFLOWS:
        run = runs_by_path.get(path)
        if run is None:
            not_done.append(path)
        elif run_states.get(path) != "success":
            not_done.append(run.get("html_url", path))
    if any(run_states.get(path) == "action_required" for path in PR_WORKFLOWS):
        raise SystemExit(
            f"PR #{number}: CI on {sha} still action_required, approval did not take: {', '.join(not_done)}"
        )
    raise SystemExit(f"PR #{number}: CI on {sha} did not finish in time: {', '.join(not_done)}")


def wait_for_run(number, sha):
    """Wait for allow-listed runs to succeed, approving action_required; reached only after refusal passed."""
    approved_ids = set()
    runs_by_path, run_states = {}, {}
    for _ in range(RUN_POLLS):
        runs = pull_request_runs(sha)
        for run in runs:
            if run.get("conclusion") == "action_required" and run["id"] not in approved_ids:
                gh("api", "--method", "POST", f"repos/{REPO}/actions/runs/{run['id']}/approve")
                print(f"PR #{number}: approved CI run {run['html_url']}")
                approved_ids.add(run["id"])
        runs_by_path = {run["path"]: run for run in runs}
        run_states = _evaluate_runs(runs, number)
        if len(runs) == len(PR_WORKFLOWS) and all(run_states.get(p) == "success" for p in PR_WORKFLOWS):
            for run in runs:
                lagging = run.get("status") != "completed"
                tag = " (jobs complete, run status lagging)" if lagging else ""
                print(f"PR #{number}: CI success{tag} {run['html_url']}")
            return
        time.sleep(PAUSE)
    _timeout(number, sha, runs_by_path, run_states)


def approve_and_wait(number, started=None, sha=None):
    """Approve the PR's waiting pull_request CI run when the PR qualifies, and wait for it to succeed."""
    if started is None:
        started = os.environ["CYCLE_STARTED"]
    pr = wait_for_head(number, sha) if sha is not None else api(f"repos/{REPO}/pulls/{number}")
    sha = pr["head"]["sha"]
    reason = refusal(pr, started)
    if reason is not None:
        raise SystemExit(f"PR #{number}: CI not approved, left waiting: {reason}")
    runs = []
    for _ in range(POLLS):
        runs = pull_request_runs(sha)
        present = {run.get("path") for run in runs}
        if all(path in present for path in PR_WORKFLOWS):
            break
        time.sleep(PAUSE)
    else:
        missing = [path for path in PR_WORKFLOWS if path not in {run.get("path") for run in runs}]
        raise SystemExit(f"PR #{number}: no pull_request CI run appeared for {sha}: {', '.join(missing)}")
    wait_for_run(number, sha)


def _unresolved_urls(nodes):
    """Extract first-comment URLs (or empty strings) for unresolved review thread nodes."""
    unresolved = []
    for thread in nodes:
        if thread and not thread.get("isResolved"):
            comments = (thread.get("comments") or {}).get("nodes") or []
            first = comments[0] if comments else None
            unresolved.append((first.get("url") or "") if isinstance(first, dict) else "")
    return unresolved


def _review_threads(answer, number):
    """Return the reviewThreads page of a GraphQL answer; refuse an error or any other shape."""
    page = answer if isinstance(answer, dict) and "errors" not in answer else None
    for key in ("data", "repository", "pullRequest", "reviewThreads"):
        page = page.get(key) if isinstance(page, dict) else None
    info = page.get("pageInfo") if isinstance(page, dict) else None
    nodes = page.get("nodes") if isinstance(page, dict) else None
    if not isinstance(nodes, list) or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        raise SystemExit(f"PR #{number}: malformed review thread response: {answer!r}")
    return page


def open_threads(number):
    """Return first-comment URLs for the first page with unresolved review threads on PR number."""
    owner, name = REPO.split("/", 1)
    query = (
        "query($owner: String!, $name: String!, $number: Int!, $cursor: String) {"
        " repository(owner: $owner, name: $name) {"
        " pullRequest(number: $number) {"
        f" reviewThreads(first: {THREAD_PAGE}, after: $cursor) {{"
        " nodes { isResolved comments(first: 1) { nodes { url } } }"
        " pageInfo { hasNextPage endCursor }"
        " } } } }"
    )
    cursor = None
    for _ in range(THREAD_PAGES):
        variables = {"owner": owner, "name": name, "number": int(number), "cursor": cursor}
        payload = json.dumps({"query": query, "variables": variables}).encode()
        answer = json.loads(gh("api", "graphql", "--input", "-", data=payload))
        threads = _review_threads(answer, number)
        unresolved = _unresolved_urls(threads["nodes"])
        if unresolved:
            return unresolved
        page_info = threads["pageInfo"]
        if page_info["hasNextPage"] is False:
            return []
        cursor = page_info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise SystemExit(f"PR #{number}: reviewThreads hasNextPage without endCursor")
    raise SystemExit(f"PR #{number}: more than {THREAD_PAGES} pages of resolved review threads")


def merge_when_clean(number, *, wait_for_review=False):
    """Squash-merge the PR once the forge reports it CLEAN; return the merge commit."""
    for poll in range(POLLS):
        state = json.loads(gh("pr", "view", str(number), "--json", "mergeStateStatus,state"))
        if state["mergeStateStatus"] == "CLEAN":
            gh("pr", "merge", str(number), "--squash", "--delete-branch")
            merged = json.loads(gh("pr", "view", str(number), "--json", "mergeCommit,state"))
            if merged["state"] != "MERGED":
                raise SystemExit(f"PR #{number} is {merged['state']} after the merge")
            print(f"PR #{number} merged as {merged['mergeCommit']['oid']}")
            return merged["mergeCommit"]["oid"]
        if state["mergeStateStatus"] in ("DIRTY", "BEHIND") or state["state"] != "OPEN":
            raise SystemExit(f"PR #{number} is {state['state']} and {state['mergeStateStatus']}, not mergeable")
        if state["mergeStateStatus"] == "BLOCKED" and (not wait_for_review or poll == POLLS - 1):
            threads = open_threads(number)
            if threads:
                urls = ", ".join(filter(None, threads)) or "no comment"
                raise SystemExit(f"PR #{number} is BLOCKED by {len(threads)} open review thread(s): {urls}")
        time.sleep(PAUSE)
    raise SystemExit(f"PR #{number} did not become CLEAN in time")


def land(branch, message, files):
    """Create a branch with the specified files, open a PR, await CI, and merge when clean."""
    base = api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    api(f"repos/{REPO}/git/refs", "--method", "POST", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={base}")
    contents = {name: Path(name).read_bytes() for name in files}
    signed_commit(branch, base, message, contents)
    url = gh(
        "pr",
        "create",
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        message.partition("\n")[0],
        "--body",
        "Opened by the release cycle; merged by it when CLEAN.",
    )
    number = url.rsplit("/", 1)[1]
    approve_and_wait(number)
    # Resume can recover a change PR, but it does not recreate a catalog entry for a published tag.
    if branch.endswith("-catalog") and files == ["catalog/manifest.json"]:
        return merge_when_clean(number, wait_for_review=True)
    return merge_when_clean(number)


def merge(number):
    """Approve and await CI on an existing pull request and merge when clean."""
    approve_and_wait(number)
    return merge_when_clean(number)


def rebuild(pr, head_sha):
    """Rebuild PR branch on current main with head commit contents."""
    files = api(f"repos/{REPO}/pulls/{pr['number']}/files?per_page=100") or []
    if len(files) >= 100:
        raise SystemExit(f"PR #{pr['number']}: 100 files or more")
    for item in files:
        if item["filename"] not in ALLOWED:
            raise SystemExit(f"PR #{pr['number']}: {item['filename']} not in allow-list")
        if item["status"] not in {"added", "modified"}:
            raise SystemExit(f"PR #{pr['number']}: {item['filename']} status is {item['status']}")
    contents = {}
    for item in files:
        data = api(f"repos/{REPO}/contents/{item['filename']}?ref={head_sha}")
        if data.get("encoding") != "base64":
            raise SystemExit(f"PR #{pr['number']}: {item['filename']} encoding is not base64")
        contents[item["filename"]] = base64.b64decode(data["content"])
    base = api(f"repos/{REPO}/git/ref/heads/main")["object"]["sha"]
    branch = pr["head"]["ref"]
    api(f"repos/{REPO}/git/refs/heads/{branch}", "--method", "PATCH", "-f", f"sha={base}", "-F", "force=true")
    oid = signed_commit(branch, base, pr["title"], contents)
    print(f"PR #{pr['number']} rebuilt on main {base[:12]}")
    return oid


def leftover_prs(pulls):
    """Filter open pull requests to valid leftover cycle PR candidates."""
    candidates = []
    for pr in pulls:
        if pr.get("user", {}).get("login") != BOT:
            continue
        head_repo = pr.get("head", {}).get("repo")
        if not head_repo or head_repo.get("full_name") != REPO:
            continue
        head_ref = pr.get("head", {}).get("ref", "")
        match = LEFTOVER.match(head_ref)
        if match:
            candidates.append((pr, match.group(1)))
    return candidates


def resume():
    """Settle the pull requests earlier cycles left open at a bounded wait, freshness bound to their own cycle."""
    pulls = api(f"repos/{REPO}/pulls?state=open&per_page=100") or []
    candidates = leftover_prs(pulls)
    if not candidates:
        print("no leftover cycle PR")
        return
    if len(candidates) > MAX_LEFTOVERS:
        raise SystemExit(f"more than {MAX_LEFTOVERS} leftover cycle PRs ({len(candidates)})")
    for pr, cycle_id in candidates:
        run = api(f"repos/{REPO}/actions/runs/{cycle_id}")
        if not run["path"].endswith(".github/workflows/cycle.yml") or run["repository"]["full_name"] != REPO:
            raise SystemExit(f"PR #{pr['number']}: run {cycle_id} is not a cycle.yml run in {REPO}")
        view = json.loads(gh("pr", "view", str(pr["number"]), "--json", "mergeStateStatus,headRefOid"))
        missing = missing_workflows(view["headRefOid"])
        head = None
        if view.get("mergeStateStatus") in ("BEHIND", "DIRTY") or missing:
            if missing:
                print(
                    f"PR #{pr['number']}: missing pull_request runs for {view['headRefOid']}: {', '.join(missing)}; rebuilding"
                )
            head = rebuild(pr, view["headRefOid"])
        # created_at is the earlier cycle's first start; a re-run moves run_started_at past its commit.
        started = run["created_at"]
        approve_and_wait(pr["number"], started=started, sha=head)
        merged = merge_when_clean(pr["number"])
        print(f"PR #{pr['number']} resumed from cycle {cycle_id}, merged as {merged}")


def _head_version():
    """Return the newest version.txt commit SHA on main and its v-prefixed release tag."""
    commits = api(f"repos/{REPO}/commits?sha=main&path=version.txt&per_page=1")
    if not isinstance(commits, list) or len(commits) != 1 or not isinstance(commits[0], dict):
        raise SystemExit("expected one version.txt commit on main")
    commit = commits[0].get("sha")
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise SystemExit(f"unreadable version.txt commit SHA on main: {commit!r}")
    data = api(f"repos/{REPO}/contents/version.txt?ref={commit}")
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        raise SystemExit(f"version.txt at {commit} encoding is not base64")
    version = base64.b64decode(data["content"]).decode("utf-8", errors="replace").strip()
    if not VERSION.fullmatch(version):
        raise SystemExit(f"invalid version in version.txt at {commit}: {version!r}")
    return commit, f"v{version}"


def _release_published(tag):
    """Return True when tag has a non-draft GitHub release, False when absent or draft."""
    owner, name = REPO.split("/", 1)
    query = (
        "query($owner: String!, $name: String!, $tag: String!) {"
        " repository(owner: $owner, name: $name) {"
        " release(tagName: $tag) { isDraft }"
        " } }"
    )
    variables = {"owner": owner, "name": name, "tag": tag}
    try:
        answer = json.loads(
            gh("api", "graphql", "--input", "-", data=json.dumps({"query": query, "variables": variables}).encode())
        )
    except json.JSONDecodeError as error:
        raise SystemExit(f"unreadable release response for {tag}: {error}") from error
    if not isinstance(answer, dict) or "errors" in answer or not isinstance(answer.get("data"), dict):
        raise SystemExit(f"malformed release response for {tag}: {answer!r}")
    repo = answer["data"].get("repository")
    if not isinstance(repo, dict) or "release" not in repo:
        raise SystemExit(f"malformed release response for {tag}: {answer!r}")
    release = repo["release"]
    if release is None:
        return False
    if isinstance(release, dict) and release.get("isDraft") is True:
        return False
    if isinstance(release, dict) and release.get("isDraft") is False:
        return True
    raise SystemExit(f"malformed release isDraft for {tag}: {release!r}")


def unreleased():
    """Report the newest version.txt commit on main when its tag or published release is missing."""
    commit, tag = _head_version()
    refs = api(f"repos/{REPO}/git/matching-refs/tags/{tag}")
    if not isinstance(refs, list) or not all(isinstance(item, dict) for item in refs):
        raise SystemExit(f"malformed tag list for {tag}: {refs!r}")
    targets = [item.get("object") for item in refs if item.get("ref") == f"refs/tags/{tag}"]
    tagged = bool(targets)
    # prepare creates a lightweight tag, so the ref itself names the commit. A tag cannot be moved here.
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "commit" or target.get("sha") != commit:
            raise SystemExit(f"{tag} names {target!r}, not {commit}, which records that version on main")
    if tagged and _release_published(tag):
        print(f"{tag} is tagged and published, nothing to recover")
        return
    reason = "has a tag but no published release" if tagged else "has no tag"
    print(f"{tag} merged as {commit} {reason}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"tag={tag}\ncommit={commit}\n")


def _release_pr_for_commit(commit, pulls):
    """Select the unique release-please PR merged as commit from a commit-pulls response."""
    if not isinstance(pulls, list):
        raise SystemExit(f"malformed pull request list for {commit}: {pulls!r}")
    if len(pulls) >= 100:
        raise SystemExit(f"100 or more pull requests for {commit}; the list may be cut short")
    matching = [
        pr
        for pr in pulls
        if isinstance(pr, dict)
        and pr.get("merge_commit_sha") == commit
        and RELEASE_TITLE.fullmatch(pr.get("title") or "")
    ]
    if not matching:
        raise SystemExit(f"expected 1 release PR merged as {commit}, found 0")
    if len(matching) > 1:
        numbers = ", ".join(f"#{pr.get('number')}" for pr in matching)
        raise SystemExit(f"expected 1 release PR merged as {commit}, found {len(matching)}: {numbers}")
    return matching[0]


def acknowledged(commit):
    """Verify the single release PR merged as commit carries autorelease: tagged and not pending."""
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise SystemExit(f"invalid release commit SHA: {commit!r}")
    pr = _release_pr_for_commit(commit, api(f"repos/{REPO}/commits/{commit}/pulls?per_page=100"))
    raw = pr.get("labels") or []
    labels = sorted(item["name"] for item in raw if isinstance(item, dict) and isinstance(item.get("name"), str))
    if "autorelease: tagged" not in labels or "autorelease: pending" in labels:
        rendered = ", ".join(labels) or "none"
        raise SystemExit(f"release PR #{pr.get('number')} merged as {commit} has labels: {rendered}")
    print(f"release PR #{pr.get('number')} merged as {commit} acknowledged: {', '.join(labels)}")


def main(arguments):
    """Dispatch CLI arguments to land, merge, resume, unreleased, or acknowledged commands."""
    if arguments[:1] == ["land"] and len(arguments) >= 4:
        commit = land(arguments[1], arguments[2], arguments[3:])
    elif arguments[:1] == ["merge"] and len(arguments) == 2:
        commit = merge(arguments[1])
    elif arguments == ["resume"]:
        resume()
        return
    elif arguments == ["unreleased"]:
        unreleased()
        return
    elif arguments[:1] == ["acknowledged"] and len(arguments) == 2:
        acknowledged(arguments[1])
        return
    else:
        raise SystemExit(__doc__)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"commit={commit}\n")


if __name__ == "__main__":
    main(sys.argv[1:])
