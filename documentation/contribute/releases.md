<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Release Guide

A release is created by the **Create Release** workflow from the exact current `main` commit after that commit's required checks pass.
Versions use strict Semantic Versioning without a `v` prefix, such as `0.7.1` or `0.7.1-beta.1`.

## Prepare a Release

1. Update `VERSION.toml` and every version-owned package, lock, image, installer, and documentation reference together; `deploy/verify_release_candidate.py` lists any that differ.
2. Run the complete test and documentation suites.
3. Merge the reviewed change to `main` and wait for **Main Validation** to pass on that commit.
4. Start **Create Release** from `main` with the exact version.
   When `deploy/release-model-routes.toml` lists a host or a managed route, also give the repository artifact ID of the reviewed GKE and managed drill records and the SHA-256 of that artifact ZIP.
5. Review the draft release: generated notes, assets, checksums, qualification evidence, and target commit.
   For GKE, compare the commit and producer in `agent-safety-drills.json` with the reviewed qualification run and inspect the host cases and managed route outcomes.
   The GKE host's `published_images_sha256` must match the SHA-256 of `published-images.json` inside `published-image-evidence.tar.gz`.
6. Create and push a signed, annotated tag for the reviewed commit.
   Set `VERSION` to the workflow's version and `CANDIDATE_SHA` to the full commit SHA shown in the draft.

   ```bash
   git tag -s -m "Heartwood ${VERSION}" "${VERSION}" "${CANDIDATE_SHA}"
   git verify-tag "${VERSION}"
   git push origin "refs/tags/${VERSION}"
   ```

7. Approve the `release` environment to publish once GitHub shows the tag signature as verified.

## Release Workflow Checks

The workflow stops unless all of the following hold for the commit:

- the version is valid, matches every version-owned source, and has no published release;
- the commit is still the tip of `main`, checked again before the draft and before publication;
- every catalog model source verifies, and the curated Skill revision is published on `heartwood-skills` `main`;
- the `Release Candidate Ready`, `Analyze (python)`, and `Analyze (javascript-typescript)` checks passed;
- the Native Qualification workflow passed for the commit and its evidence verifies against the commit and its attestation;
- immutable container candidates exist for the commit.

`Release Candidate Ready` requires every Main Validation job, including capable-model acceptance.
On `main`, the separate **Native Qualification** workflow qualifies and attests every commit without cancelling earlier runs; see [Native Qualification Evidence](../architecture/testing.md#native-qualification-evidence).
Release creation downloads that run's evidence and attestation, verifies them with `gh attestation verify` bound to this repository, the Native Qualification workflow, `refs/heads/main`, and the commit, and with `deploy/qualification_evidence.py`, and fails when either is missing or does not verify.
The route manifest `deploy/release-model-routes.toml` lists the reference hosts and managed model routes the release states results for.
When it lists any, the workflow checks the selected GKE qualification artifact against its successful first workflow attempt, candidate revision and reviewed digest, and fails without that artifact or without a record for each listed host and route.
Dispatch a new qualification run if an earlier attempt failed.
For the `gke` host, the release verifies the native GKE suite and matches its inspected pods and route probes to the host record.
It verifies the observed runtime identities against the candidate chart and the separately attested worker image.
The workflow rejects a different image publication even when the commit and worker digest match.
When both lists are empty, the workflow takes no qualification artifact.
The release asset `agent-safety-drills.json` records the synthetic drill outcomes, the verified host observations and the outcomes for every declared managed route.
Pull-request runs are not attested.

The release workflow also runs the full gateway stream and turn lifetime tests on the candidate commit using the signed image digests verified by Native Qualification.

The workflow builds the native assets from the commit and tests the installer layout and an installation from an empty Ubuntu container.
After the lifetime tests and native asset checks pass, it attests every asset and creates a draft release with GitHub-generated notes.
An existing version tag must be annotated, have a GitHub-verified signature, and point directly to the verified commit.
After approval the workflow requires the tag before promoting the immutable image tags and checks the same tag again before publishing the release.
It then publishes the versioned documentation.

## Authority

`CODEOWNERS` identifies the current release maintainer.
The protected `release` environment is the release-authority boundary: it accepts deployments only from protected branches and requires the maintainer's approval.
The **Semantic Version Releases** tag ruleset forbids updating, deleting, or force-moving any tag; organization administrators can bypass it.
Administrators may recover an interrupted workflow by starting **Create Release** again for the same commit while it remains the tip of `main`.
The workflow replaces the unpublished draft and accepts the existing signed tag for that commit.
Review the replacement draft before approving publication.

## Release Contents

| Item | Contents |
|---|---|
| `heartwood-installer` | Native installer script |
| `heartwood-native.tar.gz` | Application source, curated Skills, maintained runtime wheels, and browser assets |
| vLLM wheel | The CUDA 12.9 wheel pinned in `images/gpu/compatibility.toml`, for restricted environments such as Carina |
| `SHA256SUMS` | Checksums of the native archive and the vLLM wheel |
| Qualification evidence | `native-qualification-evidence.tar.gz`, the commit's native qualification evidence with its `SHA256SUMS`, and `native-qualification-evidence.sigstore.jsonl`, its attestation bundle, verified as described in [Native Qualification Evidence](../architecture/testing.md#native-qualification-evidence) |
| `gateway-lifetime-evidence.tar.gz` | Full-duration stream and turn test results, release commit and workflow attempt, and the signed image publication record used by the tests |
| `agent-safety-drills.json` | [Agent safety drill](../architecture/testing.md#agent-safety-drills) results by model route, GKE case outcomes, verified container identities, image publication checksum and producer artifact identity |
| `published-image-evidence.tar.gz` | The attested image publication record, stage receipt and verified image observations for the platform, hosted and worker stages |
| Image tags | `VERSION`, `VERSION-gpu-nvidia`, `VERSION-terra`, and `VERSION-terra-gpu-nvidia`, promoted from the commit's candidate images |
| Documentation | The `VERSION` path of the versioned site |

Every release asset carries a build provenance attestation.
Releases contain no worker image, sandbox gateway, model weights, or credentials.
The platform contract bundle is not a release asset; partners export it from the release commit as described in [Platform Contract](../operate/platform-contract.md#generate-and-review-the-current-artifacts).
A prerelease is marked as a GitHub prerelease and never becomes `latest`.

## Stable and Preview Documentation

A stable version such as `0.7.1` moves the `stable` alias and the documentation root to it.
A prerelease such as `0.7.1-beta.1` moves the `preview` alias without changing the root.
Documentation is published only for the latest release of its channel, and republishing a version with different content is rejected.

See [Support and Compatibility](../operate/support.md) for the maintained release line and pre-1.0 change policy.
