/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { createHash } from "node:crypto";
import AccessibilityScanner from "@axe-core/playwright";
import {
  expect,
  test,
  type Locator,
  type Page,
  type Route,
} from "@playwright/test";
import {
  credentialIsolation,
  emptyProjection,
  event,
  genericCapabilities,
  syntheticEvents,
  syntheticOutsideOperation,
  syntheticPlatformJob,
  syntheticProjection,
} from "../test/fixtures";
import { acceptedViewRecords, projectedView } from "../test/viewFixtures";
import type {
  ExperimentCollection,
  PlatformCapabilities,
  ReasoningEffortState,
  SessionSummary,
  StartupPlan,
  WorkflowCatalog,
} from "../types";
import {
  captureDocumentationScreenshot,
  documentationScreenshotDirectory,
  documentationThemes,
  prepareDocumentationScreenshot,
} from "./documentation-screenshots";
import { settle } from "./settle";

test.beforeEach(async ({ page }) => installGatewayRoutes(page));

const closeSheet = async (page: Page): Promise<void> => {
  const close = page.getByRole("button", { name: "Close", exact: true });
  await close.click();
  await expect(close).toBeHidden();
};

test("follows the system theme and persists an explicit choice", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/");

  const root = page.locator("html");
  await expect(root).toHaveAttribute("data-theme", "dark");
  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  const setupClose = page.getByRole("button", { name: "Close", exact: true });
  await expect(setupClose).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(setupClose).toBeHidden();
  const darkBackground = await page
    .locator(".app-shell")
    .evaluate((element) => getComputedStyle(element).backgroundColor);
  await page.getByRole("button", { name: "Switch to light mode" }).click();
  await expect(root).toHaveAttribute("data-theme", "light");
  const lightBackground = await page
    .locator(".app-shell")
    .evaluate((element) => getComputedStyle(element).backgroundColor);
  expect(lightBackground).not.toBe(darkBackground);
  expect(
    await page.evaluate(() => localStorage.getItem("heartwood.color-theme")),
  ).toBe("light");

  await page.reload();
  await expect(root).toHaveAttribute("data-theme", "light");
  const reloadedSetupClose = page.getByRole("button", {
    name: "Close",
    exact: true,
  });
  await expect(reloadedSetupClose).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(reloadedSetupClose).toBeHidden();
  await expect(
    page.getByRole("button", { name: "Switch to dark mode" }),
  ).toBeVisible();
  await expectNoAccessibilityViolations(page);
});

