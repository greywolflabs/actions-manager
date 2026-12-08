import apiClient from "./apiClient";

/** What an MCP token may do; each level includes the ones before it (#2495). */
export type McpTokenAccess = "read" | "drafts" | "deploy";

export interface McpTokenInfo {
  id: number;
  label: string | null;
  access: McpTokenAccess;
  created_at: string;
  expires_at: string;
}

export interface McpToken extends McpTokenInfo {
  token: string;
}

/** A new session token for an MCP client (#2485). The server returns it once
 *  and keeps only its hash, so the caller must not store it. Throws on failure. */
export const createMcpToken = async (access: McpTokenAccess, label: string): Promise<McpToken> => {
  const response = await apiClient.post<McpToken>("/auth/mcp-token", { access, label: label || null });
  return response.data;
};

/** The signed-in user's MCP tokens that still work, newest first, without the tokens themselves. */
export const listMcpTokens = async (): Promise<McpTokenInfo[]> => {
  const response = await apiClient.get<McpTokenInfo[]>("/auth/mcp-tokens");
  return response.data;
};

export const revokeMcpToken = async (id: number): Promise<void> => {
  await apiClient.delete(`/auth/mcp-tokens/${id}`);
};
