/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { requestPath } from "../test/projectionFixture";
import {
  attemptWindowMilliseconds,
  beginAutomaticSignIn,
  recordSignOut,
} from "./automaticSignIn";
import { ConsoleEntry } from "./ConsoleEntry";
import { followSystemTheme } from "./systemTheme";

const answer = (status: number, body: unknown): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

// The signed-in page also asks for the person's projects and the requests that wait for
// their decision, which these tests leave empty.
const noProjects = {
  schema_version: "heartwood.platform-projection.v1",
  observed_at: "2026-11-19T12:00:00Z",
  researcher: "r09fd3f716537ffd0b1c9317bba27776d",
  projects: [],
};

const noAdministration = {
  schema_version: "heartwood.platform-administration.v1",
  observed_at: "2026-11-19T12:00:00Z",
  researcher: "r09fd3f716537ffd0b1c9317bba27776d",
  administrator: false,
  administration: true,
  unit: "USD",
  changes: [],
  request_kinds: [],
  projects: [],
};

// What the installation reports about itself; a test sets it before it renders the page.
const installation: { deployment: unknown } = {
  deployment: { commit: null, preview: false },
};

const mockFetch = (...answers: Array<Response | Error>) => {
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    if (requestPath(input) === "/api/deployment")
      return Promise.resolve(answer(200, installation.deployment));
    if (requestPath(input) === "/api/projects")
      return Promise.resolve(answer(200, noProjects));
    if (
      ["/api/requests", "/api/requests?own=true"].includes(requestPath(input))
    )
      return Promise.resolve(answer(200, { requests: [] }));
    if (requestPath(input) === "/api/administration")
      return Promise.resolve(answer(200, noAdministration));
    const next = answers.shift();
    if (next === undefined || next instanceof Error)
      throw next ?? new Error("no answer");
    return Promise.resolve(next);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
};

// The browser's navigation, which jsdom does not perform.
const stubNavigation = (search = "") => {
  const assign = vi.fn();
  vi.stubGlobal("location", { assign, search });
  return assign;
};

