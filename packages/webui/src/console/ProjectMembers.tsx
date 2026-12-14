/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Input } from "@schmiedmayerlab/grove-design-system/components/Input";
import { Label } from "@schmiedmayerlab/grove-design-system/components/Label";
import { useId, useState } from "react";
import {
  changeTitles,
  memberRole,
  type AdministeredProject,
  type MemberRole,
  type PlatformAdministration,
} from "./administration";
import { sessionOffers, type Draft } from "./administrationActions";

type Review = (draft: Draft) => void;
type Member = AdministeredProject["members"][number];

export const mayManageMembers = (
  document: PlatformAdministration,
  project: AdministeredProject,
): boolean =>
  document.administration &&
  (document.administrator || project.role === "owner");

export const InviteMember = ({
  project,
  mode,
  disabled,
  onReview,
}: {
  project: string;
  mode: "direct" | "request";
  disabled: boolean;
  onReview: Review;
}) => {
  const id = useId();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<MemberRole>("researcher");
  return (
    <form
      aria-labelledby={id}
      className="console-change-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!disabled && email.trim() !== "")
          onReview({
            mode,
            change: {
              kind: "member.invite",
              project,
              role,
              email: email.trim(),
            },
          });
      }}
    >
      <h4 id={id}>
        {mode === "direct" ? "Invite a Member" : "Request an Invitation"}
      </h4>
      <div className="console-change-fields">
        <div className="console-change-field">
          <Label htmlFor={`${id}-email`}>Recipient email</Label>
          <Input
            id={`${id}-email`}
            type="email"
            required
            autoComplete="off"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
        </div>
        <div className="console-change-field">
          <Label htmlFor={`${id}-role`}>Role</Label>
          <select
            id={`${id}-role`}
            className="console-select"
            value={role}
            onChange={(event) =>
              setRole(event.target.value === "owner" ? "owner" : "researcher")
            }
          >
            <option value="researcher">Researcher</option>
            <option value="owner">Owner</option>
          </select>
        </div>
      </div>
      <Button
        type="submit"
        size="sm"
        variant="outline"
        disabled={disabled || email.trim() === ""}
      >
        {mode === "direct" ? "Review invitation" : "Review invitation request"}
      </Button>
    </form>
  );
};

const memberActions = (
  document: PlatformAdministration,
  project: AdministeredProject,
  member: Member,
) => {
  const actions: Array<{ label: string; draft: Draft }> = [];
  const role = member.role === "owner" ? "researcher" : "owner";
  for (const mode of ["direct", "request"] as const) {
    const kinds =
      mode === "direct" ?
        mayManageMembers(document, project) ? project.changes
        : []
      : document.administration ? project.request_kinds.map((item) => item.kind)
      : [];
    const target = {
      project: project.project_id,
      researcher: member.researcher,
    };
    if (kinds.includes("role.set"))
      actions.push({
        label:
          mode === "direct" ?
            `Change to ${memberRole(role)}`
          : `Request ${memberRole(role)} Role`,
        draft: { mode, change: { kind: "role.set", ...target, role } },
      });
    if (kinds.includes("member.remove"))
      actions.push({
        label: mode === "direct" ? "Remove Member" : "Request Removal",
        draft: { mode, change: { kind: "member.remove", ...target } },
      });
  }
  for (const offer of sessionOffers(document, project, member)) {
    actions.push({
      label: changeTitles[offer.operation.kind],
      draft: { mode: "session", offer },
    });
  }
  return actions;
};

export const MemberList = ({
  document,
  project,
  disabled,
  onReview,
}: {
  document: PlatformAdministration;
  project: AdministeredProject;
  disabled: boolean;
  onReview: Review;
}) => {
  const members = project.members.map((member) => ({
    ...member,
    actions: memberActions(document, project, member),
  }));
  const actionable = members.some(
    ({ actions, session, researcher }) =>
      actions.length > 0 ||
      (document.administrator &&
        researcher !== document.researcher &&
        session === true),
  );
  return (
    <table
      className="console-member-table"
      aria-label={`Members of ${project.project_id}`}
    >
      <thead>
        <tr>
          <th scope="col">Member</th>
          <th scope="col">Role</th>
          {actionable && <th scope="col">Actions</th>}
        </tr>
      </thead>
      <tbody>
        {members.length === 0 && (
          <tr>
            <td colSpan={2}>The project has no members.</td>
          </tr>
        )}
        {members.map((member) => (
          <tr key={member.researcher}>
            <th scope="row" className="console-identifier">
              {member.researcher}
            </th>
            <td>{memberRole(member.role)}</td>
            {actionable && (
              <td>
                {document.administrator &&
                  member.researcher !== document.researcher &&
                  member.session === true && (
                    <p className="console-identifier">Session exists</p>
                  )}
                <div className="console-row-actions">
                  {member.actions.map(({ label, draft }) => (
                    <Button
                      key={label}
                      disabled={disabled}
                      size="sm"
                      variant="outline"
                      aria-label={`${label} for ${member.researcher}`}
                      onClick={() => onReview(draft)}
                    >
                      {label}
                    </Button>
                  ))}
                </div>
              </td>
            )}
          </tr>
        ))}
      </tbody>
    </table>
  );
};

export const ProjectInvitations = ({
  document,
  project,
  disabled,
  onReview,
}: {
  document: PlatformAdministration;
  project: AdministeredProject;
  disabled: boolean;
  onReview: Review;
}) => {
  if (!mayManageMembers(document, project)) return null;
  return (
    <div className="console-project-invitations">
      <h4>Open Invitations</h4>
      {project.invitations.length === 0 ?
        <p>No invitation is open.</p>
      : <ul>
          {project.invitations.map((invitation) => {
            const target = {
              project: project.project_id,
              invitation: invitation.id,
            };
            return (
              <li key={invitation.id}>
                <p>
                  Invitation <strong>{invitation.id}</strong> for a{" "}
                  {memberRole(invitation.role).toLowerCase()}
                </p>
                <p className="console-identifier">
                  Issued by{" "}
                  {invitation.inviter === document.researcher ?
                    "you"
                  : invitation.inviter}
                </p>
                <p>
                  Expires{" "}
                  <time dateTime={invitation.expires_at}>
                    {new Date(invitation.expires_at).toLocaleString(undefined, {
                      dateStyle: "medium",
                      timeStyle: "short",
                    })}
                  </time>
                </p>
                <div className="console-row-actions">
                  {project.changes.includes("invitation.revoke") && (
                    <Button
                      aria-label={`Revoke invitation ${invitation.id}`}
                      disabled={disabled}
                      size="sm"
                      variant="outline"
                      onClick={() =>
                        onReview({
                          mode: "direct",
                          change: { kind: "invitation.revoke", ...target },
                        })
                      }
                    >
                      Revoke Invitation
                    </Button>
                  )}
                  {project.changes.includes("invitation.replace") &&
                    invitation.allow_replace &&
                    invitation.inviter === document.researcher && (
                      <Button
                        aria-label={`Replace code for invitation ${invitation.id}`}
                        disabled={disabled}
                        size="sm"
                        variant="outline"
                        onClick={() =>
                          onReview({
                            mode: "direct",
                            change: { kind: "invitation.replace", ...target },
                          })
                        }
                      >
                        Replace Code
                      </Button>
                    )}
                </div>
              </li>
            );
          })}
        </ul>
      }
    </div>
  );
};
