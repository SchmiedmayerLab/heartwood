/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { readFileSync } from "node:fs";
import AccessibilityScanner from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import {
  administrationFixture,
  memberAdministrationFixture,
  ownInvitation,
  otherMember,
  projectionFixture,
} from "../test/projectionFixture";
import { decisionReceipt, requestsFixture } from "../test/requestsFixture";
import {
  captureDocumentationScreenshot,
  documentationScreenshotDirectory,
  documentationThemes,
  prepareDocumentationScreenshot,
} from "./documentation-screenshots";
import { settle } from "./settle";

const proposal_sha256 = "a".repeat(64);
const reviewFields = { proposal_sha256, valid_until: "2099-01-01T00:00:00Z" };
const confirmation = (operation: unknown) => ({ operation, proposal_sha256 });

// The console's own policy, so a page that needs anything else fails here.
const contentSecurityPolicy =
  "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'";
test.use({
  baseURL: "http://127.0.0.1:4174",
  locale: "en-US",
  timezoneId: "UTC",
});

// The control service's projection of a researcher with a session in each state.
const projection: unknown = JSON.parse(
  readFileSync(
    new URL(
      "../../../../fixtures/synthetic/platform-contract/platform-projection.json",
      import.meta.url,
    ),
    "utf8",
  ),
);
// The control service's administration document of an administrator.
const administration = administrationFixture();
const noAdministration = {
  ...administration,
  administrator: false,
  changes: [],
  projects: [],
};
const emptyProjection = {
  ...(projection as Record<string, unknown>),
  projects: [],
};

// Set to a directory to keep a screenshot of each layout.
const screenshotDirectory = process.env.HEARTWOOD_CONSOLE_SCREENSHOTS;

const openConsole = async (
  page: Page,
  signedIn: boolean,
  projects: unknown = emptyProjection,
  requests: unknown = { requests: [] },
  administered: unknown = noAdministration,
  own: unknown = { requests: [] },
): Promise<void> => {
  // A function answers each request with the list as it stands then.
  await page.route("**/api/projects", (route) =>
    route.fulfill({
      json:
        typeof projects === "function" ?
          (projects as () => unknown)()
        : projects,
    }),
  );
  await page.route("**/api/administration", (route) =>
    route.fulfill({ json: administered }),
  );
  await page.route(/\/api\/requests\?own=true$/, (route) =>
    route.fulfill({ json: own }),
  );
  await page.route("**/api/requests", (route) =>
    route.fulfill({
      json:
        typeof requests === "function" ?
          (requests as () => unknown)()
        : requests,
    }),
  );
  await page.route("**/console.html", async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      headers: {
        ...response.headers(),
        "content-security-policy": contentSecurityPolicy,
      },
    });
  });
  await page.route("**/api/session", (route) =>
    signedIn ?
      route.fulfill({
        json: { name: "Synthetic Researcher", csrf_token: "synthetic-csrf" },
      })
    : route.fulfill({ status: 401, json: { error: "not signed in" } }),
  );
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      const recorded = window as unknown as { violations?: string[] };
      recorded.violations = [
        ...(recorded.violations ?? []),
        event.violatedDirective,
      ];
    });
  });
  await page.goto("/console.html");
};

const policyViolations = (page: Page): Promise<string[]> =>
  page.evaluate(
    () => (window as unknown as { violations?: string[] }).violations ?? [],
  );

for (const [name, colorScheme, width, height] of [
  ["light", "light", 1440, 900],
  ["dark", "dark", 1440, 900],
  ["phone-light", "light", 390, 844],
  ["phone-dark", "dark", 390, 844],
] as const)
  for (const signedIn of [true, false])
    test(`renders the console entry ${signedIn ? "signed in" : "signed out"} in ${name}`, async ({
      page,
    }) => {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width, height });
      // The signed-out page stays after a sign-out in this browser; any other signed-out
      // visit goes to the sign-in.
      if (!signedIn)
        await page.addInitScript(() =>
          window.localStorage.setItem("heartwood-console-signed-out", "1"),
        );
      await openConsole(page, signedIn);
      await expect(page.locator("html")).toHaveAttribute(
        "data-theme",
        colorScheme,
      );
      if (signedIn) {
        await expect(page.getByText("Synthetic Researcher")).toBeVisible();
        await expect(
          page.getByRole("button", { name: "Sign out" }),
        ).toBeVisible();
      } else {
        await expect(page.getByRole("link", { name: "Sign in" })).toBeVisible();
      }
      await expect(page.locator("body")).toHaveJSProperty("scrollWidth", width);
      const results = await new AccessibilityScanner({ page }).analyze();
      expect(results.violations).toEqual([]);
      expect(await policyViolations(page)).toEqual([]);
      if (screenshotDirectory !== undefined)
        await page.screenshot({
          path: `${screenshotDirectory}/${signedIn ? "signed-in" : "signed-out"}-${name}.png`,
          fullPage: true,
        });
    });

