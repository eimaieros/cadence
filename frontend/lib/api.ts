import { SseParser } from "./sse";
import { createDemoFetch } from "./demo/server";
import type { z } from "zod";
import {
  CostSchema,
  SessionDetailSchema,
  SessionSummarySchema,
  StreamDoneSchema,
  StreamErrorSchema,
  StreamTokenSchema,
  TokenPairSchema,
  UserSchema,
  type Seniority,
  type TokenPair,
} from "./schemas";

const BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/* The demo build swaps the network for lib/demo/server.ts. The flag is inlined
   when building, so a normal build has none of it. */
const DEMO = process.env.NEXT_PUBLIC_DEMO === "1";
export const IS_DEMO = DEMO;
/* Mirrors JOB_DESCRIPTION_MAX_CHARS in backend/app/schemas.py. */
export const JOB_DESCRIPTION_MAX_CHARS = 12_000;
const http: typeof fetch = DEMO
  ? createDemoFetch(BASE)
  : (input, init) => fetch(input, init);

const ACCESS_KEY = "cadence.access";
const REFRESH_KEY = "cadence.refresh";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/* sessionStorage, not localStorage: the tokens go when the tab does. */
let memoryAccess: string | null = null;
let memoryRefresh: string | null = null;

export const auth = {
  set(tokens: TokenPair) {
    memoryAccess = tokens.access_token;
    memoryRefresh = tokens.refresh_token;
    if (typeof window !== "undefined") {
      sessionStorage.setItem(ACCESS_KEY, tokens.access_token);
      sessionStorage.setItem(REFRESH_KEY, tokens.refresh_token);
    }
  },
  get(): string | null {
    if (memoryAccess) return memoryAccess;
    if (typeof window === "undefined") return null;
    memoryAccess = sessionStorage.getItem(ACCESS_KEY);
    return memoryAccess;
  },
  getRefresh(): string | null {
    if (memoryRefresh) return memoryRefresh;
    if (typeof window === "undefined") return null;
    memoryRefresh = sessionStorage.getItem(REFRESH_KEY);
    return memoryRefresh;
  },
  clear() {
    memoryAccess = null;
    memoryRefresh = null;
    if (typeof window !== "undefined") {
      sessionStorage.removeItem(ACCESS_KEY);
      sessionStorage.removeItem(REFRESH_KEY);
    }
  },
};

function headers(json = true, existing?: HeadersInit): Headers {
  const h = new Headers(existing);
  if (json && !h.has("Content-Type")) h.set("Content-Type", "application/json");
  const token = auth.get();
  if (token) h.set("Authorization", `Bearer ${token}`);
  return h;
}

let refreshInFlight: Promise<boolean> | null = null;

