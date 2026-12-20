// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { OrderCenterPage } from "./OrderCenterPage";
import type { CommandRunner } from "./componentTypes";
import type { OrderHistoryPage, OrderHistorySummary } from "../types";
import { defaultStatus, railwatchStore } from "../store/railwatchStore";

beforeEach(() => railwatchStore.setState({ status: { ...defaultStatus } }));
afterEach(() => { cleanup(); vi.useRealTimers(); });

const summary: OrderHistorySummary = {
  intent_id: "intent-1", order_revision: "rev", order_id: "E123", kind: "alternate", train_code: "D21",
  date: "2026-09-24", from_station: "北京", to_station: "上海", seat: "二等座",
  status: "active", official_status: "active", official_verified_at: 1790200000,
  updated_at: 1790200001, last_checked_at: 1790200000, observing: false, recovery_required: true,
};

test("only reconciles the saved order and cannot reselect its deadline", async () => {
  const item = { ...summary, order_id: null, status: "verification", official_status: null,
    review: { deadline_reselection: true, deadline_options: ["开车前20分钟", "开车前1小时"] } };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory" ?
    { items: [item], next_cursor: null } : command === "orderDetail" ?
      { summary: item, events: [], history_complete: true } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await userEvent.click(await screen.findByRole("button", { name: "查看时间线" }));
  expect(screen.queryByRole("combobox", { name: "原候补截止兑现时间" })).toBeNull();
  expect(screen.queryByRole("button", { name: /结束本地核对/ })).toBeNull();
  await userEvent.click(screen.getAllByRole("button", { name: "继续核对" }).at(-1)!);
  expect(runCommand).toHaveBeenCalledWith("continueOrder", { intent_id: "intent-1", order_revision: "rev" });
});

test("history distinguishes official status, local observation, and incomplete events", async () => {
  const runCommand = vi.fn(async (command: string) => command === "orderHistory" ?
    { items: [summary], next_cursor: null } : command === "orderDetail" ?
      { summary, events: [], history_complete: false } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  expect(await screen.findByText("D21", { selector: ".order-train" })).toBeTruthy();
  expect(screen.getAllByText(/./, { selector: ".order-station" }).map(node => node.textContent)).toEqual(["北京", "上海"]);
  expect(screen.getByRole("article", { name: "D21 北京至上海" })).toBeTruthy();
  expect(screen.getByText(/当前未观察/)).toBeTruthy();
  expect(screen.getByText(/当前未持续核对，可点击继续核对/)).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "查看时间线" }));
  expect(await screen.findByText(/历史事件不完整/)).toBeTruthy();
  expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "continueOrder")).toBe(false);
});

test("a historical risk remains reviewable by its own identity without unlocking dismissal", async () => {
  const item = { ...summary, status: "dismissed", recovery_required: false, can_dismiss: false,
    history_risks: ["缺少可信终态"] };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [item], next_cursor: null, history_scan: { state: "blocked", count: 1 } }
    : command === "orderDetail" ? { summary: item, events: [], history_complete: true } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await userEvent.click(await screen.findByText("查看历史风险"));
  expect(runCommand).toHaveBeenCalledWith("orderHistory", { limit: 20, cursor: null, status: "history_risk" });
  await userEvent.click(await screen.findByRole("button", { name: "查看时间线" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByText(/官网订单风险仍未解除/)).toBeTruthy();
  expect(drawer.queryByRole("button", { name: /结束本地核对/ })).toBeNull();
  await userEvent.click(drawer.getByRole("button", { name: "继续核对" }));
  expect(runCommand).toHaveBeenCalledWith("continueOrder", { intent_id: item.intent_id, order_revision: item.order_revision });
});

test("independent archive review is local and has no transaction or dismissal action", async () => {
  const item = { ...summary, status: "dismissed", recovery_required: false, archive_reviewed: true };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory" ?
    { items: [item], next_cursor: null } : { summary: item, events: [], history_complete: true }) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  expect(await screen.findByText("已人工复核")).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "查看时间线" }));
  expect(await screen.findByText(/已凭独立终态凭证人工复核/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /继续核对|结束本地核对/ })).toBeNull();
});