test("sends a signed-out visit to the sign-in once", async ({ page }) => {
  // A sign-in that comes back without a session, as when the browser keeps no cookie.
  let signIns = 0;
  await page.route("**/oauth/sign-in", (route) => {
    signIns += 1;
    return route.fulfill({
      status: 302,
      headers: { location: "/console.html" },
    });
  });
  await openConsole(page, false);
  await expect(page.getByRole("alert")).toHaveText(
    "The sign-in did not complete. Sign in again to continue.",
  );
  await expect(page.getByRole("link", { name: "Sign in" })).toHaveAttribute(
    "href",
    "/oauth/sign-in",
  );
  expect(signIns).toBe(1);
});

test("follows a change of the system appearance without a toggle", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "light" });
  await openConsole(page, true);
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.getByRole("button", { name: /mode/ })).toHaveCount(0);
});

const scan = async (page: Page, width: number): Promise<void> => {
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", width);
  await settle(page);
  const results = await new AccessibilityScanner({ page }).analyze();
  expect(results.violations).toEqual([]);
  expect(await policyViolations(page)).toEqual([]);
};

const keep = async (page: Page, name: string): Promise<void> => {
  if (screenshotDirectory === undefined) return;
  await settle(page);
  await page.screenshot({
    path: `${screenshotDirectory}/${name}.png`,
    fullPage: true,
  });
};

/** Move the mouse, so the review's confirm control is armed as a person would see it. */
const armByPointer = async (page: Page): Promise<void> => {
  await page.mouse.move(10, 10);
  await page.mouse.move(60, 60, { steps: 5 });
  await expect(page.getByText(/ is available\.$/)).toBeAttached();
};

const project = (page: Page, name: string) =>
  page.getByRole("region", { name, exact: true });

for (const [name, colorScheme, width, height] of [
  ["light", "light", 1440, 900],
  ["dark", "dark", 1440, 900],
  ["phone-light", "light", 390, 844],
  ["phone-dark", "dark", 390, 844],
] as const)
  test(`renders the projects, the sessions and their reviews in ${name}`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height });
    await openConsole(page, true);
    await expect(
      page.getByText("You are not a member of a project."),
    ).toBeVisible();
    await scan(page, width);
    await keep(page, `empty-${name}`);

    await openConsole(page, true, projection);
    await expect(
      project(page, "analysis").getByRole("progressbar", { name: "Startup" }),
    ).toBeVisible();
    // The step text stands below the bar, without the renderer's share.
    await expect(
      project(page, "analysis")
        .getByText("Step 2 of 3: Preparing the gateway")
        .filter({ visible: true }),
    ).toHaveCount(1);
    await expect(project(page, "analysis").getByText(/%/)).toBeHidden();
    await expect(
      project(page, "trial").getByText(
        "Failed. The gateway image cannot be pulled.",
      ),
    ).toBeVisible();
    await expect(
      project(page, "cohort").getByRole("link", { name: "Open session" }),
    ).toHaveAttribute(
      "href",
      "https://0000000000000002.sessions.example.test/",
    );
    await scan(page, width);
    await keep(page, `projects-${name}`);

    await project(page, "demo").getByRole("button", { name: "Launch" }).click();
    const launch = project(page, "demo").getByRole("region", {
      name: "Launch Session",
    });
    await expect(launch.getByRole("heading")).toBeFocused();
    await expect(launch.locator("pre")).toHaveText(
      JSON.stringify({ kind: "session.launch", project: "demo" }, null, 2),
    );
    await scan(page, width);
    await armByPointer(page);
    // The armed confirm control is no longer disabled, so axe checks its contrast.
    await scan(page, width);
    await keep(page, `launch-review-${name}`);
    await launch.getByRole("button", { name: "Cancel" }).click();

    await project(page, "cohort")
      .getByRole("button", { name: "Delete" })
      .click();
    const deletion = project(page, "cohort").getByRole("region", {
      name: "Delete Session",
    });
    await expect(
      deletion.getByText("This cannot be undone.", { exact: false }),
    ).toBeVisible();
    await scan(page, width);
    await armByPointer(page);
    // The armed confirm control is no longer disabled, so axe checks its contrast.
    await scan(page, width);
    await keep(page, `delete-review-${name}`);
  });