test("supports the researcher conversation and session workflow", async ({
  page,
}) => {
  await page.goto("/");

  await expect(page.getByText("Heartwood", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  await expect(
    page
      .getByLabel("Session context")
      .getByText("Synthetic Researcher", { exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("button", { name: "Close", exact: true }),
  ).toBeHidden();
  await page.getByLabel(/open action review settings$/u).click();
  await expect(
    page.getByRole("tab", { name: "Action Review" }),
  ).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("button", { name: "Close", exact: true }),
  ).toBeHidden();
  const newAnalysis = page.getByRole("button", { name: "New analysis" });
  await expect(newAnalysis).toHaveCSS("display", "flex");
  await expect(newAnalysis).toHaveCSS("gap", "8px");
  await expect(newAnalysis).toHaveCSS("border-top-width", "1px");
  await expect(
    page.getByRole("heading", { name: "Synthetic cohort analysis" }),
  ).toBeVisible();
  await expect(
    page.getByRole("log", { name: "Conversation transcript" }),
  ).toBeVisible();
  const inactiveWorkspacePanels = page.locator(
    '.workspace-tab-panel[data-state="inactive"]',
  );
  await expect(inactiveWorkspacePanels).toHaveCount(
    (await page
      .getByRole("tablist", { name: "Project view" })
      .getByRole("tab")
      .count()) - 1,
  );
  for (const panel of await inactiveWorkspacePanels.all()) {
    await expect(panel).toBeHidden();
  }
  const task = page.getByRole("textbox", { name: "Task", exact: true });
  await expect(task).toBeDisabled();
  await expect(page.getByLabel("Pause agent")).toBeDisabled();
  await expect(page.getByText("Setup needed", { exact: true })).toBeVisible();
  await expect(
    page.getByText("Boundary evidence", { exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText("Workflow progress", { exact: true }),
  ).toHaveCount(0);
  await expect(
    page.getByText("I will run the repository-verified cohort Skill."),
  ).toBeVisible();
  await expect(
    page.getByText("Workstation or container", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText("Not configured", { exact: true })).toBeVisible();
  await expectNoAccessibilityViolations(page);

  const approval = page.getByRole("region", { name: "Review 1 action" });
  await expect(
    approval.getByText("Allow runs it once. Reject skips it."),
  ).toBeVisible();
  await expect(approval.getByText("Low Risk")).toBeVisible();
  await expect(
    approval.getByText("build the aggregate synthetic target-condition cohort"),
  ).toBeVisible();
  const allowActions = page.getByLabel("Allow Once (1 action)");
  await expect(allowActions).toBeVisible();
  await allowActions.click();

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export audit" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe("session-test-audit.jsonl");

  await page.getByRole("button", { name: "Specialists" }).click();
  await expect(
    page.getByRole("heading", { name: "Research specialists" }),
  ).toBeVisible();
  await expect(page.getByText("Research Planner")).toBeVisible();
  await page.getByText("Additional roles").click();
  await expect(page.getByText("Analysis Implementer")).toBeVisible();
  await expect(
    page.getByText(
      "Tool-enabled specialists require restart-safe child review.",
    ),
  ).toBeVisible();
  await closeSheet(page);

  await page.getByRole("button", { name: "Skills" }).click();
  await expect(page.getByRole("heading", { name: "Skills" })).toBeVisible();
  await expect(page.getByText("omop-cohort-summary")).toBeVisible();
  await expect(page.getByText("baseline-model")).toBeVisible();
  await expect(page.getByText("aggregate-export")).toBeVisible();
  await closeSheet(page);

  const modelPolicyButton = page.getByRole("button", {
    name: "Settings",
    exact: true,
  });
  await modelPolicyButton.click();
  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  const hostedConnection = page.locator(".connection-row").filter({
    has: page.getByText("OpenAI", { exact: true }),
  });
  await hostedConnection.getByRole("button", { name: "Connect" }).click();
  await page.getByLabel("API key").fill("synthetic-runtime-token");
  const loadModels = page.getByRole("button", { name: "Load models" });
  await expect(loadModels).toBeVisible();
  await loadModels.click();
  const modelPicker = page.getByLabel("Models available from OpenAI");
  await expect(modelPicker).toContainText("Research Coder");
  await modelPicker.click();
  await page.getByPlaceholder("Search models").fill("Research");
  await expect(
    page.getByRole("option", { name: "Research Coder - research-coder" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Use model" }).click();
  await expect(page.getByRole("heading", { name: "Settings" })).toBeVisible();
  await expect(
    page.getByLabel("Active model profile", { exact: true }),
  ).toContainText("OpenAI · research-coder");
  await expect(page.getByText("Authorized", { exact: true })).toBeVisible();
  const approvalsTab = page.getByRole("tab", { name: "Action Review" });
  const modelsTab = page.getByRole("tab", { name: "Models" });
  await approvalsTab.click();
  await expect(
    page.getByRole("radio", { name: /Review Every Action/u }),
  ).toBeChecked();
  await expect(
    page.getByRole("radio", { name: /Review Changes/u }),
  ).toBeVisible();
  await approvalsTab.press("ArrowLeft");
  await expect(modelsTab).toHaveAttribute("aria-selected", "true");
  await expect(page.getByText("No recommended models available")).toBeVisible();
  await page.getByText("Other model", { exact: true }).click();
  await page.getByLabel("Model repository").fill("example/research-model-gguf");
  await page.getByText("Version options", { exact: true }).click();
  await page.getByLabel("Model revision").fill("reviewed-release");
  await page.getByRole("button", { name: "Check model" }).click();
  await expect(page.getByText("Research Model Q4_K_M")).toBeVisible();
  await expect(page.getByText(/balanced single-file GGUF/u)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("heading", { name: "Settings" })).toBeHidden();
  await expect(modelPolicyButton).toBeFocused();
  await expect(task).toBeEnabled();

  await task.fill("Fit a training-only age-only condition-history baseline");
  const activity = page.getByRole("status", {
    name: "Heartwood is working on your task",
  });
  await Promise.all([
    page.getByLabel("Send task").click(),
    expect(activity).toBeVisible(),
    expect(task).toBeDisabled(),
  ]);
  await expect(activity).toBeHidden();
  await expect(
    page.getByText("Fit a training-only age-only condition-history baseline"),
  ).toBeVisible();

  await page.getByRole("button", { name: "New analysis" }).click();
  await expect(
    page.getByRole("heading", { name: "Untitled session" }),
  ).toBeVisible();
  await page.getByLabel("Rename session").click();
  await page.getByLabel("Session title").fill("Reproducible analysis");
  await page.getByLabel("Session title").press("Enter");
  await expect(
    page.getByRole("heading", { name: "Reproducible analysis" }),
  ).toBeVisible();
});

test("keeps session navigation usable on a narrow notebook viewport", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 760 });
  await page.goto("/");

  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("heading", { name: "Synthetic cohort analysis" }),
  ).toBeVisible();
  await page.getByLabel("Open sessions").click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await expect(
    page.getByRole("button", {
      name: /^Synthetic cohort analysis .+, Action review needed$/u,
    }),
  ).toBeVisible();
  await expect(
    page.getByText("Review Every Action", { exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  const approval = page.getByRole("region", {
    name: "Review 1 action",
  });
  await expect(approval).toBeVisible();
  await expect(page.getByLabel("Allow Once (1 action)")).toBeVisible();
  await page.getByLabel(/open action review settings$/u).click();
  // A pending action set keeps waiting for the researcher; the gateway decides
  // whether the mode may change, and tightening stays available.
  const reviewEveryAction = page.getByRole("radio", {
    name: /Review Every Action/u,
  });
  await expect(reviewEveryAction).toBeChecked();
  await expect(reviewEveryAction).toBeEnabled();
  await page.keyboard.press("Escape");
  const conversationTab = page.getByRole("tab", { name: "Conversation" });
  await conversationTab.focus();
  await conversationTab.press("ArrowRight");
  const files = page.getByRole("region", { name: "Project files" });
  await expect(files).toBeVisible();
  const fileEntry = files.getByRole("button", { name: "analysis.py" });
  await fileEntry.focus();
  await fileEntry.press("Enter");
  await expect(
    page.getByRole("region", { name: "Read-only file: analysis.py" }),
  ).toContainText("cohort_size = 42");
  const filesTab = page.getByRole("tab", { name: "Files" });
  await filesTab.focus();
  await filesTab.press("ArrowRight");
  const researchTab = page.getByRole("tab", { name: "Research", exact: true });
  await expect(researchTab).toBeFocused();
  await expect(researchTab).toHaveAttribute("aria-selected", "true");
  await expect(
    page.getByRole("tabpanel", { name: "Research", exact: true }),
  ).toContainText("No research workflows are available.");
  await page.getByText("Project Experiment Records", { exact: true }).click();
  await expect(
    page.getByText("No experiments recorded in this project.", {
      exact: true,
    }),
  ).toBeVisible();
  await expectNoAccessibilityViolations(page);
  await researchTab.focus();
  await researchTab.press("ArrowRight");
  const changes = page.getByRole("region", { name: "Project changes" });
  await expect(changes).toBeVisible();
  const changeEntry = changes.getByRole("button", {
    name: "analysis.py Modified",
  });
  await changeEntry.focus();
  await changeEntry.press("Enter");
  await expect(
    page.getByRole("region", { name: "Read-only change: analysis.py" }),
  ).toContainText("cohort_size = 42");
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 390);
  await expectNoAccessibilityViolations(page);
});

test("keeps grouped action review usable on a tablet viewport", async ({
  page,
}) => {
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  await page.keyboard.press("Escape");

  const approval = page.getByRole("region", {
    name: "Review 1 action",
  });
  await expect(approval).toBeInViewport({ ratio: 1 });
  await expect(page.getByLabel("Reject (1 action)")).toBeVisible();
  await expect(page.getByLabel("Allow Once (1 action)")).toBeVisible();
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 768);
  await expectNoAccessibilityViolations(page);
});

test("supports keyboard review, reduced motion, and high-zoom reflow", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.setViewportSize({ width: 320, height: 800 });
  await page.goto("/?configured-model=1");
  await page.keyboard.press("Escape");

  const approval = page.getByRole("region", {
    name: "Review 1 action",
  });
  const heading = approval.getByRole("heading", {
    name: "Review 1 action",
  });
  await expect(heading).toBeFocused();
  const argumentsDisclosure = approval.getByText(
    "Exact arguments proposed by the model",
  );
  await argumentsDisclosure.focus();
  await page.keyboard.press("Enter");
  await expect(argumentsDisclosure.locator("..")).toHaveAttribute("open", "");

  const reject = page.getByLabel("Reject (1 action)");
  await reject.focus();
  await page.keyboard.press("Enter");
  await expect(approval).toBeHidden();
  await expect(
    page.getByRole("status", { name: "Agent status" }),
  ).toContainText("Action Set Rejected");
  await expect(page.getByLabel("Task", { exact: true })).toBeFocused();
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 320);

  const animationName = await page.evaluate(() => {
    const marker = document.createElement("span");
    marker.className = "streaming-cursor";
    document.body.append(marker);
    const value = window.getComputedStyle(marker).animationName;
    marker.remove();
    return value;
  });
  expect(animationName).toBe("none");
  await expectNoAccessibilityViolations(page);
});

test("shows an outside operation review without expansion at high zoom", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 800 });
  await page.goto("/?configured-model=1&outside-review=1");
  await page.keyboard.press("Escape");

  const approval = page.getByRole("region", {
    name: "Review outside operation",
  });
  await expect(
    approval.getByRole("heading", { name: "Review outside operation" }),
  ).toBeFocused();
  await expect(approval.getByText("Leaves the sandbox")).toBeVisible();
  await expect(
    approval.getByText("synthetic-results", { exact: true }),
  ).toBeVisible();
  await expect(approval.getByLabel("Request sent to the service")).toHaveText(
    /"cohort": "aggregate"/u,
  );
  await expect(approval.getByText(/Model-provided summary/u)).toHaveCount(0);
  await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 320);
  await expectNoAccessibilityViolations(page);
});

for (const colorScheme of ["light", "dark"] as const)
  test(`shows a platform job review on a phone in ${colorScheme} mode`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/?configured-model=1&platform-job=1");
    await page.keyboard.press("Escape");

    const approval = page.getByRole("region", {
      name: "Review outside operation",
    });
    const operation = approval.getByRole("list", {
      name: "Platform operation",
    });
    await expect(
      operation.getByText(
        "Resource limits: cpu 2 core, duration 1800 s, gpu 1 synthetic-gpu",
      ),
    ).toBeVisible();
    await expect(
      operation.getByText(/^Approval is not admission\./u),
    ).toBeVisible();
    await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 390);
    await expectNoAccessibilityViolations(page);
  });

for (const colorScheme of ["light", "dark"] as const)
  test(`shows research services on a phone in ${colorScheme} mode`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/?configured-model=1");
    await page.keyboard.press("Escape");
    await page.getByLabel("Open sessions").click();
    await page.getByRole("button", { name: "Research services" }).click();
    await expect(
      page.getByRole("heading", { name: "Research services" }),
    ).toBeVisible();
    await expect(page.getByText("Synthetic catalog")).toBeVisible();
    await expect(
      page.getByText(
        "Enabled for new sessions: catalog__find_records_aaaaaaaa",
      ),
    ).toBeVisible();
    await expect(page.locator("body")).toHaveJSProperty("scrollWidth", 390);
    await expectNoAccessibilityViolations(page);
  });

test("confirms a new project before creating private state", async ({
  page,
}) => {
  await page.goto("/?new-project=1");

  await expect(
    page.getByRole("heading", { name: "Set up Heartwood" }),
  ).toBeVisible();
  await expect(
    page.getByText(
      "Review this project before Heartwood creates private project state.",
    ),
  ).toBeVisible();

  await page.getByRole("button", { name: "Use this project" }).click();

  await expect(
    page.getByRole("button", { name: "Use this project" }),
  ).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("heading", { name: "Main session" }),
  ).toBeVisible();
});