afterEach(() => {
  installation.deployment = { commit: null, preview: false };
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("ConsoleEntry", () => {
  it("goes straight to the sign-in when the console has no session", async () => {
    const assign = stubNavigation();
    mockFetch(answer(401, { error: "not signed in" }));
    render(<ConsoleEntry />);
    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith("/oauth/sign-in"),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Opening the sign-in.",
    );
    expect(screen.queryByRole("heading", { name: "Not Signed In" })).toBeNull();
  });

  it("starts one sign-in when strict mode runs the session check twice", async () => {
    const assign = stubNavigation();
    mockFetch(answer(401, {}), answer(401, {}));
    render(
      <StrictMode>
        <ConsoleEntry />
      </StrictMode>,
    );
    await vi.waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps a failed sign-in's notice when strict mode runs the check twice", async () => {
    window.history.replaceState(null, "", "/?sign-in=failed");
    mockFetch(answer(401, {}), answer(401, {}));
    render(
      <StrictMode>
        <ConsoleEntry />
      </StrictMode>,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The sign-in did not complete.",
    );
    await vi.waitFor(() => expect(window.location.search).toBe(""));
  });

  it("offers the sign-in while it opens and checks again after Back", async () => {
    const reload = vi.fn();
    const assign = vi.fn();
    vi.stubGlobal("location", { assign, reload, search: "" });
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    await vi.waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("link", { name: "sign in" })).toHaveAttribute(
      "href",
      "/oauth/sign-in",
    );
    // The browser restores the page from its back-forward cache.
    window.dispatchEvent(
      new PageTransitionEvent("pageshow", { persisted: false }),
    );
    expect(reload).not.toHaveBeenCalled();
    window.dispatchEvent(
      new PageTransitionEvent("pageshow", { persisted: true }),
    );
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("remembers a sign-out whose answer is lost", async () => {
    const assign = stubNavigation();
    mockFetch(
      answer(200, { name: null, csrf_token: "csrf-1" }),
      new Error("offline"),
    );
    render(<ConsoleEntry />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "could not check your sign-in",
    );
    expect(window.localStorage.getItem("heartwood-console-signed-out")).toBe(
      "1",
    );
    expect(assign).not.toHaveBeenCalled();
  });

  it("stays signed out after a sign-out in this browser", async () => {
    const assign = stubNavigation();
    recordSignOut();
    mockFetch(answer(401, { error: "not signed in" }));
    render(<ConsoleEntry />);
    const link = await screen.findByRole("link", { name: "Sign in" });
    expect(link).toHaveAttribute("href", "/oauth/sign-in");
    expect(assign).not.toHaveBeenCalled();
  });

  it("does not repeat an automatic sign-in that returned without a session", async () => {
    const assign = stubNavigation();
    mockFetch(answer(401, {}));
    const first = render(<ConsoleEntry />);
    await vi.waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    first.unmount();
    // The sign-in came back to the page, but the browser kept no session.
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The sign-in did not complete. Sign in again to continue.",
    );
    expect(screen.getByRole("link", { name: "Sign in" })).toBeVisible();
    expect(assign).toHaveBeenCalledTimes(1);
  });

  it("starts no sign-in by itself when it cannot record the attempt", async () => {
    const assign = stubNavigation();
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage is blocked");
    });
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("link", { name: "Sign in" })).toBeVisible();
    expect(assign).not.toHaveBeenCalled();
    vi.restoreAllMocks();
  });

  it("never starts a sign-in after the callback reported a failed one", async () => {
    const assign = stubNavigation("?sign-in=failed");
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The sign-in did not complete.",
    );
    expect(assign).not.toHaveBeenCalled();
  });

  it("starts no sign-in when the provider is unavailable", async () => {
    const assign = stubNavigation("?sign-in=unavailable");
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The identity provider could not be reached.",
    );
    expect(assign).not.toHaveBeenCalled();
  });

  it("words the sign-in for an institution's identity provider", async () => {
    installation.deployment = {
      commit: null,
      preview: false,
      identity_provider: true,
    };
    recordSignOut();
    mockFetch(answer(401, {}));
    const signedOut = render(<ConsoleEntry />);
    expect(
      await screen.findByText("Sign in with your institution's account."),
    ).toBeVisible();
    signedOut.unmount();
    mockFetch(answer(200, { name: null, csrf_token: "csrf-1" }));
    render(<ConsoleEntry />);
    expect(
      await screen.findByText(
        /Sign in again to confirm it with your institution\./,
      ),
    ).toBeVisible();
    expect(document.body).not.toHaveTextContent("password");
  });

  it("words the sign-in for local accounts with their password", async () => {
    installation.deployment = {
      commit: null,
      preview: false,
      identity_provider: false,
    };
    recordSignOut();
    mockFetch(answer(401, {}));
    const signedOut = render(<ConsoleEntry />);
    expect(
      await screen.findByText("Sign in with your platform account."),
    ).toBeVisible();
    signedOut.unmount();
    mockFetch(answer(200, { name: null, csrf_token: "csrf-1" }));
    render(<ConsoleEntry />);
    expect(
      await screen.findByText(/Sign in again to enter your password\./),
    ).toBeVisible();
  });

  it("shows a development preview with its commit, also without a sign-in", async () => {
    const commit = "0123456789abcdef0123456789abcdef01234567";
    installation.deployment = { commit, preview: true };
    recordSignOut();
    mockFetch(answer(401, { error: "not signed in" }));
    render(<ConsoleEntry />);
    const note = await screen.findByRole("note");
    expect(note).toHaveTextContent("Development preview.");
    expect(note).toHaveTextContent("It runs commit 0123456789ab.");
    expect(screen.getByTitle(commit)).toBeVisible();
  });

  it("shows no preview note for another installation or a malformed answer", async () => {
    installation.deployment = {
      commit: "0123456789abcdef0123456789abcdef01234567",
      preview: false,
    };
    recordSignOut();
    mockFetch(answer(401, {}));
    const first = render(<ConsoleEntry />);
    await screen.findByRole("link", { name: "Sign in" });
    expect(screen.queryByRole("note")).toBeNull();
    first.unmount();
    installation.deployment = { commit: "main", preview: "true" };
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    await screen.findByRole("link", { name: "Sign in" });
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("shows a preview without a commit when the installation names none", async () => {
    installation.deployment = { commit: null, preview: true };
    recordSignOut();
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    const note = await screen.findByRole("note");
    expect(note).toHaveTextContent("Development preview.");
    expect(note).not.toHaveTextContent("It runs commit");
  });

  it("shows the outcome of a failed sign-in and clears it from the address", async () => {
    window.history.replaceState(null, "", "/?sign-in=failed");
    mockFetch(answer(401, {}));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The sign-in did not complete.",
    );
    expect(window.location.search).toBe("");
  });

  it("shows the signed-in person with sign-out and a fresh sign-in", async () => {
    recordSignOut();
    const fetchMock = mockFetch(
      answer(200, { name: "Synthetic Researcher", csrf_token: "csrf-1" }),
      answer(200, { signed_out: true }),
    );
    render(<ConsoleEntry />);
    expect(await screen.findByText("Synthetic Researcher")).toBeVisible();
    expect(screen.getByRole("link", { name: "Sign in again" })).toHaveAttribute(
      "href",
      "/oauth/sign-in?fresh=1",
    );
    // The projects, requests and administration lists ask first, so the sign-out is the
    // last request.
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/administration",
        expect.anything(),
      );
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/projects",
        expect.anything(),
      );
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/requests",
        expect.anything(),
      );
    });
    // A session clears an earlier sign-out of this browser.
    expect(
      window.localStorage.getItem("heartwood-console-signed-out"),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(
      await screen.findByText(
        "You signed out of the console and of your session gateways.",
      ),
    ).toBeVisible();
    expect(window.localStorage.getItem("heartwood-console-signed-out")).toBe(
      "1",
    );
    // The heading takes the focus in an effect after the signed-out page renders.
    await vi.waitFor(() =>
      expect(
        screen.getByRole("heading", { name: "Not Signed In" }),
      ).toHaveFocus(),
    );
    expect(fetchMock).toHaveBeenLastCalledWith("/api/sign-out", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Heartwood-CSRF": "csrf-1",
      },
      body: "{}",
    });
  });

  it("sends the browser to end the provider session when the console has no record", async () => {
    const assign = vi.fn(() => {
      expect(screen.queryByRole("heading", { name: "Signed In" })).toBeNull();
      expect(
        screen.queryByRole("heading", { name: "Project Administration" }),
      ).toBeNull();
      expect(
        screen.getByRole("link", { name: "End the identity provider session" }),
      ).toHaveAttribute("href", "https://idp.test/logout");
    });
    vi.stubGlobal("location", { assign, search: "" });
    mockFetch(
      answer(200, { name: null, csrf_token: "csrf-1" }),
      answer(200, {
        signed_out: false,
        end_session_url: "https://idp.test/logout",
      }),
    );
    render(<ConsoleEntry />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    await vi.waitFor(() =>
      expect(assign).toHaveBeenCalledWith("https://idp.test/logout"),
    );
    expect(window.localStorage.getItem("heartwood-console-signed-out")).toBe(
      "1",
    );
  });

  it("reports a sign-out that could not end the provider session", async () => {
    mockFetch(
      answer(200, { name: null, csrf_token: "csrf-1" }),
      answer(503, {
        signed_out: false,
        error: "the identity provider session could not be ended",
        end_session_url: "https://idp.test/logout",
      }),
    );
    render(<ConsoleEntry />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "the identity provider session could not be ended",
    );
    expect(
      screen.getByRole("link", { name: "End the identity provider session" }),
    ).toHaveAttribute("href", "https://idp.test/logout");
  });

  it("keeps the session when the console refuses the sign-out", async () => {
    mockFetch(
      answer(200, { name: null, csrf_token: "csrf-old" }),
      answer(403, { error: "the request lacks the session's CSRF token" }),
    );
    render(<ConsoleEntry />);
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The sign-out did not complete.",
    );
    // The session is still live, so a later visit may sign in by itself again.
    expect(
      window.localStorage.getItem("heartwood-console-signed-out"),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeVisible();
  });

  it("reports an unreachable console", async () => {
    mockFetch(new Error("offline"));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "could not check your sign-in",
    );
  });

  it("reports a console that answers with an error", async () => {
    const assign = stubNavigation();
    mockFetch(answer(503, { error: "the identity provider is unavailable" }));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The Console Is Unavailable",
    );
    expect(assign).not.toHaveBeenCalled();
  });
});