test("launches a session from the keyboard after the review settles", async ({
  page,
}) => {
  const sent: unknown[] = [];
  await page.route("**/api/operations", async (route) => {
    sent.push(route.request().postDataJSON());
    expect(route.request().headers()["x-heartwood-csrf"]).toBe(
      "synthetic-csrf",
    );
    await route.fulfill({
      json: { proposal_sha256, sequence: 3, outcome: "applied" },
    });
  });
  await openConsole(page, true, projection);
  const demo = project(page, "demo");
  await demo.getByRole("button", { name: "Launch" }).focus();
  await page.keyboard.press("Enter");
  const review = demo.getByRole("region", { name: "Launch Session" });
  await expect(review.getByRole("heading")).toBeFocused();
  const confirm = review.getByRole("button", { name: "Launch Session" });
  // Right away the confirm control is inert, and Enter on it sends nothing.
  await confirm.focus();
  await page.keyboard.press("Enter");
  expect(sent).toEqual([]);
  await expect(confirm).not.toHaveAttribute("aria-disabled", "true");
  await confirm.focus();
  await page.keyboard.press("Enter");
  await expect(demo.getByRole("status")).toHaveText(
    "The launch was accepted. The session opens when its gateway is ready.",
  );
  expect(sent).toEqual([
    confirmation({ kind: "session.launch", project: "demo" }),
  ]);
});

test.describe("on a touch screen", () => {
  test.use({
    hasTouch: true,
    isMobile: true,
    viewport: { width: 390, height: 844 },
  });

  test("a double tap on a control confirms nothing and a later tap stops the session", async ({
    page,
  }) => {
    const sent: unknown[] = [];
    await page.route("**/api/operations", async (route) => {
      sent.push(route.request().postDataJSON());
      await route.fulfill({
        json: { proposal_sha256, sequence: 4, outcome: "applied" },
      });
    });
    await openConsole(page, true, projection);
    const cohort = project(page, "cohort");
    await cohort.getByRole("button", { name: "Stop" }).tap();
    const confirm = cohort.getByRole("button", { name: "Stop Session" });
    // The inert control reports aria-disabled until a tap arms it, so the taps skip
    // Playwright's wait for an enabled element.
    await confirm.tap({ force: true });
    expect(sent).toEqual([]);
    // The confirm control arms only after a quiet interval without presses.
    // eslint-disable-next-line sonarjs/no-fixed-wait-in-tests
    await page.waitForTimeout(700);
    await confirm.tap({ force: true });
    await expect(cohort.getByRole("status")).toHaveText(
      "The session was stopped.",
    );
    expect(sent).toEqual([
      confirmation({ kind: "session.stop", project: "cohort" }),
    ]);
  });
});

test("shows a refusal inside the review that passes the checks in dark mode", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/operations", (route) =>
    route.fulfill({
      status: 403,
      json: {
        error: "the change needs a sign-in within the last 900 seconds",
        code: "sign-in-not-recent",
        sign_in_url: new URL("/oauth/sign-in?fresh=1", route.request().url())
          .href,
      },
    }),
  );
  await openConsole(page, true, projection);
  const cohort = project(page, "cohort");
  await cohort.getByRole("button", { name: "Delete" }).click();
  await armByPointer(page);
  await cohort.getByRole("button", { name: "Delete Session" }).click();
  const alert = cohort.getByRole("alert");
  await expect(alert).toContainText("The platform refused the operation");
  await expect(
    alert.getByRole("link", { name: "Sign in again" }),
  ).toBeVisible();
  await scan(page, 1440);
  await keep(page, "refusal-dark");
});

const request = (page: Page, name: string) =>
  page.getByRole("region", { name, exact: true });

