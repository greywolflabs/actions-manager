vi.mock("./apiClient", () => ({
  __esModule: true,
  default: { post: vi.fn(), get: vi.fn(), delete: vi.fn() },
}));

import apiClient from "./apiClient";
import { createMcpToken, listMcpTokens, revokeMcpToken } from "./mcpToken";

import type { MockedFunction } from "vitest";
const mockPost = apiClient.post as MockedFunction<typeof apiClient.post>;
const mockGet = apiClient.get as MockedFunction<typeof apiClient.get>;
const mockDelete = apiClient.delete as MockedFunction<typeof apiClient.delete>;

const INFO = {
  id: 7,
  label: "laptop",
  access: "drafts" as const,
  created_at: "2026-11-18T00:00:00+00:00",
  expires_at: "2026-11-25T00:00:00+00:00",
};

describe("mcpToken api", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  test("posts the access and label and returns the issued token", async () => {
    const issued = { ...INFO, token: "tok" };
    mockPost.mockResolvedValue({ data: issued });

    expect(await createMcpToken("drafts", "laptop")).toEqual(issued);
    expect(mockPost).toHaveBeenCalledWith("/auth/mcp-token", { access: "drafts", label: "laptop" });
  });

  test("sends no label when none was typed", async () => {
    mockPost.mockResolvedValue({ data: { ...INFO, token: "tok" } });

    await createMcpToken("read", "");

    expect(mockPost).toHaveBeenCalledWith("/auth/mcp-token", { access: "read", label: null });
  });

  test("propagates failure", async () => {
    mockPost.mockRejectedValue(new Error("boom"));

    await expect(createMcpToken("read", "")).rejects.toThrow("boom");
  });

  test("lists the tokens", async () => {
    mockGet.mockResolvedValue({ data: [INFO] });

    expect(await listMcpTokens()).toEqual([INFO]);
    expect(mockGet).toHaveBeenCalledWith("/auth/mcp-tokens");
  });

  test("revokes a token by id", async () => {
    mockDelete.mockResolvedValue({ data: { revoked: true } });

    await revokeMcpToken(7);

    expect(mockDelete).toHaveBeenCalledWith("/auth/mcp-tokens/7");
  });
});