describe("beginAutomaticSignIn", () => {
  it("allows one automatic sign-in of a tab within the window", () => {
    expect(beginAutomaticSignIn(1_000_000)).toBe("started");
    expect(beginAutomaticSignIn(1_000_001)).toBe("repeated");
    // A clock that moved back also counts as within the window.
    expect(beginAutomaticSignIn(999_000)).toBe("repeated");
    expect(beginAutomaticSignIn(1_000_000 + attemptWindowMilliseconds)).toBe(
      "started",
    );
  });

  it("starts nothing after a sign-out until the next session", () => {
    recordSignOut();
    expect(beginAutomaticSignIn()).toBe("signed-out");
  });

  it("reports storage that keeps no attempt", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => undefined);
    expect(beginAutomaticSignIn()).toBe("unavailable");
    vi.restoreAllMocks();
  });
});

describe("followSystemTheme", () => {
  it("applies the system appearance and its changes", () => {
    const listeners: Array<(event: MediaQueryListEvent) => void> = [];
    vi.stubGlobal(
      "matchMedia",
      vi.fn(() => ({
        matches: true,
        addEventListener: (
          _: string,
          listener: (event: MediaQueryListEvent) => void,
        ) => listeners.push(listener),
        removeEventListener: vi.fn(),
      })),
    );
    const stop = followSystemTheme();
    expect(document.documentElement.dataset.theme).toBe("dark");
    listeners[0]?.({ matches: false } as MediaQueryListEvent);
    expect(document.documentElement.dataset.theme).toBe("light");
    stop();
  });

  it("returns to the sign-in when the console no longer knows the session", async () => {
    const assign = vi.fn();
    vi.stubGlobal("location", { assign, search: "" });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) =>
        Promise.resolve(
          requestPath(input) === "/api/projects" ?
            answer(401, { error: "not signed in" })
          : answer(200, { name: "Synthetic Researcher", csrf_token: "csrf-1" }),
        ),
      ),
    );
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Your console session ended. Sign in again to continue.",
    );
    expect(screen.getByRole("link", { name: "Sign in" })).toBeVisible();
    expect(assign).not.toHaveBeenCalled();
  });
});
