import React, { useEffect, useRef, useState } from "react";
import config from "../config";
import { Button, Input } from "./ui";
import { CopyButton } from "../utils/copyUtils";
import { errorDetail } from "../api/errorDetail";
import {
  createMcpToken,
  listMcpTokens,
  McpToken,
  McpTokenAccess,
  McpTokenInfo,
  revokeMcpToken,
} from "../api/mcpToken";

const GENERATE_FAILED = "Could not generate a token. Try again.";
const LIST_FAILED = "Could not load your tokens. Reload the page to try again.";
const REVOKE_FAILED = "Could not revoke the token. Try again.";
const TEXT_SECONDARY = "text-text-secondary dark:text-secondary-dark";
const TEXT_PRIMARY = "text-text-primary dark:text-text-primary-dark";

const ACCESS_CHOICES: { value: McpTokenAccess; label: string; description: string }[] = [
  { value: "read", label: "Read only", description: "Projects, repositories, drift and deployment status." },
  { value: "drafts", label: "Save drafts", description: "Also save workflow drafts in ActionsManager." },
  { value: "deploy", label: "Deploy", description: "Also open pull requests that deploy workflows." },
];

const accessLabel = (access: McpTokenAccess): string =>
  ACCESS_CHOICES.find((choice) => choice.value === access)?.label ?? access;

const mergeTokens = (current: McpTokenInfo[], listed: McpTokenInfo[]): McpTokenInfo[] => [
  ...current.filter((token) => !listed.some((entry) => entry.id === token.id)),
  ...listed,
];

// The position keeps the names apart when tokens share a name and creation time.
const revokeLabel = (token: McpTokenInfo, index: number, total: number): string =>
  `Revoke ${token.label ?? "unnamed token"}, created ${new Date(token.created_at).toLocaleString()} ` +
  `(token ${index + 1} of ${total})`;

const failureMessage = (error: unknown, fallback: string): string => {
  const detail = (errorDetail(error) as { detail?: unknown })?.detail;
  return typeof detail === "string" ? detail : fallback;
};

interface TokenListProps {
  tokens: McpTokenInfo[];
  revoking: number | null;
  onRevoke: (id: number) => void;
}

