vi.mock("../api/mcpToken", () => ({
  createMcpToken: vi.fn(),
  listMcpTokens: vi.fn(),
  revokeMcpToken: vi.fn(),
}));

import React from "react";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import McpAccess from "./McpAccess";
import { createMcpToken, listMcpTokens, revokeMcpToken } from "../api/mcpToken";

import type { MockedFunction } from "vitest";
const mockCreate = createMcpToken as MockedFunction<typeof createMcpToken>;
const mockList = listMcpTokens as MockedFunction<typeof listMcpTokens>;
const mockRevoke = revokeMcpToken as MockedFunction<typeof revokeMcpToken>;

const EXISTING = {
  id: 3,
  label: "CI laptop",
  access: "drafts" as const,
  created_at: "2026-11-17T06:00:00+00:00",
  expires_at: "2026-11-24T06:00:00+00:00",
};
const ISSUED = {
  id: 9,
  label: null,
  access: "read" as const,
  created_at: "2026-11-18T06:00:00+00:00",
  expires_at: "2026-11-25T06:00:00+00:00",
  token: "issued-token-value",
};

const ROW = "mcp-token-row";
const NETWORK_ERROR = "Network Error";
const rows = () => screen.queryAllByTestId(ROW);

describe("McpAccess", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockList.mockResolvedValue([]);
  });

  test("shows no token until one is generated", async () => {
    render(<McpAccess />);

    expect(await screen.findByText("No MCP tokens yet.")).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-token")).not.toBeInTheDocument();
    expect(screen.getByTestId("mcp-command")).toHaveTextContent("Bearer <token>");
    expect(mockCreate).not.toHaveBeenCalled();
  });

  test("says the client can save drafts and open pull requests, as far as its token allows", () => {
    render(<McpAccess />);

    const intro = screen.getByText(/The client acts as you/);
    expect(intro).toHaveTextContent("save workflow drafts");
    expect(intro).toHaveTextContent("open pull requests");
    expect(intro).toHaveTextContent("as far as its token allows");
  });

  test("lists the user's tokens on load", async () => {
    mockList.mockResolvedValue([EXISTING]);
    render(<McpAccess />);

    const row = await screen.findByTestId(ROW);
    expect(row).toHaveTextContent("CI laptop");
    expect(row).toHaveTextContent("Save drafts");
  });

  test("a token is read only unless another access is picked", async () => {
    mockCreate.mockResolvedValue(ISSUED);
    render(<McpAccess />);

    expect(screen.getByRole("radio", { name: /^Read only/ })).toBeChecked();
    fireEvent.click(screen.getByTestId("mcp-generate"));

    await screen.findByDisplayValue(ISSUED.token);
    expect(mockCreate).toHaveBeenCalledWith("read", "");
  });

  test("sends the picked access and name", async () => {
    mockCreate.mockResolvedValue({ ...ISSUED, access: "deploy", label: "Copilot" });
    render(<McpAccess />);

    fireEvent.click(screen.getByRole("radio", { name: /^Deploy/ }));
    fireEvent.change(screen.getByLabelText(/Name/), { target: { value: "  Copilot " } });
    fireEvent.click(screen.getByTestId("mcp-generate"));

    await screen.findByDisplayValue(ISSUED.token);
    expect(mockCreate).toHaveBeenCalledWith("deploy", "Copilot");
    expect(screen.getByLabelText(/Name/)).toHaveValue("");
  });

  test("a generated token, its expiry, the command and its list row render without a reload", async () => {
    mockList.mockResolvedValue([EXISTING]);
    mockCreate.mockResolvedValue(ISSUED);
    render(<McpAccess />);
    await screen.findByTestId(ROW);

    fireEvent.click(screen.getByTestId("mcp-generate"));

    expect(await screen.findByDisplayValue(ISSUED.token)).toBeInTheDocument();
    expect(screen.getByTestId("mcp-token")).toHaveTextContent(
      new Date(ISSUED.expires_at).toLocaleString(),
    );
    expect(screen.getByTestId("mcp-command")).toHaveTextContent(`Bearer ${ISSUED.token}`);
    expect(screen.getByTestId("mcp-command")).toHaveTextContent("/mcp");
    expect(rows()).toHaveLength(2);
    expect(rows()[0]).toHaveTextContent("Unnamed");
    expect(screen.getByTestId("mcp-token-list")).not.toHaveTextContent(ISSUED.token);
  });

  test("revoking removes the row, and the shown token if it was that one, without a reload", async () => {
    mockList.mockResolvedValue([EXISTING]);
    mockCreate.mockResolvedValue(ISSUED);
    mockRevoke.mockResolvedValue();
    render(<McpAccess />);
    await screen.findByTestId(ROW);
    fireEvent.click(screen.getByTestId("mcp-generate"));
    await screen.findByDisplayValue(ISSUED.token);

    fireEvent.click(within(rows()[0]).getByRole("button", { name: /Revoke unnamed token/ }));

    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(mockRevoke).toHaveBeenCalledWith(ISSUED.id);
    expect(rows()[0]).toHaveTextContent("CI laptop");
    expect(screen.queryByTestId("mcp-token")).not.toBeInTheDocument();
  });

  test("keeps the row and says so when revoking fails", async () => {
    mockList.mockResolvedValue([EXISTING]);
    mockRevoke.mockRejectedValue(new Error(NETWORK_ERROR));
    render(<McpAccess />);

    fireEvent.click(await screen.findByRole("button", { name: /Revoke CI laptop/ }));

    expect(await screen.findByText("Could not revoke the token. Try again.")).toBeInTheDocument();
    expect(rows()).toHaveLength(1);
  });

  test("a token generated before the list arrives stays listed", async () => {
    let finishList: (tokens: typeof EXISTING[]) => void = () => undefined;
    mockList.mockReturnValue(new Promise((resolve) => { finishList = resolve; }));
    mockCreate.mockResolvedValue(ISSUED);
    render(<McpAccess />);

    fireEvent.click(screen.getByTestId("mcp-generate"));
    await screen.findByDisplayValue(ISSUED.token);
    finishList([EXISTING]);

    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(rows()[0]).toHaveTextContent("Unnamed");
    expect(rows()[1]).toHaveTextContent("CI laptop");
  });

  test("a token the list already holds is not listed twice once its creation returns", async () => {
    let finishCreate: (token: typeof ISSUED) => void = () => undefined;
    mockCreate.mockReturnValue(new Promise((resolve) => { finishCreate = resolve; }));
    const issuedInfo = {
      id: ISSUED.id,
      label: ISSUED.label,
      access: ISSUED.access,
      created_at: ISSUED.created_at,
      expires_at: ISSUED.expires_at,
    };
    mockList.mockResolvedValue([issuedInfo]);
    render(<McpAccess />);

    fireEvent.click(screen.getByTestId("mcp-generate"));
    await waitFor(() => expect(rows()).toHaveLength(1));
    finishCreate(ISSUED);

    await screen.findByDisplayValue(ISSUED.token);
    expect(rows()).toHaveLength(1);
  });

  test("a token revoked before its creation returns stays gone", async () => {
    let finishCreate: (token: typeof ISSUED) => void = () => undefined;
    mockCreate.mockReturnValue(new Promise((resolve) => { finishCreate = resolve; }));
    mockList.mockResolvedValue([{ ...EXISTING, id: ISSUED.id, label: null }]);
    mockRevoke.mockResolvedValue();
    render(<McpAccess />);

    fireEvent.click(screen.getByTestId("mcp-generate"));
    fireEvent.click(await screen.findByRole("button", { name: /Revoke unnamed token/ }));
    await waitFor(() => expect(rows()).toHaveLength(0));
    finishCreate(ISSUED);

    await waitFor(() => expect(screen.getByTestId("mcp-generate")).toBeEnabled());
    expect(rows()).toHaveLength(0);
    expect(screen.queryByTestId("mcp-token")).not.toBeInTheDocument();
  });

  test("revoke buttons have distinct names even for tokens with the same name and time", async () => {
    mockList.mockResolvedValue([EXISTING, { ...EXISTING, id: 4 }]);
    render(<McpAccess />);

    const created = new Date(EXISTING.created_at).toLocaleString();
    expect(
      await screen.findByRole("button", { name: `Revoke CI laptop, created ${created} (token 1 of 2)` }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Revoke CI laptop, created ${created} (token 2 of 2)` })).toBeInTheDocument();
  });

  test("says so when the list cannot load", async () => {
    mockList.mockRejectedValue(new Error(NETWORK_ERROR));
    render(<McpAccess />);

    expect(await screen.findByText(/Could not load your tokens/)).toBeInTheDocument();
  });

  test("shows the server's reason when the list is refused", async () => {
    mockList.mockRejectedValue({ response: { data: { detail: "Sign out and sign in again to manage MCP tokens." } } });
    render(<McpAccess />);

    expect(await screen.findByText(/sign in again/i)).toBeInTheDocument();
  });

  test("shows the server's reason when generating fails", async () => {
    mockCreate.mockRejectedValue({
      response: { data: { detail: "Too many requests. Please wait a moment and try again." } },
    });
    render(<McpAccess />);

    fireEvent.click(screen.getByTestId("mcp-generate"));

    expect(await screen.findByText(/too many requests/i)).toBeInTheDocument();
    expect(screen.queryByTestId("mcp-token")).not.toBeInTheDocument();
  });

  test("falls back to a generic message without a server reason", async () => {
    mockCreate.mockRejectedValue(new Error(NETWORK_ERROR));
    render(<McpAccess />);

    fireEvent.click(screen.getByTestId("mcp-generate"));

    expect(await screen.findByText("Could not generate a token. Try again.")).toBeInTheDocument();
  });
});
