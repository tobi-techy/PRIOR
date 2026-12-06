# Releasing Prior

Two packages ship from this repository: the Python library and its HTTP server on PyPI, and the thin TypeScript client on npm. Both are published by GitHub Actions from a tag, and each has its own: `v*` for the Python package, `sdk-v*` for the npm client. One tag publishes one package, so an SDK-only release does not re-upload a Python version that PyPI already took. Nothing here runs by hand.

## The two names

- **PyPI: `prior-sdk`.** The import package is still `prior`, so `import prior` and the `prior`, `prior-mcp` and `prior-checklist` commands are unchanged. The distribution is not called `prior` because PyPI already has an unrelated `prior` project (AI2's dataset loader, 1.x). This is the same call the npm side made: `prior-sdk` was free on 4 Dec 2026.
- **npm: `prior-sdk`.** Unclaimed on 4 Dec 2026. `prior` on npm is someone else's package.

## The two secrets

Both live in the repository under Settings → Secrets and variables → Actions. The workflows refuse to run without them and name the missing one in the error. Neither is committed anywhere.

| Secret | What it is | Who owns it |
|---|---|---|
| `PYPI_API_TOKEN` | A PyPI API token scoped to the `prior-sdk` project, from https://pypi.org/manage/account/token/ | Tobi |
| `NPM_TOKEN` | An npm automation token with write access to `prior-sdk`, from https://www.npmjs.com/settings/tokens | Tobi |

`npm publish` also asks npm for a provenance attestation, so the repository must be public for that attestation to verify.

## Order

1. **Green CI on main.** `gh run list --branch main --limit 5` shows the latest `CI` and `sdk` runs green on the commit you mean to release. A tag on a red commit publishes a broken package, and neither registry will let you take it back.
2. **Bump the version in both manifests.** The same string in `pyproject.toml` (`[project] version`) and `sdk/package.json`. Run `npm version 0.1.0 --no-git-tag-version` inside `sdk/`: it writes both `sdk/package.json` and the two version fields in `sdk/package-lock.json`, so the lockfile does not drift.
3. **Land the bump on main through a pull request** and wait for CI on the merged commit. The tag goes on the merge.
4. **Tag and push the tag.** The Python package tags `v${version}`; the npm client tags `sdk-v${version}`, which is how an SDK-only release ships without a second upload of an unchanged Python version:
   ```bash
   git tag -a v0.1.0 -m "Prior 0.1.0"            # publish pypi
   git tag -a sdk-v0.2.0 -m "prior-sdk 0.2.0"    # publish npm
   git push origin v0.1.0 sdk-v0.2.0
   ```
   Each workflow compares its tag to the version in its own manifest and stops if they disagree. `v0.1.0` on a 0.1.0 `pyproject.toml`, and `sdk-v0.2.0` on a 0.2.0 `sdk/package.json`, are the only pairings that publish.
5. **Pass the review gate before the tag.** Green CI is not the last check. The pull request that lands the release needs the automated review to have finished with no finding left open: every finding resolved or marked irrelevant, with the reason recorded. Reviews are platform-triggered on opening or pushing to a pull request, and nothing in the repository can request one.
   **This gate is closed as of 4 Dec 2026:** the organization is out of credits, so the review of the release pull request failed before finishing and recorded no findings. A tag pushed now would ship unreviewed. Wait for credits and for a review that actually runs.
6. **Watch both workflows.** `gh run list --limit 4` shows `publish pypi` and `publish npm`. They run in parallel and both must be green. If one is red the release is half-shipped: neither PyPI nor npm accepts a second upload of the same version, so the fix is a patch bump and a new tag, never a re-tag.
7. **Confirm the install lines resolve.** A tag being pushed only means the tarballs uploaded; it does not mean the registry is serving them:
   ```bash
   python -m venv /tmp/prior-release
   /tmp/prior-release/bin/pip install prior-sdk==0.1.0
   /tmp/prior-release/bin/python -c "import prior; print(prior.__file__)"
   npm view prior-sdk@0.1.0 version license dist.tarball
   ```
   The Python import must print a path inside `/tmp/prior-release`, not your checkout, and `pip show prior-sdk` must list `pydantic`, `fastapi` and `uvicorn`. The npm line must print `0.1.0`, `MIT` and a tarball URL.
8. **Keep the docs' install lines current.** They now read `pip install prior-sdk` and `npm install prior-sdk`. If step 7 fails, they are the first thing that lied to a reader: put the source install back until the registry serves the version.

## Fail-closed behaviour

- No `PYPI_API_TOKEN` or no `NPM_TOKEN`: the run stops in its first step with an `::error::` naming the secret and its owner. Nothing is published anonymously, and no upload is attempted.
- Tag and version disagree: both workflows stop before building.
- `npm publish` runs only after `npm ci`, `npm run build` and `npm test` pass, and `python -m build` runs only after the Python tree builds a wheel and a sdist.
- No review: the tag is held until the automated review of the release pull request has run with every finding resolved or marked irrelevant. A review that failed before finishing, as one does while the organization has no credits, is not a passing review.

## Licences

MIT, in `LICENSE` at the root, `license` in `pyproject.toml`, and `sdk/LICENSE` for the npm tarball: npm only packs a licence that sits inside the package directory, so `sdk/LICENSE` is a copy and both files move together when the licence changes.