for (const [name, colorScheme, width, height] of [
  ["light", "light", 1440, 900],
  ["dark", "dark", 1440, 900],
  ["phone-light", "light", 390, 844],
  ["phone-dark", "dark", 390, 844],
] as const)
  test(`renders the requests, a decision review and an invitation code in ${name}`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height });
    const listed = requestsFixture();
    await page.route("**/api/requests/14/decision", (route) => {
      // The approved request leaves the list.
      listed.requests = listed.requests.filter((item) => item.request !== 14);
      return route.fulfill({
        json: {
          ...decisionReceipt(14, "applied"),
          invitation: {
            id: "0123456789abcdef",
            code: "synthetic-invitation-code-5Qx2",
            expires_at: "2026-12-14T09:30:00+00:00",
          },
        },
      });
    });
    await openConsole(page, true, emptyProjection, () => listed);
    const allocation = request(page, "Allocation in demo");
    await expect(
      allocation.getByText("Agent in session 0000000000000001"),
    ).toBeVisible();
    await expect(
      request(page, "Member removal in demo").getByText(
        /so it can only be denied\. Since then the member is now an owner\./,
      ),
    ).toBeVisible();
    await scan(page, width);
    await keep(page, `requests-${name}`);

    await allocation.getByRole("button", { name: "Approve" }).click();
    const review = allocation.getByRole("region", { name: "Approve Request" });
    await expect(review.getByRole("heading")).toBeFocused();
    await expect(review.locator("pre").first()).toHaveText(
      JSON.stringify(
        {
          kind: "allocation.request",
          project: "demo",
          category: "compute",
          amount: "60",
        },
        null,
        2,
      ),
    );
    await scan(page, width);
    await armByPointer(page);
    await scan(page, width);
    await keep(page, `decision-review-${name}`);
    await review.getByRole("button", { name: "Approve Request" }).hover();
    await scan(page, width);
    await review.getByRole("button", { name: "Cancel" }).click();

    const invitation = request(page, "Invitation in cohort");
    await invitation.getByRole("button", { name: "Approve" }).click();
    await armByPointer(page);
    await invitation.getByRole("button", { name: "Approve Request" }).click();
    const code = page.getByRole("region", { name: "Invitation Code" });
    await expect(request(page, "Invitation in cohort")).toHaveCount(0);
    await expect(
      code.getByText("synthetic-invitation-code-5Qx2"),
    ).toBeVisible();
    await scan(page, width);
    await keep(page, `invitation-code-${name}`);
  });

test("keeps the default light hover tint on inert and pending confirmations", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "light" });
  const release = Promise.withResolvers<undefined>();
  await page.route("**/api/requests/12/decision", async (route) => {
    await release.promise;
    await route.fulfill({ json: decisionReceipt(12, "applied") });
  });
  await openConsole(page, true, emptyProjection, requestsFixture());
  const allocation = request(page, "Allocation in demo");
  await allocation
    .getByRole("button", { name: "Approve", exact: true })
    .click();
  const review = allocation.getByRole("region", { name: "Approve Request" });
  const confirm = review.getByRole("button", { name: "Approve Request" });
  await expect(confirm).toHaveAttribute("aria-disabled", "true");

  // Force hover without moving the pointer, which would arm the review.
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("DOM.enable");
  await cdp.send("CSS.enable");
  const { root } = await cdp.send("DOM.getDocument");
  const { nodeId } = await cdp.send("DOM.querySelector", {
    nodeId: root.nodeId,
    selector: ".console-review-actions > button[aria-disabled='true']",
  });
  const groveHoverTint = / \/ 0\.8\)$/;
  await cdp.send("CSS.forcePseudoState", {
    nodeId,
    forcedPseudoClasses: ["hover"],
  });
  await expect.soft(confirm).toHaveCSS("background-color", groveHoverTint);
  await expect(confirm).toHaveCSS("opacity", "0.5");
  await cdp.send("CSS.forcePseudoState", { nodeId, forcedPseudoClasses: [] });
  await cdp.detach();

  await armByPointer(page);
  await confirm.click();
  try {
    await expect(review).toHaveAttribute("aria-busy", "true");
    const pending = review.getByRole("button", { name: "Loading" });
    await pending.hover();
    await expect.soft(pending).toHaveCSS("background-color", groveHoverTint);
  } finally {
    release.resolve(undefined);
  }
});

test("denies a request from the keyboard after the review settles", async ({
  page,
}) => {
  const sent: unknown[] = [];
  await page.route("**/api/requests/15/decision", async (route) => {
    sent.push(route.request().postDataJSON());
    expect(route.request().headers()["x-heartwood-csrf"]).toBe(
      "synthetic-csrf",
    );
    await route.fulfill({ json: decisionReceipt(15, "denied") });
  });
  await openConsole(page, true, emptyProjection, requestsFixture());
  const role = request(page, "Member removal in demo");
  await role.getByRole("button", { name: "Deny" }).focus();
  await page.keyboard.press("Enter");
  const review = role.getByRole("region", { name: "Deny Request" });
  await expect(review.getByRole("heading")).toBeFocused();
  const confirm = review.getByRole("button", { name: "Deny Request" });
  await confirm.focus();
  await page.keyboard.press("Enter");
  expect(sent).toEqual([]);
  await expect(confirm).not.toHaveAttribute("aria-disabled", "true");
  await confirm.focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByText("Member removal in demo: The request was denied."),
  ).toBeVisible();
  expect(sent).toEqual([{ decision: "deny" }]);
});