test("renders session views and opens the review of a press", async ({
  page,
}) => {
  await page.goto("/?configured-model=1&views=1");
  await page.keyboard.press("Escape");

  const views = page.getByRole("region", { name: "Views" });
  const request = views.getByRole("article", {
    name: "Agent view: composed by the agent, not verified by Heartwood. Request more GPU hours",
  });
  await expect(request).toBeVisible();
  await expect(
    views.getByRole("article", {
      name: "Service view from control-service: not verified by Heartwood. Allocation request status",
    }),
  ).toBeVisible();
  await expect(views.getByText("Requests awaiting a decision")).toBeVisible();
  await expect(views.locator("a, img")).toHaveCount(0);
  // One tab is shown at a time.
  const storage = views.getByText("Storage used", { exact: false });
  await expect(storage).toBeHidden();
  await views.getByRole("tab", { name: "Storage" }).click();
  await expect(storage).toBeVisible();
  await expectNoAccessibilityViolations(page);

  await request.getByLabel("Additional hours").fill("20");
  await request
    .getByRole("checkbox", { name: "Notify me when decided" })
    .click();
  const press = request.getByRole("button", { name: "Review request" });
  await press.scrollIntoViewIfNeeded();
  const box = await press.boundingBox();
  if (box === null) throw new Error("The control has no position");
  const pointer = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  const posted = page.waitForRequest(
    (sent) =>
      sent.url().endsWith("/commands") &&
      (sent.postDataJSON() as { kind?: string }).kind === "control.press",
  );
  await page.mouse.click(pointer.x, pointer.y);
  const command = (await posted).postDataJSON() as {
    payload: Record<string, unknown>;
  };
  expect(command.payload).toEqual({
    view_event_id: "event-view-agent-request-form",
    control_id: "submit",
    scope: "",
    values: {
      "/request/hours": "20",
      "/request/partitions": ["gpu"],
      "/request/notify": true,
    },
  });

  const approval = page.getByRole("region", {
    name: "Review outside operation",
  });
  await expect(
    approval.getByRole("heading", { name: "Review outside operation" }),
  ).toBeFocused();
  await expect(
    approval.getByText("Control submit in an agent view"),
  ).toBeVisible();
  const allow = approval.getByRole("button", { name: /^Allow Once/u });
  await expect(allow).not.toBeFocused();
  const allowBox = await allow.boundingBox();
  if (allowBox === null) throw new Error("The review has no Allow control");
  const underPointer =
    pointer.x >= allowBox.x &&
    pointer.x <= allowBox.x + allowBox.width &&
    pointer.y >= allowBox.y &&
    pointer.y <= allowBox.y + allowBox.height;
  expect(underPointer).toBe(false);
  await expect(press).toBeDisabled();
  // Allow becomes usable once the pointer moves after the review appeared.
  await expect(allow).toBeDisabled();
  await page.mouse.move(pointer.x + 40, pointer.y - 40);
  await expect(allow).toBeEnabled();
});

for (const [width, height] of [
  [1440, 1000],
  [1280, 800],
  [390, 844],
] as const)
  test(`never approves a press by clicking again where it was pressed at ${width}x${height}`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height });
    await page.goto("/?configured-model=1&views=1&press-edge=1");
    await page.keyboard.press("Escape");
    const press = page.getByRole("button", { name: "Probe press" });
    // The control sits in the last column of a row near the lower edge of the transcript,
    // where the review's Allow control appears after the press.
    const edge = height - (width > 640 ? 112 : 104);
    await page.getByRole("log", { name: "Conversation transcript" }).evaluate(
      (list, [control, y]) => {
        const target = list.querySelector(
          `button[aria-describedby="${control}"]`,
        );
        const box = target?.getBoundingClientRect();
        if (box !== undefined) list.scrollTop += box.top + box.height / 2 - y;
      },
      [(await press.getAttribute("aria-describedby")) ?? "", edge] as const,
    );
    const box = await press.boundingBox();
    if (box === null) throw new Error("The control has no position");
    const pointer = { x: box.x + box.width * 0.8, y: box.y + box.height / 2 };
    const decisions: string[] = [];
    page.on("request", (sent) => {
      if (!sent.url().endsWith("/commands")) return;
      const kind = (sent.postDataJSON() as { kind?: string }).kind ?? "";
      if (kind === "approve" || kind === "deny") decisions.push(kind);
    });
    await page.mouse.click(pointer.x, pointer.y);
    const allow = page.getByRole("button", { name: /^Allow Once/u });
    await expect(allow).toBeVisible();
    await expect(allow).toBeDisabled();
    if (width === 1440) {
      // At this size the review places Allow under the pointer that pressed.
      const allowBox = await allow.boundingBox();
      expect(
        allowBox !== null &&
          pointer.x >= allowBox.x &&
          pointer.x <= allowBox.x + allowBox.width &&
          pointer.y >= allowBox.y &&
          pointer.y <= allowBox.y + allowBox.height,
      ).toBe(true);
    }
    // A double click at the press point leaves focus off the inert Allow, so Space and
    // Enter approve nothing.
    await page.mouse.dblclick(pointer.x, pointer.y);
    await expect(allow).not.toBeFocused();
    await page.keyboard.press("Space");
    await page.keyboard.press("Enter");
    // eslint-disable-next-line sonarjs/no-fixed-wait-in-tests
    await page.waitForTimeout(700);
    await page.keyboard.press("Space");
    await page.keyboard.press("Enter");
    await expect(allow).not.toBeFocused();
    expect(decisions).toEqual([]);
    // Repeated clicks at the press point, with a pixel of jitter, approve nothing.
    for (let click = 0; click < 10; click += 1) {
      await page.mouse.click(pointer.x + (click % 2), pointer.y);
      // Clicks arrive at a person's pace; the interval they restart is time itself.
      // eslint-disable-next-line sonarjs/no-fixed-wait-in-tests
      await page.waitForTimeout(200);
    }
    await expect(allow).toBeDisabled();
    expect(decisions).toEqual([]);
    await page.mouse.move(pointer.x + 30, pointer.y + 5);
    await expect(allow).toBeEnabled();
    // The deliberate keyboard path still approves: focus Allow, then press Enter.
    await allow.focus();
    await page.keyboard.press("Enter");
    await expect.poll(() => decisions).toEqual(["approve"]);
  });

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

  test("allows a press review with a later tap", async ({ page }) => {
    // A connected live stream, so no reconnection notice takes the phone's height.
    await connectLiveStream(page);
    await page.goto("/?configured-model=1&views=1&press-edge=1");
    await page.keyboard.press("Escape");
    const press = page.getByRole("button", { name: "Probe press" });
    await press.scrollIntoViewIfNeeded();
    const box = await press.boundingBox();
    if (box === null) throw new Error("The control has no position");
    const approvals: string[] = [];
    page.on("request", (sent) => {
      if (!sent.url().endsWith("/commands")) return;
      const kind = (sent.postDataJSON() as { kind?: string }).kind ?? "";
      if (kind === "approve") approvals.push(kind);
    });
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
    const allow = page.getByRole("button", { name: /^Allow Once/u });
    await expect(allow).toBeDisabled();
    // Repeated taps where the control was approve nothing.
    for (let tap = 0; tap < 8; tap += 1) {
      await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
      // eslint-disable-next-line sonarjs/no-fixed-wait-in-tests
      await page.waitForTimeout(250);
    }
    await expect(allow).toBeDisabled();
    // The review arms only after its settle interval, so this test waits for time itself.
    // eslint-disable-next-line sonarjs/no-fixed-wait-in-tests
    await page.waitForTimeout(700);
    expect(approvals).toEqual([]);
    const target = await allow.boundingBox();
    if (target === null) throw new Error("The review has no Allow control");
    await page.touchscreen.tap(
      target.x + target.width / 2,
      target.y + target.height / 2,
    );
    await expect.poll(() => approvals.length).toBe(1);
  });
});

