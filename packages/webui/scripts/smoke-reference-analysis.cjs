/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/* global sessionStorage */

const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { chromium, expect } = require("@playwright/test");
const { writeBrowserFrame } = require("./browser-frame.ts");
const { publishScreenshots } = require("./screenshot-output.ts");

const packageRoot = path.resolve(__dirname, "..");
const repoRoot = path.resolve(packageRoot, "../..");
const heartwoodExecutable = path.join(repoRoot, ".venv", "bin", "heartwood");
const pythonExecutable = path.join(repoRoot, ".venv", "bin", "python");
const webRoot = path.join(packageRoot, "dist");
let stateRoot;
let socketRoot;
let runtimeSocket;
const gatewayPort = process.env.HEARTWOOD_REFERENCE_GATEWAY_PORT || "4187";
const origin = `http://127.0.0.1:${gatewayPort}`;
const screenshotOption =
  process.env.HEARTWOOD_REFERENCE_SCREENSHOT_DIR ||
  optionValue("--screenshot-dir");
const screenshotDirectory =
  screenshotOption === null ? null : (
    path.resolve(process.cwd(), screenshotOption)
  );
let referenceScreenshotDirectory = null;
const desktopViewport = { height: 1024, width: 1440 };
const cohortPrompt =
  "Build the synthetic target-condition cohort for concept 201826 with the " +
  "repository-verified cohort Skill. Use the localized OMOP reference tables, " +
  "minimum age 18, aggregate count floor 20, and write cohort-summary.json. " +
  "Report the cohort definition and quality checks without row-level values.";
const baselinePrompt =
  "Fit the repository-verified training-only age-only baseline for recorded " +
  "condition 201826 history in the synthetic OMOP tables. Write " +
  "baseline-model.json and report aggregate training diagnostics, the lack of " +
  "holdout evaluation, and that this is not a clinical model.";
const exportPrompt =
  "Prepare the aggregate export from cohort-summary.json with the " +
  "repository-verified aggregate export Skill. Apply a count floor of 20, " +
  "write aggregate-export.json, and do not include row-level values.";
const failurePrompt =
  "Run the failing-action integration check and report the terminal failure " +
  "without changing the completed reference artifacts.";
const delegatedSpecialistPrompt =
  "Plan the supplied synthetic target-condition cohort workflow.";
const specialistResultMarker = "SPECIALIST REVIEW COMPLETE:";
const processes = [];
const logs = [];
let launchLinksUsed = 0;
let capability = "";
let runtimeEnvironment;

const referenceScenes = [
  "browser-specialists.png",
  "browser-action-settings.png",
  "browser-action-review.png",
  "browser-conversation.png",
  "browser-files.png",
  "browser-changes.png",
];

const syntheticScenes = [
  "browser-reasoning-effort-settings.png",
  "browser-agent-view.png",
  "browser-view-control-review.png",
  "browser-session-end-warning.png",
  "console-projects.png",
  "console-project-administration.png",
];

main().catch((error) => {
  console.error(error);
  if (logs.length) console.error(logs.join(""));
  process.exitCode = 1;
});