const administeredProject = (page: Page, name: string) =>
  page.getByRole("region", { name, exact: true });

test("renders only system views in the signed-in console", async ({ page }) => {
  await openConsole(page, true, projection, requestsFixture(), administration);
  await expect(project(page, "cohort").getByRole("article")).toBeVisible();
  await expect(
    request(page, "Allocation in demo").getByRole("article"),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Project Administration" }),
  ).toBeVisible();
  await expect(page.locator('article:not([data-origin="system"])')).toHaveCount(
    0,
  );
});

test("scrolls the signed-in console on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openConsole(page, true, projection, requestsFixture(), administration);
  await expect(
    page.getByRole("heading", { name: "Project Administration" }),
  ).toBeVisible();
  const height = await page.evaluate(
    () => document.scrollingElement?.scrollHeight ?? 0,
  );
  expect(height).toBeGreaterThan(844);
  await page.mouse.move(195, 400);
  await page.mouse.wheel(0, 2000);
  await expect
    .poll(() => page.evaluate(() => window.scrollY))
    .toBeGreaterThan(0);
});

test("wraps a 512-character reference in the project creation effects on a phone", async ({
  page,
}) => {
  const reference = "g".repeat(512);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/operations/proposals", (route) =>
    route.fulfill({
      json: {
        ...reviewFields,
        operation: route.request().postDataJSON() as unknown,
        effects: [
          `Project trial is created without members, with the billing attribution ${reference} and the policy policy-1.`,
        ],
      },
    }),
  );
  await openConsole(
    page,
    true,
    emptyProjection,
    { requests: [] },
    administration,
  );
  const form = page.getByRole("form", { name: "Create a Project" });
  await form.getByLabel("Project identifier").fill("trial");
  await form.getByLabel("Billing attribution").fill(reference);
  await form.getByLabel("Policy").fill("policy-1");
  await form.getByRole("button", { name: "Review creation" }).click();
  const effect = page
    .getByRole("region", { name: "Create Project" })
    .getByRole("listitem");
  await expect(effect).toContainText(reference);
  expect(
    await effect.evaluate((item) => item.scrollWidth <= item.clientWidth),
  ).toBe(true);
  await scan(page, 390);
});

for (const [name, colorScheme, width, height] of [
  ["light", "light", 1440, 900],
  ["dark", "dark", 1440, 900],
  ["phone-light", "light", 390, 844],
  ["phone-dark", "dark", 390, 844],
] as const)
  test(`renders the project administration and its reviews in ${name}`, async ({
    page,
  }) => {
    const directory = process.env.HEARTWOOD_CONSOLE_PROJECTS_SCREENSHOTS;
    const keepProjects = async (file: string): Promise<void> => {
      if (directory === undefined) return;
      await settle(page);
      await page.screenshot({
        path: `${directory}/${file}.png`,
        fullPage: true,
      });
    };
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height });
    await page.route("**/api/operations/proposals", async (route) => {
      const operation = route.request().postDataJSON() as Record<
        string,
        unknown
      >;
      await route.fulfill({
        json: {
          ...reviewFields,
          operation,
          effects:
            operation.kind === "project.create" ?
              [
                "Project trial is created without members, with the billing attribution grant-t and the policy policy-1.",
                "A project created at run time has no bucket, datasets or job policy, and a session in it launches only after its inference budget has an allocation.",
              ]
            : ["The compute allocation of demo changes from 40 to 70 USD."],
        },
      });
    });
    await openConsole(
      page,
      true,
      emptyProjection,
      { requests: [] },
      administration,
    );
    const demo = administeredProject(page, "demo");
    await expect(demo.getByText("Your role: Owner")).toBeVisible();
    await scan(page, width);
    await keepProjects(`administration-${name}`);

    await demo.getByRole("radio", { name: "Compute" }).click();
    await demo.getByLabel("Allocated amount").fill("70");
    await demo.getByRole("button", { name: "Review allocation" }).click();
    const allocation = demo.getByRole("region", { name: "Set Allocation" });
    await expect(
      allocation.getByText(
        "The compute allocation of demo changes from 40 to 70 USD.",
      ),
    ).toBeVisible();
    await expect(allocation.locator("pre")).toHaveText(
      JSON.stringify(
        confirmation({
          kind: "allocation.set",
          project: "demo",
          category: "compute",
          amount: "70",
        }),
        null,
        2,
      ),
    );
    await scan(page, width);
    await armByPointer(page);
    await scan(page, width);
    await keepProjects(`allocation-review-${name}`);
    await allocation.getByRole("button", { name: "Cancel" }).click();

    const form = page.getByRole("form", { name: "Create a Project" });
    await form.getByLabel("Project identifier").fill("trial");
    await form.getByLabel("Billing attribution").fill("grant-t");
    await form.getByLabel("Policy").fill("policy-1");
    await form.getByRole("button", { name: "Review creation" }).click();
    const creation = page.getByRole("region", { name: "Create Project" });
    await expect(
      creation.getByText(/Project trial is created without members/),
    ).toBeVisible();
    await scan(page, width);
    await armByPointer(page);
    await scan(page, width);
    await keepProjects(`creation-review-${name}`);
    await creation.getByRole("button", { name: "Cancel" }).click();

    await openConsole(
      page,
      true,
      emptyProjection,
      { requests: [] },
      {
        ...administration,
        administrator: false,
        administration: false,
        changes: [],
        projects: administration.projects.map((project) => ({
          ...project,
          changes: [],
        })),
      },
    );
    await expect(
      page.getByText(
        /takes projects, members and allocations from its configuration/,
      ),
    ).toBeVisible();
    await expect(page.getByRole("form")).toHaveCount(0);
    await scan(page, width);
    await keepProjects(`read-only-${name}`);
  });