const TokenList: React.FC<TokenListProps> = ({ tokens, revoking, onRevoke }) => {
  if (tokens.length === 0) {
    return <p className={`text-sm ${TEXT_SECONDARY}`}>No MCP tokens yet.</p>;
  }
  return (
    <table className="w-full text-left text-sm" data-testid="mcp-token-list">
      <thead className={`text-xs ${TEXT_SECONDARY}`}>
        <tr>
          <th className="py-1 pr-3 font-medium">Name</th>
          <th className="py-1 pr-3 font-medium">Access</th>
          <th className="py-1 pr-3 font-medium">Created</th>
          <th className="py-1 pr-3 font-medium">Expires</th>
          <th className="py-1 font-medium"><span className="sr-only">Revoke</span></th>
        </tr>
      </thead>
      <tbody className={TEXT_PRIMARY}>
        {tokens.map((token, index) => (
          <tr key={token.id} className="border-t border-gray-200 dark:border-gray-700" data-testid="mcp-token-row">
            <td className="py-2 pr-3">{token.label ?? <span className={TEXT_SECONDARY}>Unnamed</span>}</td>
            <td className="py-2 pr-3">{accessLabel(token.access)}</td>
            <td className="py-2 pr-3">{new Date(token.created_at).toLocaleString()}</td>
            <td className="py-2 pr-3">{new Date(token.expires_at).toLocaleString()}</td>
            <td className="py-2 text-right">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={revoking === token.id}
                onClick={() => onRevoke(token.id)}
                aria-label={revokeLabel(token, index, tokens.length)}
              >
                {revoking === token.id ? "Revoking…" : "Revoke"}
              </Button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
};

const McpAccess: React.FC = () => {
  // Component state only: the token is gone once the user leaves the page.
  const [issued, setIssued] = useState<McpToken | null>(null);
  const [access, setAccess] = useState<McpTokenAccess>("read");
  const [label, setLabel] = useState("");
  const [generating, setGenerating] = useState(false);
  const [tokens, setTokens] = useState<McpTokenInfo[]>([]);
  const [revoking, setRevoking] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Revoked here; a create response that arrives later must not bring one back.
  const revokedIds = useRef<Set<number>>(new Set());

  useEffect(() => {
    let active = true;
    listMcpTokens()
      // Merged, not replaced: a token generated before the list arrived stays listed.
      .then((listed) => { if (active) setTokens((current) => mergeTokens(current, listed)); })
      .catch((err) => { if (active) setError(failureMessage(err, LIST_FAILED)); });
    return () => { active = false; };
  }, []);

  const handleGenerate = async (): Promise<void> => {
    setGenerating(true);
    setError(null);
    try {
      const created = await createMcpToken(access, label.trim());
      if (revokedIds.current.has(created.id)) {
        setGenerating(false);
        return;
      }
      const info: McpTokenInfo = {
        id: created.id,
        label: created.label,
        access: created.access,
        created_at: created.created_at,
        expires_at: created.expires_at,
      };
      setIssued(created);
      // The list may already hold it, if it loaded after the token was created.
      setTokens((current) => [info, ...current.filter((token) => token.id !== info.id)]);
      setLabel("");
    } catch (err) {
      setError(failureMessage(err, GENERATE_FAILED));
    }
    setGenerating(false);
  };

  const handleRevoke = async (id: number): Promise<void> => {
    setRevoking(id);
    setError(null);
    try {
      await revokeMcpToken(id);
      revokedIds.current.add(id);
      setTokens((current) => current.filter((token) => token.id !== id));
      setIssued((current) => (current?.id === id ? null : current));
    } catch (err) {
      setError(failureMessage(err, REVOKE_FAILED));
    }
    setRevoking(null);
  };

  const command =
    `claude mcp add --transport http actionsmanager ${config.BACKEND_URL ?? ""}/mcp ` +
    `--header "Authorization: Bearer ${issued?.token ?? "<token>"}"`;

  return (
    <div className="max-w-3xl space-y-6">
      <div>
        <h1 className={`text-xl font-semibold ${TEXT_PRIMARY} mb-2`}>MCP Access</h1>
        <p className={`text-sm ${TEXT_SECONDARY}`}>
          Connect Claude, GitHub Copilot or another MCP client to ActionsManager. The client acts as
          you, with your project permissions, and only as far as its token allows: it can read the
          projects, repositories and drift you can see, and with more access save workflow drafts and
          open pull requests that deploy them. Nothing reaches a branch until someone merges one of
          those pull requests.
        </p>
      </div>

      <fieldset className="space-y-2">
        <legend className={`text-sm font-medium ${TEXT_PRIMARY} mb-1`}>Access</legend>
        {ACCESS_CHOICES.map((choice) => (
          <div key={choice.value} className="flex items-start gap-2 text-sm">
            <input
              id={`mcp-access-${choice.value}`}
              type="radio"
              name="mcp-access"
              value={choice.value}
              checked={access === choice.value}
              onChange={() => setAccess(choice.value)}
              aria-describedby={`mcp-access-${choice.value}-description`}
              className="mt-1"
            />
            <div>
              <label htmlFor={`mcp-access-${choice.value}`} className={`font-medium ${TEXT_PRIMARY}`}>
                {choice.label}
              </label>
              <p id={`mcp-access-${choice.value}-description`} className={`text-xs ${TEXT_SECONDARY}`}>
                {choice.description}
              </p>
            </div>
          </div>
        ))}
      </fieldset>

      <div className="space-y-1">
        <label htmlFor="mcp-token-label" className={`block text-sm font-medium ${TEXT_PRIMARY}`}>
          Name <span className={`font-normal ${TEXT_SECONDARY}`}>(optional)</span>
        </label>
        <Input
          id="mcp-token-label"
          value={label}
          maxLength={100}
          placeholder="Claude Code on my laptop"
          onChange={(event) => setLabel(event.target.value)}
        />
      </div>

      <div className="flex items-center gap-3">
        <Button type="button" onClick={() => { void handleGenerate(); }} disabled={generating} data-testid="mcp-generate">
          {generating ? "Generating…" : "Generate token"}
        </Button>
        {error && (
          <output aria-live="polite" className="text-sm text-red-600 dark:text-red-400">
            {error}
          </output>
        )}
      </div>

      {issued && (
        <div className="space-y-2" data-testid="mcp-token">
          <label htmlFor="mcp-token-value" className={`block text-sm font-medium ${TEXT_PRIMARY}`}>
            Token ({accessLabel(issued.access)})
          </label>
          <div className="flex items-center gap-2">
            <Input id="mcp-token-value" readOnly value={issued.token} className="font-mono" />
            <CopyButton textToCopy={issued.token} title="Copy token" />
          </div>
          <p className={`text-xs ${TEXT_SECONDARY}`}>
            Copy it now: it is shown only once. It expires on{" "}
            {new Date(issued.expires_at).toLocaleString()}. Signing out of this browser does not
            revoke it; revoke it below.
          </p>
        </div>
      )}

      <div className="space-y-2">
        <p className={`text-sm font-medium ${TEXT_PRIMARY}`}>Claude Code</p>
        <div className="flex items-start gap-2">
          <code className="block flex-1 break-all rounded-md bg-gray-100 p-3 text-xs dark:bg-gray-800" data-testid="mcp-command">
            {command}
          </code>
          <CopyButton textToCopy={command} title="Copy command" />
        </div>
      </div>

      <div className="space-y-2">
        <h2 className={`text-sm font-medium ${TEXT_PRIMARY}`}>Your tokens</h2>
        <TokenList tokens={tokens} revoking={revoking} onRevoke={(id) => { void handleRevoke(id); }} />
      </div>
    </div>
  );
};

export default McpAccess;