const syntheticSessionEnd = {
  endsAt: "2026-11-20T00:00:00Z",
  noticeAt: "2026-11-19T23:45:00Z",
  finalNoticeAt: "2026-11-19T23:55:00Z",
};

/** Answer the live session stream with the replayed projection, so it counts as connected. */
const connectLiveStream = async (page: Page): Promise<void> => {
  const replayed = page.waitForResponse(
    (response) =>
      response.url().includes("/sessions/session-test/events") &&
      response.request().method() === "GET",
  );
  await page.routeWebSocket(/\/sessions\/[^/]+\/events/u, async (socket) => {
    socket.send(await (await replayed).text());
  });
};

test.describe("with a session end set by the platform", () => {
  test.use({ locale: "en-US", timezoneId: "UTC" });

  for (const [name, colorScheme, width, height] of [
    ["light mode", "light", 1440, 1000],
    ["a phone in dark mode", "dark", 390, 844],
  ] as const)
    test(`shows the session end and again near it in ${name}`, async ({
      page,
    }) => {
      await page.clock.install({ time: new Date("2026-11-19T23:47:30Z") });
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width, height });
      await connectLiveStream(page);
      await page.goto("/?configured-model=1&session-end=1");
      await page.keyboard.press("Escape");
      const notice = page
        .getByRole("status")
        .filter({ hasText: /Session Ends at 12:00\sAM/u });
      // The minutes left change outside the live region, so it is not read again each minute.
      await expect(notice).not.toContainText("minutes left");
      await expect(notice.locator("..")).toContainText("13 minutes left");
      await expect(page.getByText("Live Updates Unavailable")).toHaveCount(0);
      await expect(page.locator("body")).toHaveJSProperty("scrollWidth", width);
      await expectNoAccessibilityViolations(page);

      const background = (locator: Locator): Promise<string> =>
        locator.evaluate(
          (element) => getComputedStyle(element).backgroundColor,
        );
      const token = (name: string): Promise<string> =>
        page.evaluate((property) => {
          const probe = document.createElement("div");
          probe.style.background = `var(${property})`;
          document.body.append(probe);
          const color = getComputedStyle(probe).backgroundColor;
          probe.remove();
          return color;
        }, name);
      expect(await background(notice.locator(".."))).toBe(
        await token("--color-warning-surface"),
      );
      // The notice stays above every workspace tab.
      await page.getByRole("tab", { name: "Files" }).click();
      await expect(page.getByRole("tab", { name: "Files" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      await expect(notice).toBeVisible();

      await page.clock.fastForward("08:00");
      const final = page
        .getByRole("alert")
        .filter({ hasText: /Session Ends at 12:00\sAM/u });
      await expect(final).toBeVisible();
      await expect(notice).toHaveCount(0);
      await expect(final.locator("..")).toContainText("5 minutes left");
      expect(await background(final.locator(".."))).toBe(
        await token("--color-destructive-surface"),
      );
      await expectNoAccessibilityViolations(page);
    });
});

for (const [name, colorScheme, width, height] of [
  ["light mode", "light", 1440, 1000],
  ["dark mode", "dark", 1440, 1000],
  ["a phone in light mode", "light", 390, 844],
  ["a phone in dark mode", "dark", 390, 844],
] as const)
  test(`renders every view component accessibly in ${name}`, async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height });
    await page.goto("/?configured-model=1&views=1");
    await page.keyboard.press("Escape");
    const views = page.getByRole("region", { name: "Views" });
    await expect(
      views.getByText("Cohort summary", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("body")).toHaveJSProperty("scrollWidth", width);
    await expectNoAccessibilityViolations(page);
  });

const expectNoAccessibilityViolations = async (page: Page): Promise<void> => {
  await settle(page);
  const results = await new AccessibilityScanner({ page }).analyze();
  expect(results.violations).toEqual([]);
};

const viewOrder = (name: string): number =>
  name.startsWith("agent-") ? 0
  : name.startsWith("service-") ? 1
  : 2;