for (const [name, colorScheme, width] of [
  ["light", "light", 1440],
  ["dark", "dark", 1440],
  ["phone-light", "light", 390],
  ["phone-dark", "dark", 390],
] as const) {
  test(`reviews a member invitation and shows its one-time code in ${name}`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height: 844 });
    const members = memberAdministrationFixture();
    const own = {
      ...requestsFixture().requests[0],
      requester: members.researcher,
      state: "waiting",
      decisions: [],
    };
    const operation = {
      kind: "member.invite",
      project: "demo",
      role: "researcher",
      email: "named@example.test",
    };
    await page.route("**/api/operations/proposals", async (route) => {
      expect(route.request().postDataJSON()).toEqual(operation);
      await route.fulfill({
        json: {
          ...reviewFields,
          operation,
          effects: ["Issue the named invitation."],
        },
      });
    });
    let sent = 0;
    await page.route("**/api/operations", async (route) => {
      expect(route.request().postDataJSON()).toEqual(confirmation(operation));
      sent += 1;
      await route.fulfill({
        json: {
          proposal_sha256,
          sequence: 8,
          outcome: "applied",
          invitation: {
            id: ownInvitation,
            code: "example-one-time-code",
            expires_at: "2026-12-18T09:12:00Z",
          },
        },
      });
    });
    await page.route("**/api/sign-out", (route) =>
      route.fulfill({ json: { signed_out: true } }),
    );
    await openConsole(page, true, emptyProjection, { requests: [] }, members, {
      requests: [own],
    });
    await expect(
      page.getByRole("button", { name: `Stop Session for ${otherMember}` }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", {
        name: `Replace code for invitation ${ownInvitation}`,
      }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Review withdrawal of request 12" }),
    ).toBeVisible();
    const form = page.getByRole("form", { name: "Invite a Member" });
    await form.getByLabel("Recipient email").fill(operation.email);
    await form
      .getByRole("button", { name: "Review invitation" })
      .press("Enter");
    const review = page.getByRole("region", { name: "Invite Member" });
    await expect(review.getByText("Issue the named invitation.")).toBeVisible();
    const confirm = review.getByRole("button", { name: "Invite Member" });
    await expect(confirm).toHaveAttribute("aria-disabled", "true");
    expect(sent).toBe(0);
    await scan(page, width);
    await page.keyboard.press("Tab");
    await expect(confirm).toBeEnabled();
    await scan(page, width);
    await confirm.press("Enter");
    const code = page.getByRole("region", { name: "Invitation Code" });
    await expect(code.getByText("example-one-time-code")).toBeVisible();
    await expect(code.getByRole("heading")).toBeFocused();
    expect(sent).toBe(1);
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(code).toHaveCount(0);
    expect(await policyViolations(page)).toEqual([]);
  });
}

test("keeps a session review closed to confirmation after an unknown answer on a phone", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  let posts = 0;
  await page.route("**/api/operations", async (route) => {
    posts += 1;
    await route.fulfill({
      status: 502,
      json: { error: "the control service is unavailable" },
    });
  });
  await openConsole(page, true, projection);
  const demo = project(page, "demo");
  await demo.getByRole("button", { name: "Launch" }).press("Enter");
  const review = demo.getByRole("region", { name: "Launch Session" });
  const confirm = review.getByRole("button", { name: "Launch Session" });
  await expect(confirm).toHaveAttribute("aria-disabled", "true");
  await page.keyboard.press("Tab");
  await expect(confirm).toBeEnabled();
  await confirm.press("Enter");
  await expect(review.getByRole("alert")).toContainText(
    "could not confirm the operation",
  );
  await page.keyboard.press("Enter");
  await expect(confirm).toHaveCount(0);
  expect(posts).toBe(1);
  await scan(page, 390);
});