async function main() {
  const syntheticOnly = process.argv.includes("--synthetic-screenshots-only");
  const includeSynthetic =
    syntheticOnly || process.argv.includes("--documentation-screenshots");
  if (includeSynthetic && screenshotDirectory === null) {
    throw new Error("Documentation screenshots require a screenshot directory");
  }
  if (!syntheticOnly) checkReferencePrerequisites();
  if (screenshotDirectory === null) {
    await runReferenceAnalysis();
    return;
  }

  const captureRoot = fs.mkdtempSync(
    path.join(os.tmpdir(), "heartwood-screenshots-"),
  );
  try {
    const scenes = [];
    if (!syntheticOnly) {
      referenceScreenshotDirectory = captureRoot;
      await runReferenceAnalysis();
      scenes.push(...referenceScenes);
    }
    if (includeSynthetic) {
      generateSyntheticScreenshots(captureRoot);
      scenes.push(...syntheticScenes);
    }
    const filenames = scenes.flatMap((scene) =>
      ["light", "dark"].map((theme) =>
        scene.replace(/\.png$/u, `-${theme}.png`),
      ),
    );
    for (const filename of filenames) {
      const image = fs.readFileSync(path.join(captureRoot, filename));
      if (
        image.length < 1_000 ||
        !image.subarray(0, 8).equals(Buffer.from("89504e470d0a1a0a", "hex"))
      ) {
        throw new Error(`Invalid documentation screenshot: ${filename}`);
      }
    }
    publishScreenshots(captureRoot, screenshotDirectory, filenames);
  } finally {
    fs.rmSync(captureRoot, { force: true, recursive: true });
  }
}

function generateSyntheticScreenshots(captureRoot) {
  const result = spawnSync(
    process.execPath,
    [
      require.resolve("@playwright/test/cli"),
      "test",
      "--grep",
      "@documentation-screenshot",
      "--workers",
      "1",
      "--output",
      path.join(captureRoot, "test-results"),
    ],
    {
      cwd: packageRoot,
      env: {
        ...process.env,
        HEARTWOOD_DOCUMENTATION_SCREENSHOTS: captureRoot,
      },
      stdio: "inherit",
    },
  );
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error("Synthetic documentation screenshot capture failed");
  }
}

function checkReferencePrerequisites() {
  if (!fs.existsSync(path.join(webRoot, "index.html"))) {
    throw new Error("web UI assets are missing; run npm run build first");
  }
  if (!fs.existsSync(heartwoodExecutable) || !fs.existsSync(pythonExecutable)) {
    throw new Error(
      "Python workspace is missing; run uv sync --locked --all-extras",
    );
  }
}