test("terminal history remains read only", async () => {
  const terminal = { ...summary, kind: "regular" as const, status: "fulfilled", official_status: "fulfilled" as const,
    recovery_required: false, review: { payment_deadline_at: Date.now() / 1000 + 30, ticket_price: "229.5", seat_assignments: ["01车09F号"] } };
  const runCommand = vi.fn(async () => ({ items: [terminal], next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  expect((await screen.findAllByText(/购票成功/)).length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: /继续核对/ })).toBeNull();
  expect(screen.queryByRole("button", { name: "切到受控浏览器" })).toBeNull();
  expect(screen.queryByRole("timer")).toBeNull();
  expect(screen.getByText("¥229.5")).toBeTruthy();
  expect(screen.getByText("01车09F号")).toBeTruthy();
});

test("shows payment data and focuses the browser from the card and open detail while monitoring", async () => {
  railwatchStore.setState({ status: { ...defaultStatus, monitoring: true } });
  const item = { ...summary, kind: "regular" as const, status: "pending_payment",
    official_status: "pending_payment" as const, observing: true, recovery_required: false,
    review: { payment_deadline_at: Date.now() / 1000 + 180, ticket_price: "661.0", seat_assignments: ["09车02A号"] } };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [item], next_cursor: null } : command === "orderDetail"
      ? { summary: item, events: [], history_complete: true } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  const card = within(await screen.findByRole("article", { name: /^D21 / }));
  expect(card.getByRole("timer")).toBeTruthy();
  expect(card.getByText("¥661.0")).toBeTruthy();
  expect(card.getByText("09车02A号")).toBeTruthy();
  await userEvent.click(card.getByRole("button", { name: "切到受控浏览器" }));
  await userEvent.click(card.getByRole("button", { name: "查看时间线" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByRole("timer")).toBeTruthy();
  expect(drawer.getByText("¥661.0")).toBeTruthy();
  expect(drawer.getByText("09车02A号")).toBeTruthy();
  await userEvent.click(drawer.getByRole("button", { name: "切到受控浏览器" }));
  expect(vi.mocked(runCommand).mock.calls.filter(([command]) => command === "focusBrowser")).toEqual([
    ["focusBrowser"], ["focusBrowser"],
  ]);
  expect(drawer.getByText("处理时间线")).toBeTruthy();
});

test("a newer read refreshes payment evidence in an open order drawer", async () => {
  const item = { ...summary, kind: "regular" as const, status: "pending_payment",
    official_status: "pending_payment" as const };
  let latest: OrderHistorySummary = item;
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [latest], next_cursor: null } : command === "orderDetail"
      ? { summary: item, events: [], history_complete: true } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await userEvent.click(await screen.findByRole("button", { name: "查看时间线" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.queryByRole("timer")).toBeNull();
  latest = { ...item, updated_at: item.updated_at + 1, review: { payment_deadline_at: Date.now() / 1000 + 120 } };
  act(() => railwatchStore.setState({ status: { ...defaultStatus, order: { status: "pending_payment", updated_at: latest.updated_at } } }));
  expect(await drawer.findByRole("timer")).toBeTruthy();
});

test("multi-choice history exposes the saved set and stops only local observation", async () => {
  railwatchStore.setState({ status: { ...defaultStatus, monitoring: true } });
  const watching = { ...summary, observing: true, next_check_at: 1790200100, check_failures: 2,
    choices: [{ date: summary.date, train_code: "D21", from_station: "北京", to_station: "上海", seat: "二等座" },
      { date: "2026-09-25", train_code: "D22", from_station: "北京", to_station: "上海", seat: "二等座" }] };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [watching], next_cursor: null } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  const choices = (await screen.findByText("已保存的候补组合（2个）")).closest("details")!;
  expect([...choices.querySelectorAll("li")].map(item => item.textContent))
    .toEqual(["9月24日 周四D21北京 → 上海二等座", "9月25日 周五D22北京 → 上海二等座"]);
  expect(screen.getByText(/暂未取得新证据，已放慢核对/)).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "停止本地核对" }));
  expect(runCommand).toHaveBeenCalledWith("stopMonitor");
  expect(vi.mocked(runCommand).mock.calls.map(call => call[0])).not.toContain("continueOrder");
});

