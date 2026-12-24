// @vitest-environment jsdom
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  demo: true,
  router: { push: vi.fn() },
  api: { register: vi.fn() },
  auth: { get: vi.fn(), set: vi.fn() },
}));

vi.mock("next/navigation", () => ({ useRouter: () => mocks.router }));
vi.mock("@/lib/api", () => ({
  api: mocks.api,
  auth: mocks.auth,
  get IS_DEMO() {
    return mocks.demo;
  },
}));

import { Start } from "./Start";

beforeEach(() => {
  vi.clearAllMocks();
  mocks.demo = true;
});

describe("the way in", () => {
  it("asks for an account outside the demo", () => {
    mocks.demo = false;
    render(<Start />);
    expect(screen.getByRole("link", { name: "Start an interview" })).toHaveAttribute("href", "/login");
  });

  it("in the demo, goes straight in as a guest", async () => {
    mocks.api.register.mockResolvedValue("tokens");
    render(<Start />);
    await userEvent.click(screen.getByRole("button", { name: "Start an interview" }));
    await waitFor(() => expect(mocks.router.push).toHaveBeenCalledWith("/sessions"));
    expect(mocks.auth.set).toHaveBeenCalledWith("tokens");
  });

  it("does not make a second account for somebody who already has one", async () => {
    mocks.auth.get.mockReturnValue("tokens");
    render(<Start />);
    await userEvent.click(screen.getByRole("button", { name: "Start an interview" }));
    await waitFor(() => expect(mocks.router.push).toHaveBeenCalledWith("/sessions"));
    expect(mocks.api.register).not.toHaveBeenCalled();
  });
});
