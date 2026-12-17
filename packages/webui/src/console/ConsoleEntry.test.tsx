/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { requestPath } from "../test/projectionFixture";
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

afterEach(() => {
  installation.deployment = { commit: null, preview: false };
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

describe("ConsoleEntry", () => {
  it("offers the sign-in when the console has no session", async () => {
    mockFetch(answer(401, { error: "not signed in" }));
    render(<ConsoleEntry />);
    const link = await screen.findByRole("link", { name: "Sign in" });
    expect(link).toHaveAttribute("href", "/oauth/sign-in");
  });

  it("shows a development preview with its commit, also without a sign-in", async () => {
    const commit = "0123456789abcdef0123456789abcdef01234567";
    installation.deployment = { commit, preview: true };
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
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(
      await screen.findByText(
        "You signed out of the console and of your session gateways.",
      ),
    ).toBeVisible();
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
    mockFetch(answer(503, { error: "the identity provider is unavailable" }));
    render(<ConsoleEntry />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The Console Is Unavailable",
    );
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
  });
});