test("clears the invitation and signed-in console before provider navigation that the browser cancels", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const administered = memberAdministrationFixture();
  const operation = {
    kind: "invitation.replace",
    project: "demo",
    invitation: ownInvitation,
  };
  await page.route("**/api/operations/proposals", (route) =>
    route.fulfill({
      json: { ...reviewFields, operation, effects: ["Replace the code."] },
    }),
  );
  await page.route("**/api/operations", (route) =>
    route.fulfill({
      json: {
        proposal_sha256,
        sequence: 9,
        outcome: "applied",
        invitation: {
          id: ownInvitation,
          code: "example-replacement-code",
          expires_at: "2026-12-18T09:12:00Z",
        },
      },
    }),
  );
  const providerPath = "http://127.0.0.1:4174/provider-sign-out";
  await page.route("**/api/sign-out", (route) =>
    route.fulfill({
      json: { signed_out: false, end_session_url: providerPath },
    }),
  );
  await openConsole(
    page,
    true,
    emptyProjection,
    { requests: [] },
    administered,
  );
  await page
    .getByRole("button", {
      name: `Replace code for invitation ${ownInvitation}`,
    })
    .press("Enter");
  const review = page.getByRole("region", { name: "Replace Code" });
  await expect(review.getByText("Replace the code.")).toBeVisible();
  await page.keyboard.press("Tab");
  const confirm = review.getByRole("button", { name: "Replace Code" });
  await expect(confirm).toBeEnabled();
  await confirm.press("Enter");
  await expect(page.getByText("example-replacement-code")).toBeVisible();
  expect(
    await page.evaluate(() => {
      const leave = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(leave);
      return leave.defaultPrevented;
    }),
  ).toBe(true);
  await page.evaluate(() => {
    window.addEventListener("beforeunload", (event) => {
      document.documentElement.dataset.invitationAtNavigation = String(
        document.querySelector(".console-invitation-code") !== null,
      );
      event.preventDefault();
    });
  });
  const prompt = page.waitForEvent("dialog");
  const signOut = page
    .getByRole("button", { name: "Sign out" })
    .click({ noWaitAfter: true });
  const dialog = await prompt;
  expect(dialog.type()).toBe("beforeunload");
  await dialog.dismiss();
  await signOut;
  await expect(page.locator("html")).toHaveAttribute(
    "data-invitation-at-navigation",
    "false",
  );
  await expect(
    page.getByRole("heading", { name: "Not Signed In" }),
  ).toBeFocused();
  await expect(
    page.getByRole("heading", { name: "Project Administration" }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("link", { name: "End the identity provider session" }),
  ).toHaveAttribute("href", providerPath);
});

test("keeps a pending stop review attached when a refresh removes Stop", async ({
  page,
}) => {
  const before = projectionFixture();
  const withoutStop = {
    ...before,
    projects: before.projects.map((item) =>
      item.project_id === "cohort" ?
        {
          ...item,
          operations: item.operations.filter(
            ({ operation }) => operation.kind !== "session.stop",
          ),
        }
      : item,
    ),
  };
  let listed = before;
  const release = Promise.withResolvers<undefined>();
  let posts = 0;
  await page.route("**/api/operations", async (route) => {
    expect(route.request().postDataJSON()).toEqual(
      confirmation({
        kind: "session.stop",
        project: "cohort",
      }),
    );
    posts += 1;
    if (posts === 1) {
      await release.promise;
      await route.fulfill({
        status: 502,
        json: { error: "the control service is unavailable" },
      });
    } else {
      await route.fulfill({
        json: { proposal_sha256, sequence: 9, outcome: "applied" },
      });
    }
  });
  await openConsole(page, true, () => listed);
  const cohort = project(page, "cohort");
  const stop = cohort.getByRole("button", { name: "Stop", exact: true });
  await stop.click();
  const review = cohort.getByRole("region", { name: "Stop Session" });
  const confirm = review.getByRole("button", { name: "Stop Session" });
  await armByPointer(page);
  await confirm.press("Enter");
  await expect.poll(() => posts).toBe(1);

  listed = withoutStop;
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(stop).toHaveCount(0);
  await expect(review).toHaveAttribute("aria-busy", "true");
  await expect(review.getByRole("button", { name: "Cancel" })).toBeDisabled();
  await expect(review.getByRole("button", { name: "Close" })).toHaveCount(0);

  release.resolve(undefined);
  await expect(review.getByRole("alert")).toContainText(
    "could not confirm the operation",
  );
  await expect(confirm).toHaveCount(0);
  listed = before;
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(stop).toBeDisabled();
  await expect(review.getByRole("alert")).toBeVisible();
  await review.getByRole("button", { name: "Close" }).click();
  await stop.click();
  await expect(confirm).toHaveAttribute("aria-disabled", "true");
  expect(posts).toBe(1);
  await armByPointer(page);
  await confirm.press("Enter");
  await expect(cohort.getByText("The session was stopped.")).toBeVisible();
  expect(posts).toBe(2);
});

