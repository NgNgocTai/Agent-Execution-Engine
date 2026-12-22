import { useEffect, useRef, useState } from "react";
import { approveAction } from "../lib/api";
import { decideRun, getApprovalInbox, type InboxApproval } from "../lib/runs";

interface Props { enabled: boolean; refreshKey: string; onOpen: (conversationId: string) => void }

const POLL_MS = 15000;

function minutesLeft(expiresAt: string, now: number): number {
  // Server times are naive UTC.
  const at = Date.parse(expiresAt.endsWith("Z") || expiresAt.includes("+") ? expiresAt : expiresAt + "Z");
  return Math.max(0, Math.round((at - now) / 60000));
}

const BLOCKED = { scope: "outside your scope", self_approval: "your own request: another approver must decide" };

function measured(item: InboxApproval): string {
  return Object.entries(item.approval.metrics ?? {}).filter(([, value]) => ["number", "string"].includes(typeof value)).map(([name, value]) => `${name} ${value}`).join(" · ");
}

/**
 * Live approvals in the caller's conversations and scope. A request from somebody
 * else's conversation cannot be opened, so it is decided here from its command and measurements.
 */
export default function ApprovalInbox({ enabled, refreshKey, onOpen }: Props) {
  const [items, setItems] = useState<InboxApproval[]>([]);
  const [error, setError] = useState("");
  const [now, setNow] = useState(() => Date.now());
  const [reload, setReload] = useState(0);
  const [deciding, setDeciding] = useState<number | null>(null);
  const generation = useRef(0);

  useEffect(() => {
    if (!enabled) { setItems([]); return; }
    const controller = new AbortController();
    const load = () => {
      const view = ++generation.current;
      getApprovalInbox(controller.signal)
        .then(result => { if (view === generation.current) { setItems(result.approvals); setError(""); setNow(Date.now()); } })
        .catch(failure => { if (view === generation.current && !controller.signal.aborted) setError((failure as Error).message); });
    };
    load();
    const timer = window.setInterval(load, POLL_MS);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [enabled, refreshKey, reload]);

  const decide = async (item: InboxApproval, approved: boolean) => {
    setDeciding(item.id);
    try {
      if (item.run_id) await decideRun(item.run_id, item.call_id, approved);
      else {
        const response = await approveAction(item.conversation_id, item.call_id, approved);
        if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || `Request failed (HTTP ${response.status})`);
        await response.text();
      }
      setReload(value => value + 1);
    } catch (failure) { setError((failure as Error).message); }
    finally { setDeciding(null); }
  };

  if (!enabled || (items.length === 0 && !error)) return null;
  return <details className="shrink-0 border-b border-[#e2e2e2] bg-[#fff8e6] px-6 py-2 text-xs" open>
    <summary className="cursor-pointer font-bold text-amber-800">Approvals waiting ({items.length})</summary>
    {error && <p role="alert" className="text-red-700 my-1">{error}</p>}
    <ul aria-label="Approval inbox" className="max-w-[800px] mx-auto my-2 divide-y divide-amber-100">
      {items.map(item => <li key={item.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1.5">
        <span className="font-bold">{item.approval.action ?? item.tool_name}</span>
        <span className="font-mono">{item.approval.host}{item.approval.service ? ` / ${item.approval.service}` : ""}</span>
        <span className="text-[#727687] truncate max-w-[220px]" title={item.conversation_title ?? ""}>{item.can_open === false ? `requested by ${item.approval.requested_by ?? "unknown"}` : item.conversation_title ?? item.conversation_id.slice(0, 8)}</span>
        <span className={minutesLeft(item.expires_at, now) <= 1 ? "text-red-700" : "text-[#727687]"}>expires in {minutesLeft(item.expires_at, now)} min</span>
        {!item.actionable && <span className="text-red-700">{BLOCKED[item.blocked_reason ?? "scope"]}</span>}
        {item.can_open !== false
          ? <button className="ml-auto border rounded px-2 py-0.5 bg-white hover:bg-amber-50" onClick={() => onOpen(item.conversation_id)}>Open</button>
          : <>
            {item.actionable && <span className="ml-auto flex gap-2">
              <button className="rounded px-2 py-0.5 bg-amber-600 text-white font-bold hover:bg-amber-700 disabled:opacity-50" disabled={deciding !== null} onClick={() => void decide(item, true)}>Approve</button>
              <button className="border rounded px-2 py-0.5 bg-white hover:bg-amber-50 disabled:opacity-50" disabled={deciding !== null} onClick={() => void decide(item, false)}>Reject</button>
            </span>}
            <code className="basis-full bg-white border border-amber-200 rounded px-2 py-1 overflow-x-auto">{item.approval.command}</code>
            {measured(item) && <span className="basis-full text-[#727687]">measured before the request: {measured(item)}</span>}
          </>}
      </li>)}
    </ul>
  </details>;
}
