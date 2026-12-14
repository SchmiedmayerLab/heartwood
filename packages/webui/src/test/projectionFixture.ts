/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { PlatformAdministration } from "../platformAdministration.generated";
import type { PlatformProjection } from "../platformProjection.generated";

/**
 * The shared console projection with a project in every session state, read at run time
 * because the image build type-checks this package without the repository fixtures. A
 * control service test checks that the reference platform projects the same document.
 */
export const projectionFixture = (): PlatformProjection =>
  JSON.parse(
    readFileSync(
      resolve(
        import.meta.dirname,
        "../../../../fixtures/synthetic/platform-contract/platform-projection.json",
      ),
      "utf8",
    ),
  ) as PlatformProjection;

/** The path of a fetch request, as the console's page names it. */
export const requestPath = (input: RequestInfo | URL): string =>
  typeof input === "string" ? input
  : input instanceof URL ? input.pathname
  : new URL(input.url).pathname;

/** The shared administration document of an administrator, read like the projection. */
export const administrationFixture = (): PlatformAdministration =>
  JSON.parse(
    readFileSync(
      resolve(
        import.meta.dirname,
        "../../../../fixtures/synthetic/platform-contract/platform-administration.json",
      ),
      "utf8",
    ),
  ) as PlatformAdministration;

export const otherMember = "rf1424b11ec2f154eff3cfab5f44c3e62";
export const ownInvitation = "0000000000000001";
export const otherInvitation = "0000000000000002";

export const memberAdministrationFixture = (): PlatformAdministration => {
  const fixture = administrationFixture();
  return {
    ...fixture,
    request_kinds: [
      { kind: "project.request", deciding_role: "administrator" },
    ],
    projects: fixture.projects.map((project) =>
      project.project_id !== "demo" ?
        project
      : {
          ...project,
          changes: [
            "allocation.set",
            "member.invite",
            "role.set",
            "member.remove",
            "invitation.revoke",
            "invitation.replace",
          ],
          request_kinds: [
            { kind: "allocation.request", deciding_role: "administrator" },
          ],
          members: project.members.map((member) =>
            member.researcher !== otherMember ?
              member
            : {
                ...member,
                session: true,
                offers: [
                  {
                    proposal_sha256: "a".repeat(64),
                    operation: {
                      kind: "session.stop",
                      project: "demo",
                      researcher: otherMember,
                    },
                    effects: ["Stop the other member's gateway."],
                  },
                ],
              },
          ),
          invitations: [
            {
              id: ownInvitation,
              inviter: fixture.researcher,
              allow_replace: true,
              expires_at: "2026-12-18T09:12:00Z",
              role: "researcher",
            },
            {
              id: otherInvitation,
              inviter: otherMember,
              allow_replace: false,
              expires_at: "2026-12-18T09:12:00Z",
              role: "owner",
            },
          ],
        },
    ),
  };
};
