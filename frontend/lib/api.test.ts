import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, api, auth, streamQuestion } from "./api";
import type { TokenPair } from "./schemas";

const ORIGINAL: TokenPair = {
  access_token: "access-old",
  refresh_token: "refresh-old",
  token_type: "bearer",
  expires_in: 1800,
};

const ROTATED: TokenPair = {
  access_token: "access-new",
  refresh_token: "refresh-new",
  token_type: "bearer",
  expires_in: 1800,
};

const USER = {
  id: "1c08679e-a87e-482f-b205-a2b9ced4fbd7",
  email: "rodrigo@example.com",
  display_name: "Rodrigo",
  created_at: "2026-08-31T00:00:00Z",
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

describe("rotating browser session", () => {
  beforeEach(() => auth.clear());
  afterEach(() => vi.unstubAllGlobals());

  it("keeps both halves of the token pair", () => {
    auth.set(ORIGINAL);
    expect(auth.get()).toBe("access-old");
    expect(auth.getRefresh()).toBe("refresh-old");
  });

  it("refreshes once after a 401 and retries with the rotated access token", async () => {
    auth.set(ORIGINAL);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json({ detail: "expired" }, 401))
      .mockResolvedValueOnce(json(ROTATED))
      .mockResolvedValueOnce(json(USER));
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.me()).resolves.toEqual(USER);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(String(fetchMock.mock.calls[1]?.[0]).endsWith("/auth/refresh")).toBe(true);
    expect(auth.get()).toBe("access-new");
    expect(auth.getRefresh()).toBe("refresh-new");
  });

  it("collapses concurrent 401s into one refresh request", async () => {
    auth.set(ORIGINAL);
    let release!: (response: Response) => void;
    const pendingRefresh = new Promise<Response>((resolve) => {
      release = resolve;
    });
    let refreshCalls = 0;

    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/refresh")) {
        refreshCalls += 1;
        return pendingRefresh;
      }
      const supplied = new Headers(init?.headers).get("Authorization");
      return supplied === "Bearer access-new" ? json(USER) : json({ detail: "expired" }, 401);
    });
    vi.stubGlobal("fetch", fetchMock);

    const first = api.me();
    const second = api.me();
    await vi.waitFor(() => expect(refreshCalls).toBe(1));
    release(json(ROTATED));

    await expect(Promise.all([first, second])).resolves.toEqual([USER, USER]);
    expect(refreshCalls).toBe(1);
  });

  it("clears the session when rotation is rejected", async () => {
    auth.set(ORIGINAL);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(json({ detail: "expired" }, 401))
        .mockResolvedValueOnce(json({ detail: "replayed" }, 401)),
    );

    await expect(api.me()).rejects.toBeInstanceOf(ApiError);
    expect(auth.get()).toBeNull();
    expect(auth.getRefresh()).toBeNull();
  });
});

describe("losing the connection", () => {
  beforeEach(() => auth.set(ORIGINAL));
  afterEach(() => {
    vi.unstubAllGlobals();
    auth.clear();
  });

  it("doesn't sign you out when it is the refresh that was lost", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(json({ detail: "expired" }, 401))
        .mockRejectedValueOnce(new TypeError("Failed to fetch")),
    );
    await expect(api.me()).rejects.toThrow("Failed to fetch");
    expect(auth.getRefresh()).toBe("refresh-old");
  });

  const frame = (event: string, data: unknown) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

  /** A question that arrives in these frames, and then breaks or just ends. */
  function question(frames: string[], breaks: boolean) {
    const encoder = new TextEncoder();
    let next = 0;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (next < frames.length) controller.enqueue(encoder.encode(frames[next++]));
        else if (breaks) controller.error(new TypeError("network error"));
        else controller.close();
      },
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
  }

  const handlers = () => ({ onToken: vi.fn(), onDone: vi.fn(), onError: vi.fn() });

  it.each([
    ["never answers", null, "The connection was lost."],
    ["breaks halfway", true, "The connection was lost."],
    ["ends without the end", false, "The question stopped halfway."],
  ])("says so once when the stream %s", async (_name, breaks, message) => {
    if (breaks === null) vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    else question([frame("start", { index: 0 }), frame("token", { text: "Walk " })], breaks);
    const h = handlers();
    await streamQuestion("s", h);
    expect(h.onError.mock.calls).toEqual([[message, true]]);
    expect(h.onDone).not.toHaveBeenCalled();
  });

  it("says nothing after the question has arrived whole", async () => {
    question([frame("done", { index: 0, content: "Why?", cost_usd: 0 })], true);
    const h = handlers();
    await streamQuestion("s", h);
    expect(h.onDone).toHaveBeenCalledOnce();
    expect(h.onError).not.toHaveBeenCalled();
  });

  it("says nothing to someone who left", async () => {
    const controller = new AbortController();
    question([frame("start", { index: 0 })], true);
    const h = handlers();
    const reading = streamQuestion("s", h, controller.signal);
    controller.abort();
    await reading;
    expect(h.onError).not.toHaveBeenCalled();
  });
});

describe("creating a session", () => {
  const SUMMARY = {
    id: "5d0f1d3e-6f43-4a51-9d0e-2b8c3a1f9e77",
    role_title: "Backend Engineer",
    seniority: "mid",
    focus_areas: [],
    status: "active",
    cost_usd: 0,
    created_at: "2026-11-10T00:00:00Z",
    completed_at: null,
  };

  beforeEach(() => auth.set(ORIGINAL));
  afterEach(() => {
    vi.unstubAllGlobals();
    auth.clear();
  });

  const sentBody = (fetchMock: ReturnType<typeof vi.fn>) =>
    JSON.parse(String((fetchMock.mock.calls[0]?.[1] as RequestInit).body));

  it("sends the job description trimmed", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(json(SUMMARY, 201));
    vi.stubGlobal("fetch", fetchMock);

    await api.createSession("Backend Engineer", [], "mid", "  - PostgreSQL migrations\n");

    expect(sentBody(fetchMock).job_description).toBe("- PostgreSQL migrations");
  });

  it("leaves a blank job description out of the request", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(json(SUMMARY, 201));
    vi.stubGlobal("fetch", fetchMock);

    await api.createSession("Backend Engineer", [], "mid", " \n ");

    expect(sentBody(fetchMock)).not.toHaveProperty("job_description");
  });
});