test("keeps a pending decision review attached when a refresh removes its request", async ({
  page,
}) => {
  const before = requestsFixture();
  let listed = before;
  const release = Promise.withResolvers<undefined>();
  let posts = 0;
  await page.route("**/api/requests/12/decision", async (route) => {
    expect(route.request().postDataJSON()).toEqual({ decision: "deny" });
    posts += 1;
    if (posts === 1) {
      await release.promise;
      await route.fulfill({
        status: 502,
        json: { error: "the control service is unavailable" },
      });
    } else {
      await route.fulfill({ json: decisionReceipt(12, "denied") });
    }
  });
  await openConsole(page, true, emptyProjection, () => listed);
  const allocation = request(page, "Allocation in demo");
  const deny = allocation.getByRole("button", { name: "Deny", exact: true });
  await deny.click();
  const review = allocation.getByRole("region", { name: "Deny Request" });
  const confirm = review.getByRole("button", { name: "Deny Request" });
  await armByPointer(page);
  await confirm.press("Enter");
  await expect.poll(() => posts).toBe(1);

  listed = { requests: before.requests.filter((item) => item.request !== 12) };
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(deny).toHaveCount(0);
  await expect(review).toHaveAttribute("aria-busy", "true");
  await expect(review.getByRole("button", { name: "Cancel" })).toBeDisabled();
  await expect(review.getByRole("button", { name: "Close" })).toHaveCount(0);

  release.resolve(undefined);
  await expect(review.getByRole("alert")).toContainText(
    "could not confirm the decision",
  );
  await expect(confirm).toHaveCount(0);
  listed = before;
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect(deny).toBeDisabled();
  await expect(review.getByRole("alert")).toBeVisible();
  await review.getByRole("button", { name: "Close" }).click();
  await deny.click();
  await expect(confirm).toHaveAttribute("aria-disabled", "true");
  expect(posts).toBe(1);
  await armByPointer(page);
  await confirm.press("Enter");
  await expect(
    page.getByText("Allocation in demo: The request was denied."),
  ).toBeVisible();
  expect(posts).toBe(2);
});

if (documentationScreenshotDirectory) {
  test.describe("console documentation @documentation-screenshot", () => {
    for (const theme of documentationThemes) {
      test(`projects in ${theme}`, async ({ page }) => {
        await prepareDocumentationScreenshot(page, theme);
        const state = projectionFixture();
        const projects = ["cohort", "analysis"].flatMap((id) =>
          state.projects.filter((item) => item.project_id === id),
        );
        await openConsole(page, true, { ...state, projects });
        const running = project(page, "cohort").getByRole("link", {
          name: "Open session",
        });
        await expect(running).toBeInViewport();
        await expect(
          project(page, "analysis").getByRole("progressbar"),
        ).toBeVisible();
        await expect(
          page.getByRole("heading", { name: "Projects", exact: true }),
        ).toBeInViewport();
        await scan(page, 1440);
        await captureDocumentationScreenshot(page, "console-projects", theme);
      });

      test(`project administration in ${theme}`, async ({ page }) => {
        await prepareDocumentationScreenshot(page, theme);
        await openConsole(
          page,
          true,
          emptyProjection,
          requestsFixture(),
          administration,
        );
        const demo = administeredProject(page, "demo");
        await expect(demo.getByText("Your role: Owner")).toBeVisible();
        const heading = page.getByRole("heading", {
          name: "Project Administration",
        });
        await heading.evaluate((element) =>
          element.scrollIntoView({ block: "start" }),
        );
        await expect(heading).toBeInViewport();
        await scan(page, 1440);
        await captureDocumentationScreenshot(
          page,
          "console-project-administration",
          theme,
        );
      });
    }
  });
}