const installGatewayRoutes = async (page: Page): Promise<void> => {
  let projectInitialized: boolean | null = null;
  let sessionEvents = syntheticEvents();
  let sessionProjection = syntheticProjection();
  const outsideOperation = syntheticOutsideOperation();
  const outsideProjection = syntheticProjection({
    actions: [outsideOperation],
    pendingApproval: {
      groupId: "action-set-session-test",
      actions: [outsideOperation],
      decision: null,
      decisionScope: "all",
    },
  });
  const platformJob = syntheticPlatformJob();
  const platformJobProjection = syntheticProjection({
    actions: [platformJob],
    pendingApproval: {
      groupId: "action-set-session-test",
      actions: [platformJob],
      decision: null,
      decisionScope: "all",
    },
  });
  const views = Object.entries(acceptedViewRecords)
    // Agent and service views first, as an agent presents them during a session.
    .sort(([left], [right]) => viewOrder(left) - viewOrder(right))
    .map(([name, record], index) => ({
      ...projectedView(record, `event-view-${name}`),
      sequence: 20 + index,
    }));
  const pressedOperation = syntheticOutsideOperation();
  if (pressedOperation.details.kind === "outside-operation") {
    pressedOperation.details.press = {
      actorId: "Synthetic Researcher",
      controlId: "submit",
      operation: "allocation.increase",
      origin: "agent",
      viewEventId: "event-view-agent-request-form",
    };
  }
  // A control in the last column of a row, placed last, so it sits at the lower edge.
  const edgeView = {
    ...projectedView(
      {
        schema_version: "heartwood.view.v1",
        origin: { kind: "agent" },
        message: {
          version: "1.0",
          createSurface: {
            surfaceId: "edge",
            catalogId: "heartwood.view-catalog.v1",
            components: [
              {
                id: "root",
                component: "Row",
                children: ["first", "second", "third", "submit"],
              },
              { id: "first", component: "Text", text: "Column one" },
              { id: "second", component: "Text", text: "Column two" },
              { id: "third", component: "Text", text: "Column three" },
              {
                id: "submit",
                component: "Control",
                label: "Probe press",
                request: {
                  kind: "platform-request",
                  operation: "allocation.increase",
                },
              },
            ],
            dataModel: {},
          },
        },
      },
      "event-view-edge",
    ),
    sequence: 99,
  };
  let viewsProjection = syntheticProjection({
    actions: [],
    pendingApproval: null,
    views,
  });
  const projectedViews = () => {
    const params = new URL(page.url()).searchParams;
    if (params.has("press-edge"))
      return {
        ...viewsProjection,
        views: [...viewsProjection.views, edgeView],
      };
    if (
      params.has("capture-control") &&
      viewsProjection.pendingApproval === null
    ) {
      const idle = emptyProjection();
      return {
        ...viewsProjection,
        lifecycle: idle.lifecycle,
        researcherStatus: idle.researcherStatus,
        availableCommands: idle.availableCommands,
      };
    }
    return viewsProjection;
  };
  let sessions: SessionSummary[] = [
    summary("session-test", "Synthetic cohort analysis", 7),
  ];
  let modelSettings = {
    schema_version: "heartwood.model-settings.v1",
    active_profile: null as string | null,
    model_source: "heartwood",
    profiles: [] as Array<Record<string, unknown>>,
    credential_store: {
      backends: ["process"],
      default_backend: "process",
      persistence_available: false,
      persistence_description: "Credentials remain in this server process.",
    },
    credential_bindings: [] as Array<Record<string, unknown>>,
    credential_isolation: credentialIsolation(),
    connections: [
      {
        connection_id: "heartwood",
        label: "Run with Heartwood",
        protocol: "openai-compatible",
        model_prefix: "openai/",
        source: "built-in",
        credential_kind: "none",
        policy_endpoint: "http://127.0.0.1:8765/v1/chat/completions",
        catalog_endpoint: "http://127.0.0.1:8765/v1/models",
        base_url: "http://127.0.0.1:8765/v1",
        api_key_env: null,
        api_key_file: null,
        api_version: null,
        aws_region_name: null,
        aws_profile_name: null,
        description:
          "Models served by the runtime Heartwood manages for this project",
        static_models: [],
        subscription_vendor: null,
        group: "heartwood-managed",
        group_label: "Run with Heartwood",
        accepts_token: false,
        supports_login: false,
        auth_type: "api_key",
        credential_status: "configured",
      },
      {
        connection_id: "openai",
        label: "OpenAI",
        protocol: "openai",
        model_prefix: "openai/",
        source: "built-in",
        credential_kind: "environment",
        policy_endpoint: "https://api.openai.com/v1/chat/completions",
        catalog_endpoint: "https://api.openai.com/v1/models",
        base_url: null,
        api_key_env: "OPENAI_API_KEY",
        api_key_file: null,
        api_version: null,
        aws_region_name: null,
        aws_profile_name: null,
        description: "Models available to the supplied OpenAI credential",
        static_models: [],
        subscription_vendor: null,
        group: "hosted-provider",
        group_label: "Hosted providers",
        accepts_token: true,
        supports_login: false,
        auth_type: "api_key",
        credential_status: "missing",
      },
    ],
    presets: [
      {
        preset_id: "heartwood-managed",
        label: "Heartwood-managed model",
        model_prefix: "openai/",
        credential_kind: "none",
        api_key_env: null,
        base_url: "http://127.0.0.1:8765/v1",
        policy_endpoint: "http://127.0.0.1:8765/v1/chat/completions",
        description: "Heartwood-managed model",
      },
    ],
    source_options: [
      {
        source_id: "heartwood",
        connection_id: "heartwood",
        label: "Run with Heartwood",
        description: "Use a model service running with this project.",
        selected: true,
      },
      {
        source_id: "openai",
        connection_id: "openai",
        label: "OpenAI",
        description: "Use the models available to an OpenAI API key.",
        selected: false,
      },
      {
        source_id: "anthropic",
        connection_id: "anthropic",
        label: "Anthropic",
        description: "Use the models available to an Anthropic API key.",
        selected: false,
      },
      {
        source_id: "stanford-ai-api-gateway",
        connection_id: "stanford-ai-api-gateway",
        label: "Stanford AI API Gateway",
        description:
          "Use models authorized through Stanford's managed gateway.",
        selected: false,
      },
    ],
  };

  const currentCapabilities = (): PlatformCapabilities => {
    const hosted = new URL(page.url()).searchParams.has("hosted-capture");
    return genericCapabilities(
      hosted ?
        {
          platform_id: "heartwood-reference-platform",
          display_name: "Kubernetes reference platform",
          browser_route: "direct",
          ingress_modes: ["trusted-proxy"],
          default_ingress_mode: "trusted-proxy",
          persistent_storage: "Project workspace volume",
          credential_backends: ["process"],
        }
      : {
          persistent_storage: "Current project directory",
          credential_backends: ["process", "keyring"],
        },
    );
  };
  const ensureConfiguredModelFromPage = (): void => {
    if (
      modelSettings.active_profile !== null ||
      !new URL(page.url()).searchParams.has("configured-model")
    ) {
      return;
    }
    modelSettings = {
      ...modelSettings,
      active_profile: "heartwood",
      profiles: [
        {
          profile_id: "heartwood",
          model: "openai/synthetic-coder",
          policy_endpoint: "http://127.0.0.1:8765/v1/chat/completions",
          capability_tier: "supervised",
          base_url: "http://127.0.0.1:8765/v1",
          credential_kind: "none",
          auth_type: "api_key",
          subscription_vendor: null,
          api_key_env: null,
          api_key_file: null,
          api_version: null,
          aws_region_name: null,
          aws_profile_name: null,
          description: "Heartwood-managed synthetic coder",
          credential_status: "configured",
        },
      ],
    };
  };
  const isProjectInitialized = (): boolean => {
    projectInitialized ??= !new URL(page.url()).searchParams.has("new-project");
    return projectInitialized;
  };
  const startupPlan = (): StartupPlan => {
    ensureConfiguredModelFromPage();
    const initialized = isProjectInitialized();
    const ready = modelSettings.active_profile !== null;
    const phase =
      !initialized ? "project-review"
      : ready ? "ready"
      : "connection-required";
    return {
      phase,
      interface: "web",
      platform_id: currentCapabilities().platform_id,
      project_root: "/workspace/synthetic-analysis",
      state_root: "/workspace/synthetic-analysis/.heartwood",
      summary:
        phase === "project-review" ?
          "Review this project before Heartwood creates private project state."
        : phase === "ready" ? "Heartwood is ready in the web interface."
        : "Choose where the model runs.",
      next_action:
        phase === "project-review" ?
          "Confirm the project and choose a model connection."
        : phase === "ready" ? "Start or resume a session."
        : "Select a model connection in setup.",
      access_url: "http://127.0.0.1:4173/",
      requires_compute: false,
      requires_confirmation: false,
      interface_supported: true,
      readiness: {
        state: ready ? "ready" : "setup-required",
        platform_id: currentCapabilities().platform_id,
        project_root: "/workspace/synthetic-analysis",
        state_root: "/workspace/synthetic-analysis/.heartwood",
        evidence: [],
        checks: [
          {
            check_id: "project-state",
            status: initialized ? "pass" : "warning",
            summary:
              initialized ?
                "Project state is ready"
              : "Confirm this project before Heartwood creates private state",
          },
          {
            check_id: "model",
            status: ready ? "pass" : "warning",
            summary: ready ? "Active model: local" : "No active model selected",
          },
        ],
        policy: {
          source: "platform",
          manifest: null,
          manifest_sha256: null,
          policy_id: currentCapabilities().platform_id + "-default",
          platform_id: currentCapabilities().platform_id,
          deny_egress_by_default: true,
          action_review_modes: ["review-all", "review-changes"],
          model_endpoints: [],
          model_catalog_endpoints: [],
          capability_tiers: ["supervised"],
          credential_references: [],
          credential_backends: ["process"],
          checkpoint_signer_profiles: null,
          data_destinations: null,
          aggregate_count_floor: 20,
          isolated_worker: "not-configured",
          checkpoint_evidence: "not-configured",
          change_refused: null,
        },
      },
      capabilities: currentCapabilities(),
    };
  };

  await page.route("**/project/capabilities", (route) =>
    json(route, currentCapabilities()),
  );
  await page.route("**/project/startup**", (route) =>
    json(route, startupPlan()),
  );
  await page.route("**/project/initialize", async (route) => {
    projectInitialized = true;
    await json(route, startupPlan());
  });

  await page.route("**/project/readiness", (route) =>
    json(route, startupPlan().readiness),
  );

  await page.route("**/research/workflows", (route) =>
    json(route, { workflows: [] } satisfies WorkflowCatalog),
  );
  await page.route("**/research/experiments", (route) =>
    json(route, {
      schema_version: "heartwood.experiment-collection.v1",
      retention: "project-local",
      runs: [],
    } satisfies ExperimentCollection),
  );

  await page.route("**/sessions", async (route) => {
    if (route.request().method() === "POST") {
      const created = summary("session-created", "Untitled session", 0);
      sessions = [created, ...sessions];
      await json(route, created, 201);
      return;
    }
    await json(route, { sessions });
  });

  await page.route("**/sessions/**", async (route) => {
    const request = route.request();
    const parts = new URL(request.url()).pathname.split("/").filter(Boolean);
    const sessionsIndex = parts.lastIndexOf("sessions");
    const sessionId = decodeURIComponent(parts[sessionsIndex + 1] ?? "");
    const resource = parts[sessionsIndex + 2];
    if (sessionId === "default" && request.method() === "POST") {
      const current =
        sessions.find((session) => session.session_id === "session-main") ??
        summary("session-main", "Main session", 0);
      sessions = [
        current,
        ...sessions.filter((session) => session !== current),
      ];
      await json(route, current);
      return;
    }
    if (resource === "events") {
      await json(route, {
        events: sessionId === "session-test" ? sessionEvents : [],
        projection:
          sessionId !== "session-test" ? emptyProjection(sessionId)
          : new URL(page.url()).searchParams.has("outside-review") ?
            outsideProjection
          : new URL(page.url()).searchParams.has("platform-job") ?
            platformJobProjection
          : new URL(page.url()).searchParams.has("views") ? projectedViews()
          : new URL(page.url()).searchParams.has("effort-preview") ?
            syntheticProjection({
              pendingApproval: null,
              actions: [],
              lifecycle: emptyProjection().lifecycle,
              researcherStatus: emptyProjection().researcherStatus,
              availableCommands: emptyProjection().availableCommands,
            })
          : new URL(page.url()).searchParams.has("session-end") ?
            { ...sessionProjection, sessionEnd: syntheticSessionEnd }
          : sessionProjection,
      });
      return;
    }
    if (resource === "workspace") {
      const workspaceResource = parts[sessionsIndex + 3];
      const limits = {
        max_change_entries: 200,
        max_diff_bytes: 262_144,
        max_file_bytes: 262_144,
        max_file_lines: 4_000,
        max_tree_depth: 8,
        max_tree_entries: 1_000,
      };
      if (workspaceResource === "tree") {
        await json(route, {
          schema_version: "heartwood.workspace-tree.v1",
          path: ".",
          status: "available",
          entries: [
            {
              path: "analysis.py",
              name: "analysis.py",
              kind: "file",
              depth: 1,
              size_bytes: 17,
            },
          ],
          truncated: false,
          limits,
        });
        return;
      }
      if (workspaceResource === "file") {
        await json(route, {
          schema_version: "heartwood.workspace-file.v1",
          path: "analysis.py",
          status: "available",
          content: "cohort_size = 42\n",
          size_bytes: 17,
          bytes_read: 17,
          line_count: 1,
          truncated: false,
          message: null,
        });
        return;
      }
      if (workspaceResource === "changes") {
        await json(route, {
          schema_version: "heartwood.workspace-changes.v1",
          status: "available",
          source: "git",
          changes: [
            {
              path: "analysis.py",
              status: "modified",
              source: "git",
              action_ids: [],
            },
          ],
          truncated: false,
          message: null,
          limits,
        });
        return;
      }
      if (workspaceResource === "diff") {
        await json(route, {
          schema_version: "heartwood.workspace-diff.v1",
          path: "analysis.py",
          status: "available",
          source: "git",
          original: "cohort_size = 20\n",
          modified: "cohort_size = 42\n",
          truncated: false,
          message: null,
        });
        return;
      }
    }
    if (resource === "commands") {
      const payload = request.postDataJSON() as {
        command_id?: string;
        kind?: string;
        payload?: { prompt?: string; values?: Record<string, unknown> };
      };
      if (payload.kind === "chat") {
        await new Promise((resolve) => setTimeout(resolve, 1_500));
      }
      if (payload.kind === "control.press") {
        // The gateway opens one outside operation review of the pressed request.
        if (
          new URL(page.url()).searchParams.has("capture-control") &&
          pressedOperation.details.kind === "outside-operation"
        ) {
          const values = payload.payload?.values ?? {};
          const change = {
            hours: Number(values["/request/hours"]),
            kind: "allocation.increase",
            notify: values["/request/notify"] === true,
            partitions: ["gpu"],
            unit: "gpu-hours",
          };
          const canonical = JSON.stringify({ change });
          pressedOperation.summary = `Request ${change.hours} GPU hours`;
          pressedOperation.toolName = "submit_request";
          pressedOperation.arguments = { change };
          pressedOperation.details.serviceId = "control-service";
          pressedOperation.details.destination = "Project allocation requests";
          pressedOperation.details.inputs = [];
          pressedOperation.details.expiresAt = "2026-12-14T12:05:00Z";
          pressedOperation.details.request = {
            preview: JSON.stringify({ change }, null, 2),
            truncated: false,
            sizeBytes: Buffer.byteLength(canonical),
            sha256: createHash("sha256").update(canonical).digest("hex"),
          };
        }
        viewsProjection = {
          ...viewsProjection,
          eventCount: viewsProjection.eventCount + 1,
          revision: viewsProjection.revision + 1,
          actions: [pressedOperation],
          pendingApproval: {
            groupId: "action-set-press",
            actions: [pressedOperation],
            decision: null,
            decisionScope: "all",
          },
        };
        await json(route, { events: [], projection: projectedViews() });
        return;
      }
      const resolvesApproval =
        sessionId === "session-test" &&
        (payload.kind === "approve" || payload.kind === "deny");
      const nextEvents =
        resolvesApproval ?
          [
            event(sessionEvents.length, "confirmation.resolved", {
              decision: payload.kind === "approve" ? "approved" : "denied",
              tool_call_id: "session-test-toolcall-0",
            }),
          ]
        : [];
      sessionEvents = [...sessionEvents, ...nextEvents];
      if (resolvesApproval) {
        const approved = payload.kind === "approve";
        sessionProjection = {
          ...sessionProjection,
          eventCount: sessionEvents.length,
          revision:
            sessionEvents.at(-1)?.sequence ?? sessionProjection.revision,
          pendingApproval: null,
          lifecycle: {
            status: "idle",
            canPause: false,
            canResume: false,
            canSteer: true,
          },
          researcherStatus:
            approved ?
              sessionProjection.researcherStatus
            : {
                code: "denied",
                label: "Action Set Rejected",
                detail:
                  "The proposed actions were not run. Heartwood is ready for revised guidance.",
                tone: "attention",
                recoverable: true,
              },
          actions: sessionProjection.actions.map((action) => ({
            ...action,
            state: approved ? ("approved" as const) : ("rejected" as const),
            decision: approved ? ("approved" as const) : ("rejected" as const),
            updatedSequence:
              sessionEvents.at(-1)?.sequence ?? action.updatedSequence,
          })),
          availableCommands: ["chat"],
        };
      } else if (
        sessionId === "session-test" &&
        payload.kind === "chat" &&
        payload.payload?.prompt
      ) {
        sessionProjection = {
          ...sessionProjection,
          eventCount: sessionProjection.eventCount + 1,
          revision: sessionProjection.revision + 1,
          conversation: [
            ...sessionProjection.conversation,
            {
              id: `local-${payload.command_id ?? "chat"}`,
              sequence: sessionProjection.revision + 1,
              role: "user",
              label: "You",
              content: payload.payload.prompt,
              detail: null,
              technicalDetail: null,
            },
          ],
        };
      }
      await json(route, { events: nextEvents, projection: sessionProjection });
      return;
    }
    if (resource === "audit-export") {
      await json(route, {
        filename: `${sessionId}-audit.jsonl`,
        content: '{"kind":"audit.export.recorded"}\n',
      });
      return;
    }
    const current = sessions.find(
      (session) => session.session_id === sessionId,
    );
    if (request.method() === "PATCH" && current) {
      const payload = request.postDataJSON() as { title: string };
      const renamed = { ...current, title: payload.title };
      sessions = sessions.map((session) =>
        session.session_id === sessionId ? renamed : session,
      );
      await json(route, renamed);
      return;
    }
    await json(route, current ?? summary(sessionId, sessionId, 0));
  });

  await page.route("**/settings/models/artifacts", (route) =>
    json(route, {
      schema_version: "heartwood.local-model-catalog.v2",
      snapshot_schema_version: "heartwood.model-snapshot-catalog.v3",
      artifacts: [],
      snapshots: [],
      models: [],
      downloads: [],
      transfers: [],
      gpu_environment: {
        platform_id: "generic",
        capacities: [],
      },
    }),
  );
  await page.route("**/settings/models/source", async (route) => {
    const payload = route.request().postDataJSON() as { source_id: string };
    const sourceChanged = modelSettings.model_source !== payload.source_id;
    modelSettings = {
      ...modelSettings,
      active_profile: sourceChanged ? null : modelSettings.active_profile,
      model_source: payload.source_id,
      source_options: modelSettings.source_options.map((source) => ({
        ...source,
        selected: source.source_id === payload.source_id,
      })),
    };
    await json(route, modelSettings);
  });
  await page.route("**/settings/models/repository", (route) =>
    json(route, {
      model: {
        model_id: "hf-research-model-123456789abc",
        label: "Research Model Q4_K_M",
        purpose: "User-selected Hugging Face model.",
        runtime: "llama-cpp",
        source_repository: "example/research-model-gguf",
        source_revision: "1".repeat(40),
        source_path: "research-model-q4_k_m.gguf",
        size_bytes: 4 * 1024 * 1024 * 1024,
        minimum_free_bytes: 4 * 1024 * 1024 * 1024,
        license_id: "Apache-2.0",
        license_posture: "Source model card reports apache-2.0.",
        catalog_source: "user-selected",
        context_window: 32_768,
        maximum_context_window: 32_768,
        precision: "GGUF Q4_K_M",
        tier: "standard",
        qualification: "qualified",
        minimum_gpu_count: 0,
        minimum_gpu_memory_bytes: 0,
        recommended_ram_bytes: 16 * 1024 * 1024 * 1024,
        recommended_disk_bytes: 8 * 1024 * 1024 * 1024,
        tool_call_parser: null,
        reasoning_parser: null,
        tensor_parallel_size: 1,
        startup_seconds_min: 5,
        startup_seconds_max: 30,
        download_policy: null,
        allow_patterns: [],
        ignore_patterns: [],
        validated_platforms: ["ci"],
        qualification_test: "synthetic-browser-e2e-v1",
        artifact_sha256: "a".repeat(64),
        minimum_resource_envelope:
          "Estimated minimum: 4 CPU cores and 12 GB RAM.",
        recommended_resource_envelope:
          "Recommended: 8 CPU cores and 16 GB RAM.",
        active: false,
        available: true,
        selected: false,
        availability_reason: "Available on this deployment",
      },
      selection_reason:
        "Selected a balanced single-file GGUF variant for the CPU runtime.",
    }),
  );
  await page.route("**/settings/models/catalog", (route) => {
    const payload = route.request().postDataJSON() as {
      connection_id: string;
    };
    const connection = modelSettings.connections.find(
      (candidate) => candidate.connection_id === payload.connection_id,
    );
    return json(route, {
      schema_version: "heartwood.model-catalog.v1",
      connection,
      models: [
        {
          model_id: "research-coder",
          display_name: "Research Coder",
          execution_model: "openai/research-coder",
          availability: "available",
          reason: "Verified by the pinned OpenHands SDK",
          context_window: 32_768,
          supports_tools: true,
        },
      ],
      refreshed_at: 1_783_683_200,
    });
  });
  await page.route("**/settings/models/connect", async (route) => {
    const payload = route.request().postDataJSON() as {
      connection_id: string;
      model_id: string;
    };
    const connection = modelSettings.connections.find(
      (candidate) => candidate.connection_id === payload.connection_id,
    );
    if (!connection)
      throw new Error("synthetic model connection is unavailable");
    const profile = {
      profile_id: payload.connection_id,
      model: `openai/${payload.model_id}`,
      policy_endpoint: connection.policy_endpoint,
      capability_tier: "supervised",
      base_url: connection.base_url,
      credential_kind: connection.credential_kind,
      auth_type: connection.auth_type,
      subscription_vendor: connection.subscription_vendor,
      api_key_env: connection.api_key_env,
      api_key_file: null,
      api_version: null,
      aws_region_name: null,
      aws_profile_name: null,
      description: `${connection.label}: Research Coder`,
      credential_status: "configured",
    };
    modelSettings = {
      ...modelSettings,
      active_profile: payload.connection_id,
      model_source: payload.connection_id,
      profiles: [profile],
    };
    await json(route, modelSettings);
  });
  await page.route("**/settings/models/validation**", (route) =>
    json(route, {
      profile: modelSettings.profiles[0],
      credential_status: "configured",
      credential_isolation: credentialIsolation(),
      action_review_mode: "review-all",
      policy_decision: {
        decision: "allow",
        endpoint: "https://api.openai.com/v1/chat/completions",
        reason: "Configured route allowed",
      },
    }),
  );
  await page.route("**/settings/actions", (route) =>
    json(route, {
      schema_version: "heartwood.action-settings.v1",
      review_mode: "review-all",
      default_mode: "review-all",
      scope: "launch",
      scope_description:
        "Shared by every Heartwood interface in this project and applied to future action sets.",
      presentation: {
        risk_labels: {
          high: "High Risk",
          low: "Low Risk",
          medium: "Medium Risk",
          unknown: "Not Classified",
        },
        state_labels: {
          approved: "Approved",
          "awaiting-review": "Awaiting Review",
          failed: "Failed",
          "outcome-unknown": "Outcome Unknown",
          proposed: "Proposed",
          rejected: "Rejected",
          running: "Running",
          succeeded: "Succeeded",
        },
        tool_labels: {
          file_editor: "File Change",
          terminal: "Terminal Command",
        },
        other_tool_label_template: "{tool_name} Action",
        unknown_risk_label: "Not Classified",
        unknown_tool_label: "Tool Action",
      },
      change_allowed: true,
      change_blocked_reason: null,
      modes: [
        {
          mode: "review-all",
          label: "Review Every Action",
          description: "You decide on every action before it runs.",
          automatic: [],
          allowed: true,
          unavailable_reason: null,
        },
        {
          mode: "review-changes",
          label: "Review Changes",
          description:
            "Heartwood allows viewing project files and plan updates. You decide on every command, file change, and anything else.",
          automatic: ["read.file-view", "plan.task-tracker"],
          allowed: true,
          unavailable_reason: null,
        },
      ],
    }),
  );
  const effortState = (sessionLevel: "high" | null): ReasoningEffortState => ({
    selected: sessionLevel ?? "low",
    source: sessionLevel ? "session" : "profile",
    profile_level: "low",
    session_level: sessionLevel,
    supported: ["low", "high"],
    openhands_default: "high",
    openhands_default_known: true,
    label: sessionLevel ? "high (this session)" : "low (model profile)",
    summary:
      sessionLevel ?
        "Sends high, from this session. Supported: low, high."
      : "Sends low, from the model profile. Supported: low, high.",
  });
  await page.route("**/settings/models", (route) => {
    ensureConfiguredModelFromPage();
    return json(
      route,
      new URL(page.url()).searchParams.has("effort-preview") ?
        {
          ...modelSettings,
          reasoning_effort: effortState(null),
          profiles: modelSettings.profiles.map((profile) => ({
            ...profile,
            reasoning_effort: "low",
            reasoning_efforts: ["low", "high"],
          })),
        }
      : modelSettings,
    );
  });
  await page.route("**/sessions/*/reasoning-effort", (route) =>
    new URL(page.url()).searchParams.has("effort-preview") ?
      json(route, effortState("high"))
    : route.fallback(),
  );
  await page.route("**/settings/skills", (route) =>
    json(route, {
      skills: [
        {
          name: "omop-cohort-summary",
          skill_id: "heartwood.research.omop-cohort-summary",
          version: "1.0.0",
          description: "Target-condition cohort and aggregate quality checks",
          source: "bundled",
          source_id: "heartwood",
          review: "repository-reviewed",
          status: "active",
          approval_summary: "Reads localized synthetic OMOP tables.",
          declared_tools: ["read-synthetic-tables", "write-aggregate-json"],
          requires_network: false,
          phi_risk: "reads-phi",
          data_access_summary: "Reads potentially identifiable row-level data",
          dataset_types: ["omop-cdm"],
          controlled_data_ready: false,
          tree_sha256: "a".repeat(64),
          source_revision: null,
          archive_size: null,
          revocation_reason: null,
          compatibility_reason: null,
          unexpected_content: [],
          installable: false,
        },
        {
          name: "baseline-model",
          skill_id: "heartwood.research.baseline-model",
          version: "1.0.0",
          description: "Training-only age baseline with aggregate diagnostics",
          source: "bundled",
          source_id: "heartwood",
          review: "repository-reviewed",
          status: "active",
          approval_summary:
            "Reads synthetic tables and writes model diagnostics.",
          declared_tools: ["read-synthetic-tables", "write-aggregate-json"],
          requires_network: false,
          phi_risk: "reads-phi",
          data_access_summary: "Reads potentially identifiable row-level data",
          dataset_types: ["omop-cdm"],
          controlled_data_ready: false,
          tree_sha256: "b".repeat(64),
          source_revision: null,
          archive_size: null,
          revocation_reason: null,
          compatibility_reason: null,
          unexpected_content: [],
          installable: false,
        },
        {
          name: "aggregate-export",
          skill_id: "heartwood.research.aggregate-export",
          version: "1.0.0",
          description: "Aggregate export Skill",
          source: "bundled",
          source_id: "heartwood",
          review: "repository-reviewed",
          status: "active",
          approval_summary: "Writes reviewed aggregate output.",
          declared_tools: ["write-aggregate-json"],
          requires_network: false,
          phi_risk: "none",
          data_access_summary: "No row-level PHI access declared",
          dataset_types: ["omop-cdm"],
          controlled_data_ready: false,
          tree_sha256: "c".repeat(64),
          source_revision: null,
          archive_size: null,
          revocation_reason: null,
          compatibility_reason: null,
          unexpected_content: [],
          installable: false,
        },
      ],
    }),
  );
  await page.route("**/settings/mcp-servers", (route) =>
    json(route, {
      availability: "available",
      unavailable_reason: null,
      unavailable_code: null,
      destinations: [
        {
          service_id: "synthetic-catalog",
          origin: "https://catalog.example.org",
          tools: ["find_records"],
          max_result_bytes: 16384,
          credential_binding: "HEARTWOOD_MCP_TOKEN_SYNTHETIC_CATALOG",
          private_address: false,
        },
      ],
      credential_store: {
        backends: ["process"],
        default_backend: "process",
        persistence_available: false,
        persistence_description: "Credentials remain in this server process.",
      },
      servers: [
        {
          server_id: "catalog",
          label: "Synthetic catalog",
          url: "https://catalog.example.org/mcp",
          origin: "https://catalog.example.org",
          service_id: "synthetic-catalog",
          destination: "allowed",
          enabled: true,
          authentication: {
            status: "valid",
            expires_at: "2026-12-01T00:00:00Z",
          },
          tools: [
            {
              name: "find_records",
              worker_tool: "catalog__find_records_aaaaaaaa",
              description: "Find synthetic records.",
              sha256: "a".repeat(64),
              parameters: "{}",
              definition: '{"name":"find_records"}',
              annotations: {
                read_only: true,
                destructive: false,
                idempotent: true,
                open_world: false,
              },
              status: "ready",
            },
          ],
          enabled_tools: ["catalog__find_records_aaaaaaaa"],
        },
      ],
    }),
  );
  await page.route("**/settings/identity", (route) =>
    json(route, { display_name: "Synthetic Researcher" }),
  );
  await page.route("**/settings/specialists", (route) =>
    json(route, {
      specialists: [
        {
          specialist_id: "research-planner",
          label: "Research Planner",
          description: "Develops a concise, sequential analysis plan.",
          presentation_summary:
            "Advisory · Uses the active model · Up to 12 steps",
          capability: "advisory",
          availability: "available",
          unavailable_reason: null,
          model_route: "inherit",
          tools: [],
          skills: [],
          permission_mode: "always_confirm",
          max_iterations: 12,
          max_budget_usd: 1,
        },
        {
          specialist_id: "analysis-implementer",
          label: "Analysis Implementer",
          description: "Implements bounded research-analysis changes.",
          presentation_summary:
            "Project actions · Uses the active model · Up to 40 steps",
          capability: "project-actions",
          availability: "unavailable",
          unavailable_reason:
            "Tool-enabled specialists require restart-safe child review.",
          model_route: "inherit",
          tools: ["terminal", "heartwood_project_file_editor"],
          skills: ["omop-cohort-summary"],
          permission_mode: "always_confirm",
          max_iterations: 40,
          max_budget_usd: 2,
        },
      ],
    }),
  );
};