test("groups orders by what they still need and folds finished ones into rows", async () => {
  const items = [
    { ...summary, intent_id: "done", train_code: "G1", status: "active", official_status: "fulfilled" as const, recovery_required: false },
    { ...summary, intent_id: "pay", train_code: "G2", status: "pending_payment", official_status: "pending_payment" as const, recovery_required: false },
    { ...summary, intent_id: "live", train_code: "G3" },
  ];
  const runCommand = vi.fn(async () => ({ items, next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  const attention = await screen.findByRole("region", { name: /需要你处理/ });
  expect(within(attention).getByText("候补待支付")).toBeTruthy();
  expect(within(attention).getByText(/完成预付款，支付后候补才生效/)).toBeTruthy();
  expect(within(screen.getByRole("region", { name: /进行中/ })).getByRole("article", { name: /^G3 / })).toBeTruthy();
  // The final official status outranks the stale local result.
  const ended = screen.getByRole("region", { name: /已结束/ });
  expect(within(ended).getByRole("article", { name: /^G1 / }).querySelector(".order-status-text")?.textContent).toBe("购票成功");
  expect(within(ended).getByText(/^官方确认/)).toBeTruthy();
  expect(within(ended).queryByRole("button", { name: "继续核对" })).toBeNull();
});

test("an empty filter result offers the way back to every order", async () => {
  const runCommand = vi.fn(async (_command: string, payload?: Record<string, unknown>) =>
    ({ items: payload?.status ? [] : [summary], next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await screen.findByRole("article", { name: /^D21 / });
  await userEvent.click(screen.getByRole("combobox", { name: "按状态筛选" }));
  await userEvent.click(await screen.findByText("需要核验", { selector: ".ant-select-item-option-content" }));
  expect(await screen.findByText("没有「需要核验」的订单")).toBeTruthy();
  expect(runCommand).toHaveBeenCalledWith("orderHistory", { limit: 20, cursor: null, status: "verification" });
  await userEvent.click(screen.getByRole("button", { name: "查看全部订单" }));
  expect(await screen.findByRole("article", { name: /^D21 / })).toBeTruthy();
});

test("a delayed refresh cannot overwrite a newer filter result", async () => {
  let finish!: (page: OrderHistoryPage) => void;
  const runCommand = vi.fn(async (_command: string, payload?: Record<string, unknown>) =>
    ({ items: payload?.status ? [] : [summary], next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await screen.findByRole("article", { name: /^D21 / });
  vi.mocked(runCommand).mockImplementationOnce((() => new Promise<OrderHistoryPage>(resolve => { finish = resolve; })) as CommandRunner);
  await userEvent.click(screen.getByRole("button", { name: "刷新" }));
  await userEvent.click(screen.getByRole("combobox", { name: "按状态筛选" }));
  await userEvent.click(await screen.findByText("需要核验", { selector: ".ant-select-item-option-content" }));
  await screen.findByText("没有「需要核验」的订单");
  await act(async () => finish({ items: [summary], next_cursor: null }));
  expect(screen.getByText("没有「需要核验」的订单")).toBeTruthy();
  expect(screen.queryByRole("article")).toBeNull();
});

test("a failed filter read can be retried without showing the previous list", async () => {
  const runCommand = vi.fn(async () => ({ items: [summary], next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await screen.findByRole("article", { name: /^D21 / });
  vi.mocked(runCommand).mockResolvedValueOnce(undefined);
  await userEvent.click(screen.getByRole("combobox", { name: "按状态筛选" }));
  await userEvent.click(await screen.findByText("需要核验", { selector: ".ant-select-item-option-content" }));
  await screen.findByRole("alert");
  expect(screen.queryByRole("article")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "刷新" }));
  await screen.findByRole("article", { name: /^D21 / });
});

test("background refreshes keep the current list in place", async () => {
  let release: (value: OrderHistoryPage) => void = () => undefined;
  const runCommand = vi.fn(async () => ({ items: [summary], next_cursor: null })) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await screen.findByRole("article", { name: /^D21 / });
  vi.mocked(runCommand).mockImplementationOnce((() => new Promise<OrderHistoryPage>(resolve => { release = resolve; })) as CommandRunner);
  act(() => railwatchStore.setState({ status: { ...defaultStatus, order: { status: "active", updated_at: 2 } } }));
  expect(runCommand).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("article", { name: /^D21 / })).toBeTruthy();
  expect(screen.queryByText("正在读取订单记录…")).toBeNull();
  await act(async () => release({ items: [summary], next_cursor: null }));
});

test("active observation refreshes check results without a state transition and stops polling when monitoring ends", async () => {
  vi.useFakeTimers();
  railwatchStore.setState({ status: { ...defaultStatus, monitoring: true } });
  let latest = { ...summary, observing: true, last_check_status: "pending_payment" };
  const runCommand = vi.fn(async () => ({ items: [latest], next_cursor: null }));
  await act(async () => { render(<OrderCenterPage runCommand={runCommand as CommandRunner} busy={null} />); });
  expect(screen.getByText(/本地观察中/)).toBeTruthy();
  latest = { ...latest, last_checked_at: summary.last_checked_at! + 5, last_check_status: "unknown" };
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(runCommand).toHaveBeenCalledTimes(2);
  expect(screen.getByText("核对结果", { selector: "dt" }).nextElementSibling?.textContent).toBe("结果待核对");
  expect(screen.getByText(/候补已生效；正在持续核对兑现状态/)).toBeTruthy();
  latest = { ...latest, observing: false };
  await act(async () => { railwatchStore.setState({ status: { ...defaultStatus, monitoring: false } }); });
  expect(screen.getByText(/当前未观察/)).toBeTruthy();
  const calls = runCommand.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(runCommand).toHaveBeenCalledTimes(calls);
});

test("historical risk allows in-app manual verification and manual_reviewed moves to ended", async () => {
  const risky: OrderHistorySummary = {
    ...summary, status: "dismissed", recovery_required: false, can_dismiss: false, can_manual_resolve: true,
    history_risks: ["待支付或生效后缺少可信终态"],
  };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [risky], next_cursor: null, history_scan: { state: "blocked", count: 1 } }
    : command === "orderDetail" ? { summary: risky, events: [], history_complete: true } : undefined) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await userEvent.click(await screen.findByRole("button", { name: "确认已核实" }));
  expect(runCommand).toHaveBeenCalledWith("manualResolveOrder", { intent_id: risky.intent_id, order_revision: risky.order_revision });
  await userEvent.click(screen.getByRole("button", { name: "查看时间线" }));
  const drawer = within(await screen.findByRole("dialog"));
  await userEvent.click(drawer.getByRole("button", { name: "确认已核实并解除锁定" }));
  expect(runCommand).toHaveBeenCalledWith("manualResolveOrder", { intent_id: risky.intent_id, order_revision: risky.order_revision });

  cleanup();
  const resolved: OrderHistorySummary = {
    ...summary, status: "pending_payment", official_status: "pending_payment", recovery_required: false,
    manual_reviewed: true, can_dismiss: false, can_manual_resolve: false,
  };
  const runResolved = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [resolved], next_cursor: null, history_scan: { state: "clear", count: 0 } }
    : { summary: resolved, events: [], history_complete: true }) as CommandRunner;
  render(<OrderCenterPage runCommand={runResolved} busy={null} />);
  const ended = await screen.findByRole("region", { name: /已结束/ });
  expect(within(ended).getByText("已人工核实")).toBeTruthy();
  expect(within(ended).queryByRole("button", { name: /继续核对|确认已核实/ })).toBeNull();
  await userEvent.click(within(ended).getByRole("button", { name: "查看时间线" }));
  expect(await screen.findByText(/应用内确认人工核实并解除锁定/)).toBeTruthy();
});

test("time-gated protected orders prioritize browser focus and show when manual resolve unlocks", async () => {
  const gated: OrderHistorySummary = {
    ...summary, status: "pending_payment", official_status: "pending_payment",
    recovery_required: true, can_dismiss: false, can_manual_resolve: false,
    manual_resolve_after: 1797674034,
  };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [gated], next_cursor: null }
    : { summary: gated, events: [], history_complete: true }) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  const card = within(await screen.findByRole("article", { name: /^D21 / }));
  expect(card.getByRole("button", { name: "切到受控浏览器" }).className).toContain("ant-btn-primary");
  expect(card.queryByRole("button", { name: "确认已核实" })).toBeNull();
  expect(card.getByText(/截止后（.*）可手动核实/)).toBeTruthy();
  await userEvent.click(card.getByRole("button", { name: "查看时间线" }));
  const drawer = within(await screen.findByRole("dialog"));
  expect(drawer.getByRole("button", { name: "切到受控浏览器" }).className).toContain("ant-btn-primary");
});

test("auto-cleared dismissed active order does not claim it can continue review", async () => {
  const cleared: OrderHistorySummary = {
    ...summary, status: "dismissed", official_status: "active", recovery_required: false,
    can_dismiss: false, can_manual_resolve: false,
  };
  const runCommand = vi.fn(async (command: string) => command === "orderHistory"
    ? { items: [cleared], next_cursor: null }
    : { summary: cleared, events: [], history_complete: true }) as CommandRunner;
  render(<OrderCenterPage runCommand={runCommand} busy={null} />);
  await userEvent.click(await screen.findByRole("button", { name: "查看时间线" }));
  expect(await screen.findByText("上次官网记录为候补已生效")).toBeTruthy();
  expect(screen.queryByText(/可点击继续核对/)).toBeNull();
});
