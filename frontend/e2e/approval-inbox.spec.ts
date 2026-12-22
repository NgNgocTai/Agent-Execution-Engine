import { test, expect, type Page } from "@playwright/test";

const soon = new Date(Date.now() + 4 * 60000).toISOString().replace("Z", "");
const ITEMS = [
  { id: 1, conversation_id: "conv-x", conversation_title: "Restart api on node-a", run_id: "run-x", call_id: "c1", tool_name: "node_health_remediate",
    approval: { host: "node-a", service: "api", action: "restart_service", command: "docker restart api" }, expires_at: soon, actionable: true },
  { id: 2, conversation_id: "conv-y", conversation_title: "Other site", run_id: null, call_id: "c2", tool_name: "node_health_remediate",
    approval: { host: "node-z", service: "api", action: "restart_service" }, expires_at: soon, actionable: false },
];

async function fixture(page: Page, roles: string[]) {
  const opened: string[] = [];
  let inboxCalls = 0;
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/api/config") return json({ providers: ["mock"], actor: { subject: "alice", roles } });
    if (path === "/api/conversations") return json({ conversations: [] });
    if (path === "/api/runs/options") return json({ skills: [{ name: "auto", kind: "auto", description: "" }], providers: [] });
    if (path === "/api/approvals/pending") { inboxCalls++; return json({ approvals: ITEMS }); }
    if (path.endsWith("/messages")) { opened.push(path.split("/")[3]); return json({ conversation_id: "conv-x", provider: "mock", messages: [{ role: "user", content: "Restart api" }], pending_approvals: [] }); }
    if (path.endsWith("/runs") && path.includes("/conversations/")) return json({ runs: [] });
    return json({ detail: "Fixture endpoint not found" }, 404);
  });
  return { opened, inboxCalls: () => inboxCalls };
}

test("an approver sees live approvals with scope and expiry and can open one", async ({ page }) => {
  const backend = await fixture(page, ["approver"]);
  await page.goto("/");
  const inbox = page.getByLabel("Approval inbox");
  await expect(page.getByText("Approvals waiting (2)")).toBeVisible();
  await expect(inbox).toContainText("node-a / api");
  await expect(inbox).toContainText(/expires in [34] min/);
  await expect(inbox.locator("li").nth(1)).toContainText("outside your scope");
  await expect(inbox.locator("li").nth(0)).not.toContainText("outside your scope");
  await inbox.locator("li").nth(0).getByRole("button", { name: "Open" }).click();
  await expect.poll(() => backend.opened).toEqual(["conv-x"]);
  await expect(page.getByText("Restart api", { exact: true })).toBeVisible();
});

test("an approver decides a request from somebody else's conversation in the inbox", async ({ page }) => {
  let pending = true;
  const decisions: unknown[] = [];
  await page.route("**/api/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
    if (path === "/api/config") return json({ providers: ["mock"], actor: { subject: "carol", roles: ["approver"] }, self_approval_allowed: false });
    if (path === "/api/conversations") return json({ conversations: [] });
    if (path === "/api/runs/options") return json({ skills: [], providers: [] });
    if (path === "/api/approvals/pending") return json({ approvals: pending ? [{ ...ITEMS[0], conversation_title: null, can_open: false, blocked_reason: null, approval: { ...ITEMS[0].approval, requested_by: "alice", metrics: { cpu_pct: 97.2, mem_pct: 41 } } }] : [] });
    if (path === "/api/runs/run-x/approve") { decisions.push(route.request().postDataJSON()); pending = false; return json({ run_id: "run-x", status: "queued", sequence: 9 }); }
    return json({ detail: "Fixture endpoint not found" }, 404);
  });
  await page.goto("/");
  const item = page.getByLabel("Approval inbox").locator("li");
  await expect(item).toContainText("requested by alice");
  await expect(item).toContainText("docker restart api");
  await expect(item).toContainText("cpu_pct 97.2 · mem_pct 41");
  await expect(item.getByRole("button", { name: "Open" })).toHaveCount(0);
  await item.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByText(/Approvals waiting/)).toHaveCount(0);
  expect(decisions).toEqual([{ call_id: "c1", approved: true }]);
});

test("viewers and operators never see or request the inbox", async ({ page }) => {
  const backend = await fixture(page, ["viewer", "operator"]);
  await page.goto("/");
  await expect(page.getByLabel("Câu hỏi")).toBeVisible();
  await expect(page.getByText(/Approvals waiting/)).toHaveCount(0);
  expect(backend.inboxCalls()).toBe(0);
});
