# Published image QA

A version tag in `kurok/pywrkr` starts the [Docker workflow](../../.github/workflows/docker-publish.yml).
After the multi-platform push and attestation succeed, it calls
[Published image QA](../../.github/workflows/release-qa.yml) with the version tag and the
index digest from Buildx. The automatic run skips branches, pull requests, moving major tags
and manual image builds. A QA failure makes the Docker workflow red. The images have already
been pushed at that point. PyPI and the GitHub release run independently.

## Replay a release

Open **Actions → Published image QA → Run workflow**, choose `main` and enter the full release
tag. Leave **Publish** unchecked to generate an Actions artifact without any public writes.
The equivalent CLI command is

```sh
gh workflow run release-qa.yml --ref main -f tag=v8.0.2 -f publish=false
```

Use **Publish** only to publish or refresh a generated report from `main`. The workflow
leaves hand-written reports such as the 8.0.2 page alone. Select **Re-run failed jobs**
on the original run to retry a transient failure while its input artifacts are available.
Start a fresh run to pick up wiki edits.

## What runs

1. The preparation job checks out the harness, resolves the tag to a commit and checks its
   package version. It snapshots the tag's CI manual, the current wiki revision and the tagged
   renderer checksum. Both public registry indexes must agree and contain Linux AMD64 and
   ARM64 manifests. Automatic runs also require the digest returned by the publishing job.
2. Four native Linux runners pull the platform manifests by digest. They check the image
   revision, architecture, installed renderer, UID and package version. No local build or
   `latest` fallback is used. The containers have a read-only root, dropped capabilities,
   loopback-only networking and a separate writable output directory per fixture.
3. Each variant runs 37 CLI cases, including multi-URL baselines, error handling, import and
   replay, scenarios, distributed workers, CSV and HTML consistency. The 9,999, 10,000 and
   10,001 request tests check when `p99.99` becomes available. The included
   [8.0.1 JSON baseline](baseline-8.0.1.json) came from the 10,000-request loopback fixture.
   It tests backward compatibility with a real saved file, including the unknown verdict
   when the new run lacks enough samples.
4. Docker Hub AMD64 also runs seven batch tests, ten baseline lifecycle tests, eleven user
   journeys, the manual and wiki CI examples, Python APIs, metrics, HTTP/2, WebSockets and
   distributed workers. The wiki batch runs three endpoints in order at 50 connections for
   30 seconds each. Request counts must match the server's observations. Timings apply only
   to the fixtures. The intentional threshold, interruption and regression failures must
   return the documented exit codes.
5. Installed Google Chrome opens 99 original HTML reports offline at 1,372, 1,024, 769, 390
   and 312 CSS pixels. Checks cover summary data, label bounds, overlap, scroll reach, the
   last percentile and its tooltip. Chrome saves 224 full-page and detail screenshots. A
   failure stops publication. The narrow layouts use desktop Chrome with simulated viewports.
6. Download the `qa-report` Actions artifact, extract the inner ZIP and open `QA.html`.
   The artifact contains the wiki Markdown and selected PNGs as well. Intermediate matrix
   artifacts and failure screenshots expire after seven days. The report artifact lasts 30 days.

## Publication and recovery

Only the publication job has `contents: write`. It uses the repository's `GITHUB_TOKEN`,
an initialized wiki on `master`, and an existing release that accepts attachments. Both public
registry tags must be available. Docker Hub publishing still uses the existing image workflow's
credentials. No registry or wiki credentials are passed into test containers.

The publisher uploads the ZIP as a release asset with a checksum suffix and verifies GitHub's
SHA-256. This keeps the large download out of wiki history. It commits the page, selected
screenshots and audit JSON to the wiki and adds navigation via **Release QA reports**.
After fetching the public page and checking the uploaded wiki assets it adds one link to the
existing release notes. It never force-pushes or replaces an existing release asset. A retry
of the same artifact reuses the matching ZIP. A new QA run can produce a new archive.

If a registry tag is missing, finish publishing the matching images before retrying. For a
failed release upload, check that the release exists and accepts new assets. For a failed wiki
push, check wiki access and retry from a fresh clone. A failure after uploading the archive
can leave a verified ZIP on the release. The release notes stay unchanged until wiki
verification succeeds.

## Run locally

Use a clean checkout with the requested tag, Python 3.11+, Docker with Buildx and support for
both architectures, and Google Chrome. From the repository root, run the following commands in
Bash. This creates a fresh output tree and performs no public writes.

```bash
set -euo pipefail
tag=v8.0.2
work=$(mktemp -d)
qa=tests/release_qa
git clone --depth=1 --branch master https://github.com/kurok/pywrkr.wiki.git "$work/wiki"
python3 "$qa/pipeline.py" prepare "$tag" "$work/wiki" "$work/snapshot"
for registry in ghcr hub; do
  for arch in amd64 arm64; do
    python3 "$qa/run_image.py" "$work/snapshot" "$work/evidence" "$registry" "$arch"
  done
done
python3 "$qa/pipeline.py" collect "$work/snapshot" "$work/evidence"
uv run --no-project --with playwright==1.66.1 python "$qa/browser.py" "$work/evidence" "${tag#v}"
python3 "$qa/report.py" "$work/evidence" "${tag#v}" "$work/publication"
uv run --no-project --with playwright==1.66.1 python "$qa/browser.py" "$work/publication" "${tag#v}" --viewer
echo "$work/publication"
```

Run `uv run pytest tests/release_qa` for the fast regression tests. They use synthetic
evidence and local Git repositories and require no Docker daemon or publication token.