const json = async (
  route: Route,
  body: unknown,
  status = 200,
): Promise<void> => {
  await route.fulfill({
    body: JSON.stringify(body),
    contentType: "application/json",
    status,
  });
};

const summary = (
  sessionId: string,
  title: string,
  eventCount: number,
): SessionSummary => ({
  session_id: sessionId,
  title,
  status: eventCount === 0 ? "empty" : "waiting",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  event_count: eventCount,
});

if (documentationScreenshotDirectory) {
  test.describe("browser documentation @documentation-screenshot", () => {
    test.use({ locale: "en-US", timezoneId: "UTC" });

    for (const theme of documentationThemes) {
      test(`agent view and control review ${theme}`, async ({ page }) => {
        await prepareDocumentationScreenshot(page, theme);
        await connectLiveStream(page);
        await page.goto(
          "/?configured-model=1&views=1&capture-control=1&hosted-capture=1",
        );
        await page.keyboard.press("Escape");
        await expect(
          page.getByText("Kubernetes reference platform", { exact: true }),
        ).toBeVisible();
        const views = page.getByRole("region", { name: "Views" });
        const request = views.getByRole("article", {
          name: /Request more GPU hours/,
        });
        await expect(request).toBeVisible();
        await expect(page.getByText("Live Updates Unavailable")).toHaveCount(0);
        await request.getByLabel("Additional hours").fill("20");
        const notify = request.getByRole("checkbox", {
          name: "Notify me when decided",
        });
        await notify.check();
        await notify.blur();
        await request.evaluate((element) =>
          element.scrollIntoView({ block: "center" }),
        );
        const press = request.getByRole("button", { name: "Review request" });
        await expect(page.getByText("Ready", { exact: true })).toBeVisible();
        await expect(press).toBeInViewport();
        await expectNoAccessibilityViolations(page);
        await captureDocumentationScreenshot(page, "browser-agent-view", theme);

        const posted = page.waitForRequest(
          (sent) =>
            sent.url().endsWith("/commands") &&
            (sent.postDataJSON() as { kind?: string }).kind === "control.press",
        );
        await press.click();
        const command = (await posted).postDataJSON() as { payload: unknown };
        expect(command.payload).toEqual({
          view_event_id: "event-view-agent-request-form",
          control_id: "submit",
          scope: "",
          values: {
            "/request/hours": "20",
            "/request/partitions": ["gpu"],
            "/request/notify": true,
          },
        });
        const review = page.getByRole("region", {
          name: "Review outside operation",
        });
        await expect(
          review.getByText("Control submit in an agent view"),
        ).toBeVisible();
        const allow = review.getByRole("button", { name: /^Allow Once/u });
        await expect(allow).toBeInViewport();
        await expect(allow).toBeDisabled();
        await page.mouse.move(10, 10);
        await expect(allow).toBeEnabled();
        await expectNoAccessibilityViolations(page);
        await captureDocumentationScreenshot(
          page,
          "browser-view-control-review",
          theme,
        );
      });

      test(`session end ${theme}`, async ({ page }) => {
        await prepareDocumentationScreenshot(page, theme);
        await page.clock.install({ time: new Date("2026-11-19T23:47:30Z") });
        await connectLiveStream(page);
        await page.goto("/?configured-model=1&session-end=1&hosted-capture=1");
        await page.keyboard.press("Escape");
        await expect(
          page.getByText("Kubernetes reference platform", { exact: true }),
        ).toBeVisible();
        const notice = page
          .getByRole("status")
          .filter({ hasText: /Session Ends at 12:00\sAM/u });
        await expect(notice).toBeInViewport();
        await expect(notice.locator("..")).toContainText("13 minutes left");
        await expectNoAccessibilityViolations(page);
        await captureDocumentationScreenshot(
          page,
          "browser-session-end-warning",
          theme,
        );
      });

      test(`reasoning effort ${theme}`, async ({ page }) => {
        await prepareDocumentationScreenshot(page, theme);
        await connectLiveStream(page);
        await page.goto("/?configured-model=1&effort-preview=1");
        const context = page.getByLabel("Session context");
        const effective = context.locator('[title="high (this session)"]');
        await expect(effective).toBeInViewport();
        await expectNoAccessibilityViolations(page);

        await page
          .getByRole("button", { name: "Settings", exact: true })
          .click();
        const profile = page.getByRole("combobox", {
          name: "Reasoning effort for the model profile",
        });
        const session = page.getByRole("combobox", {
          name: "Reasoning effort for this session",
        });
        await expect(profile).toHaveText("low");
        await expect(session).toHaveText("high");
        await expect(session).toBeEnabled();
        await session.evaluate((element) =>
          element.scrollIntoView({ block: "center" }),
        );
        await expect(profile).toBeInViewport();
        await expect(session).toBeInViewport();
        await expectNoAccessibilityViolations(page);
        await captureDocumentationScreenshot(
          page,
          "browser-reasoning-effort-settings",
          theme,
        );
      });
    }
  });
}