async function runReferenceAnalysis() {
  stateRoot = fs.mkdtempSync(
    path.join(os.tmpdir(), "heartwood-reference-analysis-"),
  );
  socketRoot = fs.mkdtempSync(path.join(fs.realpathSync("/tmp"), "hw-model-"));
  runtimeSocket = path.join(socketRoot, "model.sock");
  runtimeEnvironment = Object.assign({}, process.env, {
    HEARTWOOD_MODEL_REQUEST_LOG: path.join(
      stateRoot,
      ".heartwood",
      "runtime",
      "reference-model-requests.jsonl",
    ),
    HEARTWOOD_RUNTIME_ROOT: repoRoot,
    HEARTWOOD_LOCAL_MODEL_CONTEXT: "32768",
    HEARTWOOD_LOCAL_RUNTIME_SOCKET: runtimeSocket,
    HEARTWOOD_TOOL_PYTHON: "python",
    LITELLM_LOCAL_MODEL_COST_MAP: "True",
    OPENHANDS_SUPPRESS_BANNER: "1",
    PATH: `${path.dirname(pythonExecutable)}${path.delimiter}${process.env.PATH || ""}`,
    UV_CACHE_DIR: path.join(repoRoot, ".uv-cache"),
  });

  let browser;
  try {
    const inputRoot = path.join(stateRoot, "input");
    fs.mkdirSync(inputRoot, { recursive: true });
    for (const filename of ["person.csv", "condition_occurrence.csv"]) {
      fs.copyFileSync(
        path.join(repoRoot, "fixtures", "synthetic", "omop-like", filename),
        path.join(inputRoot, filename),
      );
    }
    initializeGitProject();
    startProcess(pythonExecutable, [
      path.join(repoRoot, "images/generic/scripts/local_model_stub.py"),
      "--socket",
      runtimeSocket,
      "--request-log",
      runtimeEnvironment.HEARTWOOD_MODEL_REQUEST_LOG,
    ]);
    await waitForUrl("http://127.0.0.1:8765/v1/models", runtimeSocket);
    runCli("models", "refresh", "heartwood");
    runCli("models", "connect", "heartwood", "heartwood-managed-runtime");

    const gateway = startProcess(heartwoodExecutable, [
      "--interface",
      "web",
      "--host",
      "127.0.0.1",
      "--port",
      gatewayPort,
    ]);
    await waitForUrl(origin);

    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage({
      acceptDownloads: true,
      viewport: desktopViewport,
    });
    await openLaunchLink(page);

    const task = page.getByRole("textbox", { name: "Task", exact: true });
    await expect(task).toBeEnabled({ timeout: 30_000 });
    const sessions = await fetchJson(`${origin}/sessions`);
    const session = sessions.sessions?.[0];
    if (!session || typeof session.session_id !== "string") {
      throw new Error(
        "real browser workflow did not create a persisted session",
      );
    }
    const sessionId = session.session_id;
    await page.getByLabel("Rename session").click();
    await page.getByLabel("Session title").fill("Synthetic Cohort Analysis");
    await page.getByLabel("Session title").press("Enter");
    await expect(
      page.getByRole("heading", { name: "Synthetic Cohort Analysis" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Skills", exact: true }).click();
    await expect(page.getByText(/^omop-cohort-summary\b/u)).toBeVisible();
    await expect(page.getByText(/^baseline-model\b/u)).toBeVisible();
    await expect(page.getByText(/^aggregate-export\b/u)).toBeVisible();
    await closeSheet(page);

    await page
      .getByRole("button", { name: "Specialists", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "Research specialists" }),
    ).toBeVisible();
    await expect(
      page.getByText("Research Planner", { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByText("Data Quality Reviewer", { exact: true }),
    ).toBeVisible();
    await captureDesktopScreenshots(
      page,
      "browser-specialists.png",
      "research specialists",
    );
    await closeSheet(page);

    await page.getByLabel(/open action review settings$/u).click();
    await expect(
      page.getByRole("tab", { name: "Action Review" }),
    ).toHaveAttribute("aria-selected", "true");
    await expect(
      page.getByRole("radio", { name: /Review Every Action/u }),
    ).toBeChecked();
    await captureDesktopScreenshots(
      page,
      "browser-action-settings.png",
      "action review settings",
    );
    await closeSheet(page);

    await runApprovedTask(page, task, {
      approvalSummaries: [
        "Research Planner",
        "build the aggregate synthetic target-condition cohort",
      ],
      approvalObjectives: [
        "Plan the supplied synthetic target-condition cohort workflow. Identify aggregate quality checks and evidence needed before project actions. Do not inspect files or use tools.",
      ],
      captureApproval: true,
      finalMessage:
        "The synthetic target-condition cohort summary is ready for review.",
      prompt: cohortPrompt,
    });
    await captureReferenceScreenshots(page);
    await inspectProjectEvidence(page);
    await runApprovedTask(page, task, {
      finalMessage: "The training-only age baseline is ready for review.",
      prompt: baselinePrompt,
      summary: "fit the training-only synthetic age baseline",
    });
    await runApprovedTask(page, task, {
      finalMessage:
        "The count-floor-controlled aggregate export is ready for review.",
      prompt: exportPrompt,
      summary: "apply the aggregate count floor and prepare the export",
    });
    await runApprovedTask(page, task, {
      finalMessage:
        "The requested tool action failed; review the terminal outcome before retrying.",
      prompt: failurePrompt,
      summary: "run the failing synthetic command",
    });

    const artifactPath = path.join(stateRoot, "cohort-summary.json");
    if (!fs.existsSync(artifactPath)) {
      const events = await fetchJson(`${origin}/sessions/${sessionId}/events`);
      const files = listFiles(stateRoot);
      throw new Error(
        `reference artifact is missing at ${artifactPath}\n` +
          `persisted files: ${JSON.stringify(files)}\n` +
          `session events: ${JSON.stringify(events)}`,
      );
    }
    const cohort = JSON.parse(fs.readFileSync(artifactPath, "utf8"));
    if (
      cohort.summary?.source_participant_count !== 24 ||
      cohort.summary?.source_condition_occurrence_count !== 39 ||
      cohort.summary?.participant_count !== 20 ||
      cohort.summary?.condition_occurrence_count !== 35 ||
      cohort.export_guard?.exportable !== true
    ) {
      throw new Error(
        `unexpected browser-generated cohort: ${JSON.stringify(cohort)}`,
      );
    }
    if (cohort.quality_checks?.aggregate_only_output !== true) {
      throw new Error(
        "browser-generated cohort did not preserve aggregate-only output",
      );
    }
    const baseline = readJsonArtifact(stateRoot, "baseline-model.json");
    if (
      baseline.model?.model_type !== "synthetic-logistic-condition-history" ||
      baseline.training_summary?.participant_count !== 24 ||
      baseline.training_summary?.positive_count !== 20 ||
      baseline.quality_checks?.holdout_evaluation_performed !== false ||
      baseline.quality_checks?.aggregate_only_output !== true
    ) {
      throw new Error(
        `unexpected browser-generated baseline: ${JSON.stringify(baseline)}`,
      );
    }
    const aggregate = readJsonArtifact(stateRoot, "aggregate-export.json");
    if (
      aggregate.exported !== true ||
      aggregate.suppressed !== false ||
      aggregate.aggregate_count_floor !== 20 ||
      aggregate.aggregates?.participant_count !== 20 ||
      aggregate.aggregates?.target_condition_occurrence_count !== 20
    ) {
      throw new Error(
        `unexpected browser-generated export: ${JSON.stringify(aggregate)}`,
      );
    }

    await page
      .getByRole("button", { name: "Activity & audit", exact: true })
      .click();
    await expect(page.getByText("Tool execution", { exact: true })).toHaveCount(
      6,
    );
    await expect(
      page.getByText("terminal · exit=0", { exact: true }),
    ).toHaveCount(4);
    await expect(
      page.getByText("terminal · exit=1", { exact: true }),
    ).toHaveCount(1);
    await closeSheet(page);

    const downloadPromise = page.waitForEvent("download");
    await page
      .getByRole("button", { name: "Export audit", exact: true })
      .click();
    const download = await downloadPromise;
    if (download.suggestedFilename() !== `${sessionId}-audit.jsonl`) {
      throw new Error(
        `unexpected audit filename: ${download.suggestedFilename()}`,
      );
    }
    const downloadPath = await download.path();
    if (downloadPath === null)
      throw new Error("browser audit download has no local path");
    const audit = fs.readFileSync(downloadPath, "utf8");
    if (
      !audit.includes("audit.export.recorded") ||
      [
        cohortPrompt,
        baselinePrompt,
        exportPrompt,
        failurePrompt,
        delegatedSpecialistPrompt,
        specialistResultMarker,
      ].some((privateContent) => audit.includes(privateContent))
    ) {
      throw new Error(
        "browser audit export is incomplete or contains prompt content",
      );
    }

    terminateProcessGroup(gateway);
    await waitForExit(gateway);
    const inspectedFile = runCli("files", "show", "cohort-summary.json");
    if (!inspectedFile.includes('"participant_count": 20')) {
      throw new Error(
        `CLI did not inspect the browser-created project file:\n${inspectedFile}`,
      );
    }
    const inspectedDiff = runCli(
      "--session-id",
      sessionId,
      "changes",
      "cohort-summary.json",
    );
    if (
      !inspectedDiff.includes("Change · cohort-summary.json") ||
      !inspectedDiff.includes('"participant_count": 20')
    ) {
      throw new Error(
        `CLI did not inspect the browser-created project diff:\n${inspectedDiff}`,
      );
    }
    const replay = runCli("--session-id", sessionId, "replay");
    if (
      !replay.includes("Action set approved") ||
      replay.match(/\[Succeeded\] Model-proposed command: \$/gu)?.length !==
        4 ||
      replay.match(/\[Failed\] Model-proposed command: \$/gu)?.length !== 1 ||
      replay.match(/terminal completed/gu)?.length !== 4 ||
      replay.match(/terminal failed/gu)?.length !== 1 ||
      !replay.includes("Research Planner: Complete") ||
      !replay.includes(
        "Agent: The synthetic target-condition cohort summary is ready for review.",
      ) ||
      !replay.includes(
        "Agent: The training-only age baseline is ready for review.",
      ) ||
      !replay.includes(
        "Agent: The count-floor-controlled aggregate export is ready for review.",
      ) ||
      !replay.includes(
        "Agent: The requested tool action failed; review the terminal outcome before retrying.",
      )
    ) {
      throw new Error(`CLI did not replay the browser session:\n${replay}`);
    }
    const cliAudit = runCli("--session-id", sessionId, "audit", "export");
    if (!cliAudit.includes("Audit export:")) {
      throw new Error(
        `CLI did not export the browser session audit:\n${cliAudit}`,
      );
    }

    startProcess(heartwoodExecutable, [
      "--interface",
      "web",
      "--host",
      "127.0.0.1",
      "--port",
      gatewayPort,
    ]);
    await waitForUrl(origin);
    await openLaunchLink(page);
    await expect(
      page.getByRole("heading", { name: "Synthetic Cohort Analysis" }),
    ).toBeVisible({ timeout: 30_000 });
    await page
      .getByRole("button", { name: "Activity & audit", exact: true })
      .click();
    await expect(page.getByText("Audit export", { exact: true })).toHaveCount(
      2,
    );

    const handedBack = await fetchJson(
      `${origin}/sessions/${sessionId}/events`,
    );
    assertAuthoritativeSequence(handedBack, sessionId);
    console.log("Reference analysis bidirectional interface handoff: ok");
  } finally {
    if (browser) await browser.close();
    for (const child of processes.reverse()) terminateProcessGroup(child);
    await Promise.all(processes.map(waitForExit));
    fs.rmSync(socketRoot, { recursive: true });
    if (process.env.HEARTWOOD_REFERENCE_PRESERVE_STATE !== "1") {
      fs.rmSync(stateRoot, { force: true, recursive: true });
    } else {
      console.error(`Preserved reference-analysis state at ${stateRoot}`);
    }
  }
}

async function closeSheet(page) {
  const close = page.getByRole("button", { name: "Close", exact: true });
  await close.click();
  await expect(close).toBeHidden();
}

async function runApprovedTask(page, task, taskSpec) {
  await expect(task).toBeEnabled({ timeout: 60_000 });
  await task.fill(taskSpec.prompt);
  await task.press("Enter");
  const approvalSummaries = taskSpec.approvalSummaries ?? [taskSpec.summary];
  for (const [index, summary] of approvalSummaries.entries()) {
    const approval = page
      .getByRole("region", { name: /^Review \d+ actions?$/u })
      .last();
    await expect(approval).toBeVisible({ timeout: 60_000 });
    const objective = taskSpec.approvalObjectives?.[index];
    if (objective) {
      await expect(approval.getByText(summary, { exact: true })).toBeVisible();
      await expect(
        approval.getByText(`Model-provided task prompt: ${objective}`, {
          exact: true,
        }),
      ).toBeVisible();
    } else {
      await expect(
        approval.getByText(`Model-provided summary: ${summary}`, {
          exact: true,
        }),
      ).toBeVisible();
      const actions = approval.locator(".approval-batch-list > li");
      await expect(actions).not.toHaveCount(0);
      for (const action of await actions.all()) {
        const command = action.locator(".approval-action-command");
        await expect(command).toHaveText(/^\$ .+/u);
        await expect(
          action.locator(".approval-action-heading strong"),
        ).toHaveText("Model-proposed command");
      }
    }
    if (
      taskSpec.captureApproval === true &&
      index === approvalSummaries.length - 1
    ) {
      await assertFullyVisible(page, approval, "complete action review");
      await assertFullyVisible(
        page,
        approval.getByRole("button", {
          name: /^Allow (All )?Once \(\d+ actions?\)$/u,
        }),
        "action review decision controls",
      );
      await captureDesktopScreenshots(
        page,
        "browser-action-review.png",
        "action review",
      );
    }
    await approval
      .getByRole("button", { name: /^Allow (All )?Once \(\d+ actions?\)$/u })
      .click();
  }
  await expect(
    page.getByText(taskSpec.finalMessage, { exact: true }),
  ).toBeVisible({ timeout: 60_000 });
}

async function assertFullyVisible(page, locator, stateName) {
  const visibility = await locator.evaluate((element) => {
    const bounds = element.getBoundingClientRect();
    let visibleTop = bounds.top;
    let visibleRight = bounds.right;
    let visibleBottom = bounds.bottom;
    let visibleLeft = bounds.left;
    const ancestors = [];
    const clippingAncestors = [];
    for (
      let parent = element.parentElement;
      parent !== null;
      parent = parent.parentElement
    ) {
      const style = globalThis.getComputedStyle(parent);
      const parentBounds = parent.getBoundingClientRect();
      ancestors.push({
        className: parent.className,
        bounds: {
          bottom: parentBounds.bottom,
          top: parentBounds.top,
        },
        display: style.display,
        flex: style.flex,
        height: style.height,
      });
      if (
        !/(auto|clip|hidden|scroll)/u.test(
          `${style.overflowX} ${style.overflowY}`,
        )
      ) {
        continue;
      }
      visibleTop = Math.max(visibleTop, parentBounds.top);
      visibleRight = Math.min(visibleRight, parentBounds.right);
      visibleBottom = Math.min(visibleBottom, parentBounds.bottom);
      visibleLeft = Math.max(visibleLeft, parentBounds.left);
      clippingAncestors.push({
        className: parent.className,
        bounds: {
          bottom: parentBounds.bottom,
          left: parentBounds.left,
          right: parentBounds.right,
          top: parentBounds.top,
        },
        overflowX: style.overflowX,
        overflowY: style.overflowY,
      });
    }
    return {
      bounds: {
        bottom: bounds.bottom,
        left: bounds.left,
        right: bounds.right,
        top: bounds.top,
      },
      ancestors,
      clippingAncestors,
      fullyVisible:
        visibleTop <= bounds.top &&
        visibleRight >= bounds.right &&
        visibleBottom >= bounds.bottom &&
        visibleLeft <= bounds.left,
    };
  });
  const viewport = page.viewportSize();
  if (
    viewport === null ||
    !visibility.fullyVisible ||
    visibility.bounds.left < 0 ||
    visibility.bounds.top < 0 ||
    visibility.bounds.right > viewport.width ||
    visibility.bounds.bottom > viewport.height
  ) {
    throw new Error(
      `${stateName} is clipped in the reference viewport: ${JSON.stringify({ visibility, viewport })}`,
    );
  }
}

async function captureReferenceScreenshots(page) {
  if (referenceScreenshotDirectory === null) return;
  await page
    .getByRole("log", { name: "Conversation transcript" })
    .evaluate((element) => {
      element.scrollTop = 0;
    });
  await captureDesktopScreenshots(
    page,
    "browser-conversation.png",
    "conversation",
  );
}

async function inspectProjectEvidence(page) {
  await page.getByRole("tab", { name: "Files", exact: true }).click();
  const files = page.getByRole("region", { name: "Project files" });
  await expect(files).toBeVisible();
  await files
    .getByRole("button", { name: "cohort-summary.json", exact: true })
    .click();
  await expect(
    page.getByRole("region", {
      name: "Read-only file: cohort-summary.json",
    }),
  ).toContainText('"target_condition_concept_id": 201826');
  await captureDesktopScreenshots(page, "browser-files.png", "project files");

  await page.getByRole("tab", { name: "Changes", exact: true }).click();
  const changes = page.getByRole("region", { name: "Project changes" });
  await expect(changes).toBeVisible();
  await changes
    .getByRole("button", {
      name: "cohort-summary.json Added",
      exact: true,
    })
    .click();
  await expect(
    page.getByRole("region", {
      name: "Read-only change: cohort-summary.json",
    }),
  ).toContainText('"target_condition_concept_id": 201826', { timeout: 30_000 });
  await captureDesktopScreenshots(
    page,
    "browser-changes.png",
    "project changes",
  );
  await page.getByRole("tab", { name: "Conversation", exact: true }).click();
}

async function captureDesktopScreenshots(page, filename, stateName) {
  if (referenceScreenshotDirectory === null) return;
  fs.mkdirSync(referenceScreenshotDirectory, { recursive: true });
  await assertNoHorizontalOverflow(page, stateName);
  await page.evaluate(() => {
    const activeElement = globalThis.document.activeElement;
    if (activeElement && "blur" in activeElement) {
      activeElement.blur();
    }
  });
  for (const theme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: theme });
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
    const themedFilename = filename.replace(/\.png$/u, `-${theme}.png`);
    const screenshotPath = path.join(
      referenceScreenshotDirectory,
      themedFilename,
    );
    const capture = await page.screenshot({ animations: "disabled" });
    await writeBrowserFrame(page, capture, theme, screenshotPath);
    if (fs.statSync(screenshotPath).size < 1_000) {
      throw new Error(
        `reference screenshot is unexpectedly small: ${screenshotPath}`,
      );
    }
  }
}

async function assertNoHorizontalOverflow(page, viewportName) {
  const dimensions = await page.evaluate(() => {
    const root = globalThis.document.documentElement;
    return {
      clientWidth: root.clientWidth,
      scrollWidth: root.scrollWidth,
    };
  });
  if (dimensions.scrollWidth > dimensions.clientWidth) {
    throw new Error(
      `${viewportName} viewport overflows horizontally: ${JSON.stringify(dimensions)}`,
    );
  }
}

function readJsonArtifact(root, filename) {
  const artifact = path.join(root, filename);
  if (!fs.existsSync(artifact)) {
    throw new Error(`reference artifact is missing at ${artifact}`);
  }
  return JSON.parse(fs.readFileSync(artifact, "utf8"));
}

function initializeGitProject() {
  fs.writeFileSync(path.join(stateRoot, ".gitignore"), ".heartwood/\n", "utf8");
  runGit("init");
  runGit("config", "user.email", "heartwood@example.invalid");
  runGit("config", "user.name", "Heartwood Test");
  runGit("add", ".gitignore", "input");
  runGit("-c", "commit.gpgsign=false", "commit", "-m", "Synthetic inputs");
}

function runGit(...args) {
  const result = spawnSync("git", args, {
    cwd: stateRoot,
    encoding: "utf8",
    env: runtimeEnvironment,
  });
  if (result.status !== 0) {
    throw new Error(
      `git ${args.join(" ")} failed:\n${result.stdout}${result.stderr}`,
    );
  }
}

function startProcess(command, args) {
  const child = spawn(command, args, {
    cwd: stateRoot,
    detached: true,
    env: runtimeEnvironment,
    stdio: ["ignore", "pipe", "pipe"],
  });
  child.stdout.on("data", (chunk) => logs.push(String(chunk)));
  child.stderr.on("data", (chunk) => logs.push(String(chunk)));
  processes.push(child);
  return child;
}

function runCli(...args) {
  const result = spawnSync(heartwoodExecutable, args, {
    cwd: stateRoot,
    encoding: "utf8",
    env: runtimeEnvironment,
  });
  if (result.status !== 0) {
    throw new Error(
      `heartwood ${args.join(" ")} failed:\n${result.stdout}${result.stderr}`,
    );
  }
  return result.stdout;
}

async function openLaunchLink(page) {
  const deadline = Date.now() + 60_000;
  let links = [];
  while (links.length <= launchLinksUsed && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    links = logs.join("").match(/https?:\/\/\S+\/#launch=\S+/g) ?? [];
  }
  if (links.length <= launchLinksUsed) {
    throw new Error("gateway did not print a new launch link");
  }
  await page.goto(links[launchLinksUsed++]);
  const key = `heartwood.gateway-capability:${new URL(page.url()).pathname}`;
  await page.waitForFunction(
    ({ key, previous }) => {
      const current = sessionStorage.getItem(key);
      return current !== null && current !== previous;
    },
    { key, previous: capability },
  );
  capability = await page.evaluate((key) => sessionStorage.getItem(key), key);
}

async function fetchJson(url) {
  const response = await fetch(url, {
    headers: { "X-Heartwood-Capability": capability },
  });
  if (!response.ok) throw new Error(`${url} returned ${response.status}`);
  return response.json();
}

async function waitForUrl(url, socketPath) {
  const deadline = Date.now() + 60_000;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const response =
        socketPath ?
          await new Promise((resolve, reject) => {
            const request = http.get(
              { socketPath, path: new URL(url).pathname },
              (incoming) => {
                incoming.resume();
                resolve({
                  ok: incoming.statusCode === 200,
                  status: incoming.statusCode,
                });
              },
            );
            request.setTimeout(2_000, () =>
              request.destroy(new Error("model request timed out")),
            );
            request.on("error", reject);
          })
        : await fetch(url);
      if (response.ok) return;
      lastError = new Error(`${url} returned ${response.status}`);
    } catch (error) {
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`${url} did not become ready: ${String(lastError)}`);
}

function terminateProcessGroup(child) {
  if (child.exitCode !== null || child.pid === undefined) return;
  try {
    process.kill(-child.pid, "SIGTERM");
  } catch (error) {
    if (error.code !== "ESRCH") throw error;
  }
}

async function waitForExit(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  await new Promise((resolve) => child.once("exit", resolve));
}

function listFiles(root) {
  const files = [];
  const pending = [root];
  while (pending.length) {
    const current = pending.pop();
    if (!current || !fs.existsSync(current)) continue;
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const location = path.join(current, entry.name);
      if (entry.isDirectory()) pending.push(location);
      else files.push(path.relative(root, location));
    }
  }
  return files.sort();
}

function assertAuthoritativeSequence(response, sessionId) {
  const events = response.events;
  const projection = response.projection;
  if (!Array.isArray(events) || projection?.sessionId !== sessionId) {
    throw new Error(`invalid handoff projection: ${JSON.stringify(response)}`);
  }
  const sequences = events.map((event) => event.sequence);
  if (
    sequences.some((sequence, index) => sequence !== index) ||
    projection.revision !== sequences.at(-1)
  ) {
    throw new Error(
      `handoff did not preserve one authoritative sequence: ${JSON.stringify(
        sequences,
      )}`,
    );
  }
  const auditExports = events.filter(
    (event) => event.kind === "audit.export.recorded",
  );
  if (auditExports.length !== 2) {
    throw new Error(
      `expected browser and CLI audit exports: ${JSON.stringify(auditExports)}`,
    );
  }
}

function optionValue(name) {
  const index = process.argv.indexOf(name);
  if (index === -1) return null;
  const value = process.argv[index + 1];
  if (!value || value.startsWith("--")) {
    throw new Error(`${name} requires a directory`);
  }
  return value;
}