async function refreshSession(): Promise<boolean> {
  if (refreshInFlight) return refreshInFlight;
  const refresh = auth.getRefresh();
  if (!refresh) return false;

  refreshInFlight = (async () => {
    // No connection is not a refused token: that throws, and nobody is signed out.
    const res = await http(`${BASE}/auth/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refresh }),
    });
    const tokens = res.ok ? TokenPairSchema.safeParse(await res.json()) : null;
    if (tokens?.success) auth.set(tokens.data);
    else if (tokens || res.status < 500) auth.clear();
    return tokens?.success ?? false;
  })().finally(() => {
    refreshInFlight = null;
  });
  return refreshInFlight;
}

async function fetchWithAuth(
  path: string,
  init: RequestInit = {},
  json = true,
): Promise<Response> {
  const accessUsed = auth.get();
  const send = () =>
    http(`${BASE}${path}`, { ...init, headers: headers(json, init.headers) });
  let res = await send();

  const sessionEndpoint = !new Set([
    "/auth/register",
    "/auth/login",
    "/auth/refresh",
    "/auth/logout",
  ]).has(path);
  if (res.status === 401 && sessionEndpoint) {
    // Another request may have refreshed them while this one was on its way.
    const accessNow = auth.get();
    const recovered =
      accessNow !== null && accessNow !== accessUsed ? true : await refreshSession();
    if (recovered) res = await send();
  }
  return res;
}

async function request<T extends z.ZodTypeAny>(
  path: string,
  schema: T,
  init?: RequestInit,
): Promise<z.infer<T>> {
  const res = await fetchWithAuth(path, init);

  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* non-JSON error body; the status text will do */
    }
    throw new ApiError(detail, res.status);
  }

  if (res.status === 204) return undefined as z.infer<T>;
  return schema.parse(await res.json());
}

export const api = {
  register: (email: string, password: string, display_name: string) =>
    request("/auth/register", TokenPairSchema, {
      method: "POST",
      body: JSON.stringify({ email, password, display_name }),
    }),

  login: (email: string, password: string) =>
    request("/auth/login", TokenPairSchema, {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),

  logout: async () => {
    const refresh = auth.getRefresh();
    if (!refresh) return;
    await http(`${BASE}/auth/logout`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refresh }),
    });
  },

  me: () => request("/auth/me", UserSchema),

  listSessions: () => request("/sessions", SessionSummarySchema.array()),

  getSession: (id: string) => request(`/sessions/${id}`, SessionDetailSchema),

  createSession: (
    role_title: string,
    focus_areas: string[],
    seniority: Seniority,
    job_description?: string,
  ) =>
    request("/sessions", SessionSummarySchema, {
      method: "POST",
      // Left out entirely when blank, so the server stores nothing for it.
      body: JSON.stringify({
        role_title,
        focus_areas,
        seniority,
        ...(job_description?.trim() ? { job_description: job_description.trim() } : {}),
      }),
    }),

  deleteSession: async (id: string) => {
    const res = await fetchWithAuth(`/sessions/${id}`, { method: "DELETE" });
    if (!res.ok) throw new ApiError("Could not delete that session", res.status);
  },

  submitAnswer: (id: string, content: string) =>
    request(`/sessions/${id}/answers`, SessionDetailSchema.shape.turns.element, {
      method: "POST",
      body: JSON.stringify({ content }),
    }),

  complete: (id: string) =>
    request(`/sessions/${id}/complete`, SessionDetailSchema.shape.scorecard.unwrap(), {
      method: "POST",
    }),

  cost: (id: string) => request(`/sessions/${id}/cost`, CostSchema),
};

/* ------------------------------------------------------------------------
   Streaming. `fetch` rather than `EventSource`, which can't send the token in
   a header. Aborting the signal closes the connection, and the server stops.
   ------------------------------------------------------------------------ */

export interface StreamHandlers {
  onToken: (text: string) => void;
  onDone: (payload: { index: number; content: string; cost_usd: number }) => void;
  /** `again`: asking once more may work. */
  onError: (detail: string, again: boolean) => void;
}

/** Ends with one `onDone` or one `onError`, whatever happens to the connection.
    With neither if the caller aborts. */
export async function streamQuestion(
  sessionId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let over = false;
  const once: StreamHandlers = {
    onToken: (text) => !over && handlers.onToken(text),
    onDone: (payload) => {
      if (over) return;
      over = true;
      handlers.onDone(payload);
    },
    onError: (detail, again) => {
      if (over || signal?.aborted) return;
      over = true;
      handlers.onError(detail, again);
    },
  };
  try {
    await readQuestion(sessionId, once, signal);
    once.onError("The question stopped halfway.", true);
  } catch {
    once.onError("The connection was lost.", true);
  }
}

async function readQuestion(
  sessionId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetchWithAuth(
    `/sessions/${sessionId}/stream`,
    { method: "POST", signal },
    false,
  );

  if (!res.ok || !res.body) {
    let detail = "The interviewer is unavailable right now.";
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* keep the default */
    }
    handlers.onError(detail, res.status === 429 || res.status >= 500);
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  const sse = new SseParser();

  const deliver = (e: { event: string; data: string }) => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(e.data);
    } catch {
      return;
    }

    if (e.event === "token") {
      const r = StreamTokenSchema.safeParse(parsed);
      if (r.success) handlers.onToken(r.data.text);
    } else if (e.event === "done") {
      const r = StreamDoneSchema.safeParse(parsed);
      if (r.success) handlers.onDone(r.data);
    } else if (e.event === "error") {
      const r = StreamErrorSchema.safeParse(parsed);
      handlers.onError(r.success ? r.data.detail : "The interviewer stopped unexpectedly.", true);
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    // stream: an accented letter can be cut in two between chunks.
    for (const e of sse.push(decoder.decode(value, { stream: true }))) deliver(e);
  }
  for (const e of sse.push(decoder.decode())) deliver(e);
  for (const e of sse.flush()) deliver(e);
}
