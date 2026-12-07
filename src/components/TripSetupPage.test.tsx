// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ConfigProvider } from "antd";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { isoDaysFromToday, todayIso } from "../lib/tripDate";
import {
  defaultConfig,
  defaultRuntimeInfo,
  defaultStatus,
  railwatchStore,
} from "../store/railwatchStore";
import { TripSetupPage } from "./TripSetupPage";
import type { CommandRunner, ConfirmDialog } from "./componentTypes";
import type { RailWatchConfig, TripPreset } from "../types";
import readinessCases from "../../tests/fixtures/automation-readiness-cases.json";

afterEach(cleanup);

function resetStore() {
  railwatchStore.setState({
    runtime: { ...defaultRuntimeInfo, state: { ...defaultStatus } },
    status: { ...defaultStatus, query_ready: true },
    config: { ...defaultConfig, train_code: "" },
    activeTripPresetId: null,
    tripBundleImporting: false,
    tripPresetsVersion: 0,
    savedConfig: null,
    savedAt: null,
    configSaveError: null,
    draftRead: { status: "missing", draft: null, warning: null },
    tripInitialized: true,
    editRevision: 0,
    draftRevision: 0,
    draftSaveState: "idle",
    draftSavedAt: null,
    draftError: null,
    logs: [],
    results: [],
    hits: [],
    notifications: [],
    activePage: "行程设置",
    pageSection: null,
    logPaused: false,
    eventPanelVisible: true,
  });
}

test("official prefill toggle pairs side-by-side with order tracking for timed auto-submit and updates prefill_enabled", async () => {
  resetStore();
  railwatchStore.setState({
    config: { ...defaultConfig, timer_enabled: true, auto_submit: true, sale_at: "2026-11-07T16:00:00+08:00" },
  });
  const user = userEvent.setup();
  render(<TripSetupPage runCommand={vi.fn(async () => undefined)} confirm={vi.fn(async () => true)} busy={null} />);
  const prefillRegion = screen.getByRole("region", { name: "官方预填加速" });
  const trackingRegion = screen.getByRole("region", { name: "订单跟踪" });
  const auxRow = prefillRegion.parentElement!;
  expect(auxRow.classList.contains("trip-automation-aux")).toBe(true);
  expect(auxRow.classList.contains("split")).toBe(true);
  expect([...auxRow.children]).toEqual([prefillRegion, trackingRegion]);
  const toggle = within(prefillRegion).getByRole("switch", { name: "官方预填加速" });
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  await user.click(toggle);
  expect(railwatchStore.getState().config.prefill_enabled).toBe(false);
  expect(toggle.getAttribute("aria-checked")).toBe("false");
  act(() => {
    railwatchStore.setState({
      config: { ...railwatchStore.getState().config, timer_enabled: false },
    });
  });
  expect(screen.queryByRole("region", { name: "官方预填加速" })).toBeNull();
  expect(screen.getByRole("region", { name: "订单跟踪" }).parentElement!.classList.contains("split")).toBe(false);
});

test("official prefill warns when the computer clock is not Beijing time", () => {
  resetStore();
  railwatchStore.setState({
    config: { ...defaultConfig, timer_enabled: true, auto_submit: true, sale_at: "2026-11-07T16:00:00+08:00" },
  });
  const offset = vi.spyOn(Date.prototype, "getTimezoneOffset");
  try {
    for (const [minutes, text] of [[-480, "起售前自动预填直连"], [0, "本机时区不是北京时间，预填不会启用"],
      [-540, "本机时区不是北京时间，预填不会启用"]] as const) {
      offset.mockReturnValue(minutes);
      const view = render(<TripSetupPage runCommand={vi.fn(async () => undefined)} confirm={vi.fn(async () => true)} busy={null} />);
      expect(within(screen.getByRole("region", { name: "官方预填加速" })).getByText(text)).toBeTruthy();
      view.unmount();
    }
    // A switched-off pre-fill keeps its own text whatever the clock is.
    offset.mockReturnValue(0);
    railwatchStore.setState({ config: { ...railwatchStore.getState().config, prefill_enabled: false } });
    render(<TripSetupPage runCommand={vi.fn(async () => undefined)} confirm={vi.fn(async () => true)} busy={null} />);
    expect(within(screen.getByRole("region", { name: "官方预填加速" })).getByText("已关闭，走常规余票查询")).toBeTruthy();

    const pagesCss = readFileSync(path.resolve("src/styles/pages.css"), "utf8");
    const subSmallRule = pagesCss.match(/\.trip-automation-watch-sub\s*>\s*small\s*\{[^}]*\}/)?.[0] ?? "";
    expect(subSmallRule).toContain("white-space: normal");
    expect(subSmallRule).not.toContain("ellipsis");
  } finally {
    offset.mockRestore();
  }
});

test("waitlist seat labels use runtime capabilities and preserve an explicit multi-seat selection", async () => {
  resetStore();
  railwatchStore.setState({ runtime: { ...defaultRuntimeInfo, seat_capabilities: readinessCases.capabilities } });
  render(<TripSetupPage runCommand={vi.fn(async () => undefined)} confirm={vi.fn(async () => true)} busy={null} />);
  const user = userEvent.setup();
  for (const seat of ["一等座", "硬座", "软座", "硬卧", "软卧"]) {
    const button = screen.getByRole("button", { name: seat });
    await user.click(button);
    expect(button.getAttribute("aria-pressed")).toBe("true");
  }
  expect(railwatchStore.getState().config.seat_keyword).toBe("一等座，硬座，软座，硬卧，软卧");
  expect(screen.getByRole("button", { name: "商务座仅提醒" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "硬卧仅提醒" })).toBeNull();
});

test("date strategy and budget survive leaving settings without enabling trading", async () => {
  resetStore();
  const user = userEvent.setup();
  const runCommand = vi.fn(async () => undefined);
  const mount = () => render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
  let view = mount();
  expect(railwatchStore.getState().config.date_range).toBe("单日");
  await user.click(screen.getByRole("button", { name: "±1天" }));
  await user.click(screen.getByRole("combobox", { name: "多日期策略" }));
  await user.click(await screen.findByText("限时扫描多日期现票", { selector: ".ant-select-item-option-content" }));
  const input = screen.getByRole("spinbutton", { name: "跨日期扫描预算（秒）" });
  await user.clear(input);
  await user.type(input, "45");
  await user.tab();
  expect(railwatchStore.getState().config.date_strategy).toBe("inventory_first");
  expect(railwatchStore.getState().config.date_scan_budget_seconds).toBe(45);
  expect(railwatchStore.getState().config.auto_submit).toBe(false);
  expect(railwatchStore.getState().config.auto_alternate).toBe(false);
  view.unmount();
  view = mount();
  expect((screen.getByRole("spinbutton", { name: "跨日期扫描预算（秒）" }) as HTMLInputElement).value).toBe("45");
  expect(screen.getByRole("button", { name: /多日期策略：.*扫描预算45秒/ })).toBeTruthy();
  view.unmount();
});

test("custom dates can be added, reordered and removed within the five-date limit", async () => {
  resetStore();
  const dates = Array.from({ length: 6 }, (_, i) => isoDaysFromToday(i + 1));
  railwatchStore.getState().setConfig({ date: dates[0], auto_alternate: true, alternate_mode: "multiple" });
  const runCommand = vi.fn(async (_command: string) => undefined);
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand} />);
  await user.click(screen.getByRole("button", { name: "自定义" }));
  const panel = within(screen.getByRole("group", { name: "自定义日期" }));
  expect(panel.getByText("首选").parentElement?.textContent).toContain(dates[0]);
  expect(panel.queryByRole("button", { name: `移除日期 ${dates[0]}` })).toBeNull();
  const input = panel.getByLabelText("新增出发日期") as HTMLInputElement;
  const add = panel.getByRole<HTMLButtonElement>("button", { name: "添加日期" });
  fireEvent.change(input, { target: { value: dates[0] } });
  expect(add.disabled).toBe(true);
  for (const date of dates.slice(1, 5)) {
    fireEvent.change(input, { target: { value: date } });
    await user.click(add);
  }
  expect(input.disabled).toBe(true);
  expect(add.disabled).toBe(true);
  expect(panel.getByText("多组合候补最多提交前 3 个日期")).toBeTruthy();
  await user.click(panel.getByRole("button", { name: `上移日期 ${dates[1]}` }));
  expect(railwatchStore.getState().config.custom_dates).toEqual([dates[1], dates[0], ...dates.slice(2, 5)]);
  await user.click(panel.getByRole("button", { name: `移除日期 ${dates[2]}` }));
  await user.click(panel.getByRole("button", { name: `移除日期 ${dates[3]}` }));
  expect(panel.queryByText("多组合候补最多提交前 3 个日期")).toBeNull();
  expect(input.disabled).toBe(false);
  expect(railwatchStore.getState().config.custom_dates).toEqual([dates[1], dates[0], dates[4]]);
  expect(runCommand.mock.calls.some(([command]) => command === "startMonitor")).toBe(false);
});

test("the trip query strategy keeps its own controls and excludes the global maintenance preference", async () => {
  resetStore();
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={vi.fn(async () => undefined)} />);
  await user.click(screen.getByRole("heading", { name: "查询策略" }));
  expect(screen.getByRole("switch", { name: "保持会话" })).toBeTruthy();
  expect(screen.getByRole("switch", { name: "智能轮询" })).toBeTruthy();
  expect(screen.queryByRole("switch", { name: "夜间维护休眠" })).toBeNull();
  expect(railwatchStore.getState().config).not.toHaveProperty("maintenance_sleep");
});

async function openTripPresets(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(await screen.findByRole("button", { name }));
  return within(await screen.findByRole("dialog", { name: "行程方案" }));
}

test("loads a preset into the draft and closes, then updates and saves a copy in the reopened dialog", async () => {
  resetStore();
  const date = isoDaysFromToday(2);
  const formal = { ...defaultConfig, date, train_code: "G1" };
  railwatchStore.setState({ config: formal, savedConfig: formal });
  let items: TripPreset[] = [{ id: "work", name: "通勤", config: { ...formal, train_code: "G9", auto_submit: true } }];
  const runCommand = vi.fn(async (command: string, payload?: Record<string, unknown>) => {
    if (command === "loadTripPresets") return { items };
    if (command === "saveTripPreset") {
      const id = (payload!.preset_id as string | undefined) ?? "copy";
      const preset = { id, name: payload!.name as string, config: payload!.config as RailWatchConfig };
      items = [...items.filter(item => item.id !== id), preset];
      return { items, saved_id: id };
    }
  });
  const user = userEvent.setup();
  const mount = () => render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand as CommandRunner} />);
  let view = mount();
  const presets = await openTripPresets(user, "行程方案 (1)");
  expect(railwatchStore.getState().config).toBe(formal);
  await user.click(presets.getByRole("button", { name: "通勤" }));
  expect(screen.queryByRole("dialog", { name: "行程方案" })).toBeNull();
  expect(screen.getByRole("button", { name: "方案：通勤" }).getAttribute("aria-expanded")).toBe("false");
  expect(railwatchStore.getState().config).toMatchObject({ train_code: "G9", auto_submit: true });
  expect(railwatchStore.getState().savedConfig).toBe(formal);
  expect(railwatchStore.getState().draftSaveState).toBe("editing");
  fireEvent.change(screen.getByLabelText("车次"), { target: { value: "G11" } });
  view.unmount();
  view = mount();
  const reopened = await openTripPresets(user, "方案：通勤");
  await user.click(reopened.getByRole("button", { name: "更新当前方案" }));
  expect(runCommand).toHaveBeenCalledWith("saveTripPreset", {
    name: "通勤", preset_id: "work", config: expect.objectContaining({ train_code: "G11" }),
  }, expect.any(String));
  expect(screen.getByRole("dialog", { name: "行程方案" })).toBeTruthy();
  await user.click(reopened.getByRole("button", { name: "另存为新方案" }));
  const input = reopened.getByLabelText<HTMLInputElement>("方案名称");
  expect(input.value).toBe(`北京→上海 ${date.slice(5)}`);
  await user.clear(input);
  expect(reopened.getByRole<HTMLButtonElement>("button", { name: "保存方案" }).disabled).toBe(true);
  await user.type(input, "周末出行");
  await user.click(reopened.getByRole("button", { name: "保存方案" }));
  expect(runCommand).toHaveBeenCalledWith("saveTripPreset", {
    name: "周末出行", config: expect.objectContaining({ train_code: "G11" }),
  }, expect.any(String));
  expect(await reopened.findByRole("button", { name: "周末出行" })).toBeTruthy();
  expect(reopened.getByRole("button", { name: "通勤" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "方案：周末出行" }).getAttribute("aria-expanded")).toBe("true");
  expect(runCommand.mock.calls.some(([command]) => ["startMonitor", "analyzeQuery", "saveConfig"].includes(command))).toBe(false);
  view.unmount();
});

test("creates a preset from an empty response and keeps the name on save failure", async () => {
  resetStore();
  const runCommand = vi.fn(async (command: string) => command === "saveTripPreset" ? undefined : {});
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand as CommandRunner} />);
  const presets = await openTripPresets(user, "行程方案");
  await user.click(presets.getByRole("button", { name: "存为方案" }));
  const input = presets.getByLabelText<HTMLInputElement>("方案名称");
  fireEvent.change(input, { target: { value: "行".repeat(41) } });
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "保存方案" }).disabled).toBe(true);
  fireEvent.change(input, { target: { value: "新方案" } });
  await user.click(presets.getByRole("button", { name: "保存方案" }));
  expect(input.value).toBe("新方案");
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "保存方案" }).disabled).toBe(false);
  expect(runCommand.mock.calls.filter(([command]) => command === "saveTripPreset")).toHaveLength(1);
});

test("an empty preset list explains why to save a trip", async () => {
  resetStore();
  const runCommand = vi.fn(async (command: string) => command === "loadTripPresets" ? { items: [] } : undefined);
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand as CommandRunner} />);
  const presets = await openTripPresets(userEvent.setup(), "行程方案");
  expect(await presets.findByText("暂无已保存方案，可将当前配置存为方案以便快速切换。")).toBeTruthy();
  expect(presets.getByRole("button", { name: "存为方案" })).toBeTruthy();
});

test("the top-bar preset dialog lists all 20 trips with route and date descriptions", async () => {
  resetStore();
  const items: TripPreset[] = Array.from({ length: 20 }, (_, index) => ({
    id: `preset-${index + 1}`, name: `测试方案 ${index + 1}`, config: {
      train_code: `G${index + 1}`, from_station_cn: "天津西", to_station_cn: "大兴机场", date: "2026-11-26",
    },
  }));
  const runCommand = vi.fn(async (command: string) => command === "loadTripPresets" ? { items } : undefined);
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand as CommandRunner} />);
  const header = within(document.querySelector<HTMLElement>(".trip-setup-head")!);
  const trigger = await header.findByRole("button", { name: "行程方案 (20)" });
  expect(trigger.getAttribute("aria-haspopup")).toBe("dialog");
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("dialog", { name: "行程方案" })).toBeNull();
  await user.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  const presets = within(screen.getByRole("dialog", { name: "行程方案" }));
  expect(presets.getAllByRole("button", { name: /^测试方案 \d+$/ })).toHaveLength(20);
  const last = presets.getByRole("button", { name: "测试方案 20" });
  expect(last.textContent).toContain("天津西 → 大兴机场 · 11-26");
  await user.click(last);
  expect(screen.queryByRole("dialog", { name: "行程方案" })).toBeNull();
  expect(railwatchStore.getState().config.train_code).toBe("G20");
  expect(runCommand.mock.calls.some(([command]) => command === "startMonitor")).toBe(false);
});

test("the preset dialog closes on an outside click or Escape", async () => {
  resetStore();
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={vi.fn(async () => undefined)} />);
  const trigger = screen.getByRole("button", { name: "行程方案" });
  await user.click(trigger);
  expect(screen.getByRole("dialog", { name: "行程方案" })).toBeTruthy();
  await user.click(screen.getByRole("heading", { name: "路线与乘客" }));
  expect(screen.queryByRole("dialog", { name: "行程方案" })).toBeNull();
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  await user.click(trigger);
  expect(screen.getByRole("dialog", { name: "行程方案" })).toBeTruthy();
  const windowKeyDown = vi.fn();
  window.addEventListener("keydown", windowKeyDown);
  try {
    await user.keyboard("{Escape}");
    expect(windowKeyDown).not.toHaveBeenCalled();
  } finally {
    window.removeEventListener("keydown", windowKeyDown);
  }
  expect(screen.queryByRole("dialog", { name: "行程方案" })).toBeNull();
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(trigger);
});

test("Escape cancels preset naming and keeps the dialog open without saving", async () => {
  resetStore();
  const runCommand = vi.fn(async (command: string) => command === "loadTripPresets" ? { items: [] } : undefined);
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => true)} runCommand={runCommand as CommandRunner} />);
  const presets = await openTripPresets(user, "行程方案");
  await user.click(presets.getByRole("button", { name: "存为方案" }));
  const input = presets.getByRole("textbox", { name: "方案名称" });
  await user.clear(input);
  await user.type(input, "取消的名称");
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog", { name: "行程方案" })).toBeTruthy();
  expect(presets.queryByRole("textbox", { name: "方案名称" })).toBeNull();
  expect(presets.queryByRole("button", { name: "保存方案" })).toBeNull();
  expect(runCommand.mock.calls.some(([command]) => command === "saveTripPreset")).toBe(false);
});

test("deleting a selected preset waits for confirmation and preserves the draft and open dialog", async () => {
  resetStore();
  const preset: TripPreset = { id: "family", name: "探亲", config: { train_code: "D3" } };
  const confirm = vi.fn(async () => false).mockResolvedValueOnce(false).mockResolvedValueOnce(true);
  const runCommand = vi.fn(async (command: string, _payload?: Record<string, unknown>) => {
    if (command === "loadTripPresets") return { items: [preset] };
    if (command === "deleteTripPreset") return { items: [] };
  });
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={confirm} runCommand={runCommand as CommandRunner} />);
  const initial = await openTripPresets(user, "行程方案 (1)");
  await user.click(initial.getByRole("button", { name: "探亲" }));
  const presets = await openTripPresets(user, "方案：探亲");
  await user.click(presets.getByRole("button", { name: "删除方案 探亲" }));
  expect(confirm).toHaveBeenCalledWith("删除行程方案", "确定删除「探亲」？");
  expect(runCommand.mock.calls.some(([command]) => command === "deleteTripPreset")).toBe(false);
  await user.click(presets.getByRole("button", { name: "删除方案 探亲" }));
  expect(runCommand).toHaveBeenCalledWith("deleteTripPreset", { preset_id: "family" }, expect.any(String));
  expect(presets.queryByRole("button", { name: "探亲" })).toBeNull();
  expect(await presets.findByText("暂无已保存方案，可将当前配置存为方案以便快速切换。")).toBeTruthy();
  expect(screen.getByRole("dialog", { name: "行程方案" })).toBeTruthy();
  expect(railwatchStore.getState().config.train_code).toBe("D3");
  expect(railwatchStore.getState().activeTripPresetId).toBeNull();
});

test("pauses preset actions during backup import and refreshes mounted presets after import succeeds", async () => {
  resetStore();
  const oldPreset: TripPreset = { id: "same-id", name: "常坐", config: { from_station_cn: "北京", to_station_cn: "上海", train_code: "G1" } };
  const importedPreset: TripPreset = { id: "same-id", name: "常坐", config: { from_station_cn: "深圳", to_station_cn: "广州", train_code: "G99" } };
  let resolveReload!: (value: { items: TripPreset[] }) => void;
  let loadCalls = 0;
  const runCommand = vi.fn(async (command: string) => {
    if (command === "loadTripPresets") {
      loadCalls += 1;
      if (loadCalls === 1) return { items: [oldPreset] };
      return new Promise<{ items: TripPreset[] }>(resolve => { resolveReload = resolve; });
    }
    if (command === "loadTripChoices") return { recent_routes: [], favorites: [] };
    return undefined;
  });
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => false)} runCommand={runCommand as CommandRunner} />);

  const initial = await openTripPresets(user, "行程方案 (1)");
  await user.click(initial.getByRole("button", { name: "常坐" }));
  expect(railwatchStore.getState().activeTripPresetId).toBe("same-id");

  const presets = await openTripPresets(user, "方案：常坐");
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "更新当前方案" }).disabled).toBe(false);

  // While a backup import is running, stale preset actions stay locked.
  act(() => { railwatchStore.getState().beginTripBundleImport(); });
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "常坐" }).disabled).toBe(true);
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "更新当前方案" }).disabled).toBe(true);

  // Import finishes: active preset is cleared, stale items disappear, and fresh presets load.
  act(() => { railwatchStore.getState().finishTripBundleImport(true); });
  expect(railwatchStore.getState().activeTripPresetId).toBeNull();
  expect(presets.queryByRole("button", { name: "常坐" })).toBeNull();
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "存为方案" }).disabled).toBe(true);
  await waitFor(() => expect(loadCalls).toBe(2));

  act(() => { resolveReload({ items: [importedPreset] }); });
  const refreshed = await presets.findByRole<HTMLButtonElement>("button", { name: "常坐" });
  await waitFor(() => expect(refreshed.disabled).toBe(false));
  expect(presets.getByText(/深圳 → 广州/)).toBeTruthy();
  await user.click(refreshed);
  expect(railwatchStore.getState().config.train_code).toBe("G99");
});

test("defers initial preset loading when navigating to TripSetupPage mid-import until import completes", async () => {
  resetStore();
  const importedPreset: TripPreset = { id: "imported-1", name: "导入方案", config: { train_code: "G88" } };
  railwatchStore.getState().beginTripBundleImport();
  const runCommand = vi.fn(async (command: string) => {
    if (command === "loadTripPresets") return { items: [importedPreset] };
    if (command === "loadTripChoices") return { recent_routes: [], favorites: [] };
    return undefined;
  });
  const user = userEvent.setup();
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => false)} runCommand={runCommand as CommandRunner} />);

  expect(runCommand).not.toHaveBeenCalledWith("loadTripPresets");
  expect(runCommand).not.toHaveBeenCalledWith("loadTripChoices");
  const presets = await openTripPresets(user, "行程方案");
  expect(presets.getByText("正在导入备份…")).toBeTruthy();
  expect(presets.getByRole<HTMLButtonElement>("button", { name: "存为方案" }).disabled).toBe(true);

  act(() => { railwatchStore.getState().finishTripBundleImport(true); });
  const loaded = await presets.findByRole<HTMLButtonElement>("button", { name: "导入方案" });
  await waitFor(() => expect(loaded.disabled).toBe(false));
  expect(runCommand).toHaveBeenCalledWith("loadTripPresets");
  expect(runCommand).toHaveBeenCalledWith("loadTripChoices");
});

test("discards a late saveTripPreset response from before a backup import even after unmount", async () => {
  resetStore();
  const oldPreset: TripPreset = { id: "same-id", name: "常坐", config: { from_station_cn: "北京", to_station_cn: "上海", train_code: "G1" } };
  const importedPreset: TripPreset = { id: "same-id", name: "常坐", config: { from_station_cn: "深圳", to_station_cn: "广州", train_code: "G99" } };
  let resolveSave!: (value: { items: TripPreset[]; saved_id: string }) => void;
  let loadCount = 0;
  const runCommand = vi.fn(async (command: string) => {
    if (command === "loadTripPresets") {
      loadCount += 1;
      return { items: [loadCount === 1 ? oldPreset : importedPreset] };
    }
    if (command === "saveTripPreset") {
      return new Promise<{ items: TripPreset[]; saved_id: string }>(resolve => { resolveSave = resolve; });
    }
    if (command === "loadTripChoices") return { recent_routes: [], favorites: [] };
    return undefined;
  });
  const user = userEvent.setup();
  const view = render(<TripSetupPage busy={null} confirm={vi.fn(async () => false)} runCommand={runCommand as CommandRunner} />);

  const initial = await openTripPresets(user, "行程方案 (1)");
  await user.click(initial.getByRole("button", { name: "常坐" }));
  const presets = await openTripPresets(user, "方案：常坐");
  await user.click(presets.getByRole("button", { name: "更新当前方案" }));
  await waitFor(() => expect(resolveSave).toBeTypeOf("function"));

  // Leave TripSetupPage and complete a backup import before the earlier save response arrives.
  view.unmount();
  act(() => {
    railwatchStore.getState().beginTripBundleImport();
    railwatchStore.getState().finishTripBundleImport(true);
  });
  expect(railwatchStore.getState().activeTripPresetId).toBeNull();

  await act(async () => {
    resolveSave({ items: [oldPreset], saved_id: "same-id" });
  });
  expect(railwatchStore.getState().activeTripPresetId).toBeNull();

  // Also verify mounted components ignore a stale save response and keep the post-import list.
  let resolveMountedSave!: (value: { items: TripPreset[]; saved_id: string }) => void;
  const mountedRun = vi.fn(async (command: string) => {
    if (command === "loadTripPresets") {
      return { items: [railwatchStore.getState().tripPresetsVersion > 1 ? importedPreset : oldPreset] };
    }
    if (command === "saveTripPreset") {
      return new Promise<{ items: TripPreset[]; saved_id: string }>(resolve => { resolveMountedSave = resolve; });
    }
    if (command === "loadTripChoices") return { recent_routes: [], favorites: [] };
    return undefined;
  });
  render(<TripSetupPage busy={null} confirm={vi.fn(async () => false)} runCommand={mountedRun as CommandRunner} />);
  const mountedInitial = await openTripPresets(user, "行程方案 (1)");
  await user.click(mountedInitial.getByRole("button", { name: "常坐" }));
  const mountedPresets = await openTripPresets(user, "方案：常坐");
  await user.click(mountedPresets.getByRole("button", { name: "更新当前方案" }));
  await waitFor(() => expect(resolveMountedSave).toBeTypeOf("function"));

  act(() => {
    railwatchStore.getState().beginTripBundleImport();
    railwatchStore.getState().finishTripBundleImport(true);
  });
  expect(await mountedPresets.findByText(/深圳 → 广州/)).toBeTruthy();

  await act(async () => {
    resolveMountedSave({ items: [oldPreset], saved_id: "same-id" });
  });
  expect(railwatchStore.getState().activeTripPresetId).toBeNull();
  expect(mountedPresets.getByText(/深圳 → 广州/)).toBeTruthy();
  expect(mountedPresets.queryByText(/北京 → 上海/)).toBeNull();
});

describe("TripSetupPage", () => {
  beforeEach(resetStore);

  test("waitlist activation opens configuration and only the waitlist exposes its button", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false);
    const mount = () => render(<ConfigProvider theme={{ token: { motion: false } }}>
      <TripSetupPage busy={null} confirm={confirm} runCommand={async () => undefined} />
    </ConfigProvider>);
    const configure = () => screen.getByRole("button", { name: "配置" });
    const queryConfigure = () => screen.queryByRole("button", { name: "配置" });
    const tracking = () => screen.queryByRole("region", { name: "订单跟踪" });
    const closeDialog = async () => {
      await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: /完\s*成/ }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    };
    let view = mount();
    const section = screen.getByRole("heading", { name: "自动化" }).closest("details")!;
    expect(section.open).toBe(true);
    await user.click(screen.getByRole("heading", { name: "自动化" }));
    expect(section.open).toBe(false);
    await user.click(screen.getByRole("heading", { name: "自动化" }));
    expect(section.open).toBe(true);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(queryConfigure()).toBeNull();
    await user.click(screen.getByRole("switch", { name: /自动候补已关闭/ }));
    expect(confirm).toHaveBeenCalled();
    expect(queryConfigure()).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(tracking()).toBeNull();
    confirm.mockResolvedValue(true);
    await user.click(screen.getByRole("switch", { name: /自动提交已关闭/ }));
    expect(railwatchStore.getState().config.auto_submit).toBe(true);
    expect(queryConfigure()).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    // Order tracking also covers regular orders, so automatic submission alone exposes it.
    const interval = within(tracking()!).getByRole("spinbutton", { name: "订单核对间隔（秒）" });
    await user.clear(interval);
    await user.type(interval, "120");
    await user.tab();
    expect(railwatchStore.getState().config.order_watch_interval_seconds).toBe(120);
    await user.click(screen.getByRole("switch", { name: /自动提交已开启/ }));
    expect(tracking()).toBeNull();
    await user.click(screen.getByRole("switch", { name: /自动候补已关闭/ }));
    let dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByRole("heading", { name: "自动提交设置" })).toBeNull();
    expect(dialog.getByRole("heading", { name: "候补方案" })).toBeTruthy();
    expect(dialog.queryByRole("switch", { name: /自动提交|自动候补|持续订单核对/ })).toBeNull();
    await user.click(dialog.getByRole("combobox", { name: "候补组合" }));
    await user.click(await screen.findByText("多个已配置组合", { selector: ".ant-select-item-option-content" }));
    const limit = dialog.getByRole("spinbutton", { name: "候补组合上限" });
    await user.clear(limit);
    await user.type(limit, "8");
    await user.tab();
    expect(railwatchStore.getState().config).toMatchObject({ alternate_mode: "multiple", alternate_max_combinations: 8,
      order_watch_enabled: true, order_watch_interval_seconds: 120, auto_submit: false, auto_alternate: true });
    await closeDialog();
    expect(configure().textContent).toBe("配置");
    expect(configure().closest(".automation-feature")?.textContent).toContain("自动候补已开启");
    expect((within(tracking()!).getByRole("spinbutton", { name: "订单核对间隔（秒）" }) as HTMLInputElement).value).toBe("120");
    await user.click(configure());
    dialog = within(screen.getByRole("dialog"));
    expect(railwatchStore.getState().config.auto_alternate).toBe(true);
    expect((dialog.getByRole("spinbutton", { name: "候补组合上限" }) as HTMLInputElement).value).toBe("8");
    await closeDialog();
    await user.click(screen.getByRole("switch", { name: /自动候补已开启/ }));
    expect(queryConfigure()).toBeNull();
    await user.click(screen.getByRole("switch", { name: /自动提交已关闭/ }));
    expect(queryConfigure()).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(screen.getByRole("switch", { name: /自动候补已关闭/ }));
    dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByRole("heading", { name: "自动提交设置" })).toBeNull();
    expect(dialog.queryByText(/自动化需要明确的目标车次/)).toBeNull();
    expect(dialog.getByRole("heading", { name: "候补方案" })).toBeTruthy();
    act(() => railwatchStore.setState({ config: { ...railwatchStore.getState().config, auto_alternate: false } }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(queryConfigure()).toBeNull();
    expect(railwatchStore.getState().config.auto_submit).toBe(true);
    expect(within(tracking()!).getAllByRole("switch", { name: "持续订单核对" })).toHaveLength(1);
    await user.click(screen.getByRole("switch", { name: /自动候补已关闭/ }));
    await screen.findByRole("dialog");
    await closeDialog();
    await user.click(screen.getByRole("switch", { name: /自动提交已开启/ }));
    view.unmount();
    view = mount();
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(configure());
    dialog = within(screen.getByRole("dialog"));
    expect((dialog.getByRole("spinbutton", { name: "候补组合上限" }) as HTMLInputElement).value).toBe("8");
    await closeDialog();
    await user.click(within(tracking()!).getByRole("switch", { name: "持续订单核对" }));
    expect(railwatchStore.getState().config.order_watch_enabled).toBe(false);
    view.unmount();
    // Many sequential Ant Design interactions; the default 5 s budget is too tight on Windows runners.
  }, 30_000);

  test("automation shortcut expands the switches without opening the configuration dialog", () => {
    railwatchStore.setState({ pageSection: "trip-automation" });
    render(<TripSetupPage busy={null} confirm={async () => true} runCommand={async () => undefined} />);
    expect(screen.getByRole("heading", { name: "自动化" }).closest("details")!.open).toBe(true);
    expect(screen.getByRole("switch", { name: /自动提交已关闭/ })).toBeTruthy();
    expect(screen.getByRole("switch", { name: /自动候补已关闭/ })).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  test("offers only fetched official deadlines and preserves unsupported legacy values for correction", async () => {
    const user = userEvent.setup();
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso(), auto_alternate: true, alternate_deadline: "2026-10-01 18:00" } });
    const renderPage = () => render(<TripSetupPage busy={null} confirm={async () => false}
      runCommand={(async (command: string) => command === "readAlternateOptions" ? { snapshot: {
        from_station: "北京", to_station: "上海", dates: [todayIso()], observed_at: Date.now()/1000,
        deadline_options: ["开车前20分钟", "开车前1小时", "开车前3天"],
      }, warning: null } : undefined) as CommandRunner} />);
    let page = renderPage();
    await user.click(screen.getByRole("button", { name: "配置" }));
    const input = screen.getByRole("combobox", { name: "截止兑现时间" });
    expect(railwatchStore.getState().config.alternate_deadline).toBe("2026-10-01 18:00");
    expect((input as HTMLInputElement).readOnly).toBe(true);
    await user.click(input);
    expect(screen.queryByText("开车前30分钟")).toBeNull();
    expect(screen.queryByText("开车前3小时", { selector: ".ant-select-item-option-content" })).toBeNull();
    await user.click(await screen.findByText("开车前3天", { selector: ".ant-select-item-option-content" }));
    expect(railwatchStore.getState().config.alternate_deadline).toBe("开车前3天");
    await user.click(input);
    await user.click(await screen.findByText("开车前20分钟", { selector: ".ant-select-item-option-content" }));
    expect(railwatchStore.getState().config.alternate_deadline).toBe("开车前20分钟");
    page.unmount();
    page = renderPage();
    await user.click(screen.getByRole("button", { name: "配置" }));
    expect(railwatchStore.getState().config.alternate_deadline).toBe("开车前20分钟");
  });

  test("shows the automation seat requirement before leaving trip settings", () => {
    railwatchStore.setState({ config: { ...defaultConfig, auto_submit: true,
      train_code: "G9", passengers: "测试乘客", seat_keyword: "" } });
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByText(/请选择明确席别/)).toBeTruthy();
    expect(screen.getByText("自动化配置待完善")).toBeTruthy();
  });

  test("priority applies a complete preset, persists on remount, and leaves trip choices intact", async () => {
    const user = userEvent.setup();
    railwatchStore.setState({ config: { ...defaultConfig, interval: 20, query_timeout: 70,
      smart_rate: false, keep_alive: false, seat_prefer: "靠窗优先", train_code: "G101" } });
    const renderPage = () => render(<TripSetupPage busy={null} confirm={async () => false}
      runCommand={(async () => undefined) as CommandRunner} />);
    let page = renderPage();
    await user.click(screen.getByText("查询策略", { selector: "h2" }));
    await user.click(screen.getByRole("button", { name: "速度优先" }));
    expect(railwatchStore.getState().config).toMatchObject({ query_priority: "speed", request_mode: "fast",
      interval: 3, query_timeout: 20, smart_rate: true, keep_alive: true,
      seat_prefer: "靠窗优先", train_code: "G101", auto_submit: false, auto_alternate: false });
    expect(screen.getByText("3.0 ~ 3.6 秒")).toBeTruthy();
    await user.click(screen.getByLabelText("增加超时时间"));
    expect(screen.getByText(/已自定义/)).toBeTruthy();
    page.unmount();
    page = renderPage();
    await user.click(screen.getByText("查询策略", { selector: "h2" }));
    expect(screen.getByRole("button", { name: "速度优先" }).getAttribute("aria-pressed")).toBe("true");
    expect(railwatchStore.getState().config.query_timeout).toBe(21);
    await user.click(screen.getByRole("button", { name: "成功率优先" }));
    expect(railwatchStore.getState().config).toMatchObject({ query_priority: "reliability", request_mode: "conservative",
      interval: 6, query_timeout: 40, smart_rate: true, keep_alive: true });
    expect(screen.getByText("5.0 ~ 7.2 秒")).toBeTruthy();
  });

  test("restoring saved settings updates the selected priority and request mode", async () => {
    const user = userEvent.setup();
    const saved = { ...defaultConfig, query_priority: "speed" as const, request_mode: "balanced" as const,
      interval: 7.5, query_timeout: 51 };
    render(<TripSetupPage busy={null} confirm={async () => false}
      runCommand={(async () => saved) as CommandRunner} />);
    await user.click(screen.getByRole("button", { name: "恢复上次保存" }));
    await user.click(screen.getByText("查询策略", { selector: "h2" }));
    expect(screen.getByRole("button", { name: "速度优先" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("均衡模式")).toBeTruthy();
    expect(screen.getByText(/已自定义/)).toBeTruthy();
    expect(railwatchStore.getState().config.query_timeout).toBe(51);
  });

  test("normalizes train code input and keeps automation guarded by confirmation", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    await user.type(screen.getByLabelText("车次"), "g101");

    expect(railwatchStore.getState().config.train_code).toBe("G101");

    const autoSubmitSwitch = screen.getByRole("switch", {
      name: /自动提交已关闭.*支付由你完成/,
    });
    await user.click(autoSubmitSwitch);

    expect(confirm).toHaveBeenCalledWith(
      "启用自动提交",
      expect.stringContaining("自动提交"),
    );
    expect(railwatchStore.getState().config.auto_submit).toBe(false);
    expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "startMonitor")).toBe(false);
  });

  test("route favorites use saved personal trains and preserve their order", async () => {
    const user = userEvent.setup();
    railwatchStore.setState({ config: { ...defaultConfig, train_code: "" } });
    const runCommand = vi.fn(async (command: string) => command === "loadTripChoices" ? {
      recent_routes: [], favorites: [{ from_station: "北京", to_station: "上海", trains: ["G101", "D21"] }],
    } : undefined) as CommandRunner;

    render(
      <TripSetupPage
        busy={null}
        confirm={(async () => false) as ConfirmDialog}
        runCommand={runCommand}
      />,
    );

    await user.click(await screen.findByRole("button", { name: /应用 G101、D21/ }));
    expect(railwatchStore.getState().config.train_code).toBe("G101, D21");
    await user.click(screen.getByRole("button", { name: "上移 D21" }));
    expect(railwatchStore.getState().config.train_code).toBe("D21, G101");
    await user.click(screen.getByRole("button", { name: "交换出发站与到达站" }));
    expect(screen.queryByRole("button", { name: /应用 G101、D21/ })).toBeNull();
    expect(screen.getByText(/现有目标车次会保留/)).toBeTruthy();
  });

  test("official adult candidate can be selected while ambiguous and unsupported types stay disabled", async () => {
    const user = userEvent.setup();
    const runCommand = vi.fn(async (command: string) => command === "readPassengers" ? { items: [
      { name: "张三", ticket_type: "adult", identity_hint: "11***22", ambiguous: false },
      { name: "李四", ticket_type: "student", identity_hint: "33***44", ambiguous: false },
      { name: "王五", ticket_type: "adult", identity_hint: "55***66", ambiguous: true },
      { name: "赵六", ticket_type: "unknown", identity_hint: "", ambiguous: false },
    ], warning: null } : undefined) as CommandRunner;
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    await user.click(screen.getByRole("button", { name: "从官方页面读取乘客" }));
    await user.click(await screen.findByRole("button", { name: /张三.*成人/ }));
    expect(railwatchStore.getState().config.passengers).toBe("张三");
    expect(railwatchStore.getState().config.passenger_selections).toEqual([
      { name: "张三", ticket_type: "adult", identity_hint: "11***22" },
    ]);
    expect(screen.getByRole("button", { name: /李四.*票种不支持自动交易/ }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: /王五.*同名需人工核对/ }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: /赵六.*列表未标票种/ }).hasAttribute("disabled")).toBe(true);
    expect(screen.queryByText("张三 成人")).toBeNull();
  });

  test("account holder without an official type is offered and saved as a default adult", async () => {
    const user = userEvent.setup();
    const runCommand = vi.fn(async (command: string) => command === "readPassengers" ? { items: [
      { name: "本人", ticket_type: "adult", identity_hint: "11***22", ambiguous: false, default_adult: true },
    ], warning: null } : undefined) as CommandRunner;
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    await user.click(screen.getByRole("button", { name: "从官方页面读取乘客" }));
    await user.click(await screen.findByRole("button", { name: /本人.*默认成人/ }));
    expect(railwatchStore.getState().config.passengers).toBe("本人");
    expect(railwatchStore.getState().config.passenger_selections).toEqual([
      { name: "本人", ticket_type: "adult", identity_hint: "11***22" },
    ]);
  });

  test("passenger import disables repeat clicks, clears stale candidates and recovers after failure", async () => {
    const user = userEvent.setup();
    let rejectRead!: (reason: Error) => void;
    const read = vi.fn().mockResolvedValueOnce({ items: [
      { name: "张三", ticket_type: "adult", identity_hint: "11***22", ambiguous: false },
    ], warning: null }).mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectRead = reject; }));
    const runCommand = vi.fn(async (command: string) => command === "readPassengers" ? read() : undefined) as CommandRunner;
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    await user.click(screen.getByRole("button", { name: "从官方页面读取乘客" }));
    expect(await screen.findByRole("button", { name: /张三.*成人/ })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "从官方页面读取乘客" }));
    const loading = screen.getByRole("button", { name: "正在读取官方乘客…" });
    expect(loading.hasAttribute("disabled")).toBe(true);
    expect(screen.queryByRole("button", { name: /张三.*成人/ })).toBeNull();
    await user.click(loading);
    expect(read).toHaveBeenCalledTimes(2);
    await act(async () => rejectRead(new Error("unavailable")));
    expect(screen.getByText("读取未完成，请检查浏览器状态后重试。")).toBeTruthy();
    expect(screen.getByRole("button", { name: "从官方页面读取乘客" }).hasAttribute("disabled")).toBe(false);
  });

  test("passenger import is unavailable while monitoring owns the browser", async () => {
    const user = userEvent.setup();
    railwatchStore.setState({ status: { ...defaultStatus, monitoring: true } });
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    await user.click(screen.getByRole("button", { name: "从官方页面读取乘客" }));
    expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "readPassengers")).toBe(false);
    expect(screen.getByText("监控运行中，请停止监控后读取乘客。")).toBeTruthy();
  });

  test("a pending order keeps the browser on its page: no queries or passenger reads", async () => {
    const user = userEvent.setup();
    railwatchStore.setState({ status: { ...defaultStatus, order: { status: "pending_payment" } } });
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    for (const name of ["查询余票", "查询全部车次", "从官方页面读取乘客"]) {
      const button = screen.getByRole("button", { name });
      expect(button.hasAttribute("disabled")).toBe(true);
      await user.click(button);
    }
    expect(runCommand).not.toHaveBeenCalledWith("analyzeQuery", expect.anything());
    expect(runCommand).not.toHaveBeenCalledWith("readPassengers");
    expect(screen.getByText("有待支付或待核对的订单，受控浏览器需留给订单页，请先处理订单再查询。")).toBeTruthy();
    expect(screen.getByText("有待支付或待核对的订单，受控浏览器需留给订单页，请先处理订单再读取乘客。")).toBeTruthy();
  });

  test("draft recovery changes editing config without starting a task", async () => {
    const user = userEvent.setup();
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({ savedConfig: { ...defaultConfig }, tripInitialized: true,
      draftRead: { status: "available", warning: null, draft: { schema_version: 1, revision: 4,
        saved_at: Date.now() / 1000, config: { from_station_cn: "杭州", date: "bad-date", auto_submit: true } } } });
    render(<TripSetupPage busy={null} confirm={async () => false} runCommand={runCommand} />);
    await user.click(screen.getByRole("button", { name: "恢复草稿" }));
    expect(railwatchStore.getState().config).toMatchObject({ from_station_cn: "杭州", date: "bad-date", auto_submit: true });
    expect(screen.getByText("有未保存的修改")).toBeTruthy();
    expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "startMonitor")).toBe(false);
  });

  test("using the saved trip asks before replacing edits made since the recovery prompt appeared", async () => {
    const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    railwatchStore.getState().initializeTrip(defaultConfig, 1, { status: "available", warning: null,
      draft: { schema_version: 1, revision: 4, saved_at: 2, config: { train_code: "G19" } } });
    railwatchStore.getState().setConfig({ train_code: "G23" });
    render(<TripSetupPage busy={null} confirm={confirm} runCommand={async () => undefined} />);
    const button = screen.getByRole("button", { name: "使用已保存配置" });
    await userEvent.click(button);
    expect(railwatchStore.getState().config.train_code).toBe("G23");
    expect(railwatchStore.getState().draftRead.status).toBe("available");
    await userEvent.click(button);
    expect(railwatchStore.getState().config).toEqual(defaultConfig);
    expect(railwatchStore.getState().draftRead.status).toBe("missing");
  });

  test("groups all preferences without dashboard workflow", async () => {
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    expect(screen.getByRole("heading", { name: "路线与乘客" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "恢复上次保存" })).toBeTruthy();
    expect(screen.getByLabelText("出发站")).toBeTruthy();
    expect(screen.getByLabelText("到达站")).toBeTruthy();
    expect(screen.getByLabelText("出发日期")).toBeTruthy();
    expect(screen.getByRole("group", { name: "日期范围" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "席别" })).toBeTruthy();
    await userEvent.click(screen.getByText("查询策略", { selector: "h2" }));
    expect(
      (screen.getByRole("heading", { name: "定时启动" }).closest("details") as HTMLDetailsElement).open,
    ).toBe(true);
    expect(screen.getByRole("group", { name: "优先级" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "保存配置" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "查询余票" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "开始监控" })).toBeNull();
    expect(screen.queryByRole("button", { name: /高级选项/ })).toBeNull();
    expect(screen.queryByRole("list", { name: "监控流程" })).toBeNull();
    expect(screen.queryByText("高级选项")).toBeNull();
    expect(screen.getByText("自动提交已关闭")).toBeTruthy();
    expect(screen.getByText("自动候补已关闭")).toBeTruthy();
    expect(screen.getByRole("radiogroup", { name: "开始方式" })).toBeTruthy();
    expect(screen.getByRole("switch", { name: "保持会话" })).toBeTruthy();
    expect(screen.getByRole("switch", { name: "智能轮询" })).toBeTruthy();
  });

  test("swaps departure and arrival stations", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    await user.click(
      screen.getByRole("button", { name: "交换出发站与到达站" }),
    );

    expect(railwatchStore.getState().config.from_station_cn).toBe("上海");
    expect(railwatchStore.getState().config.to_station_cn).toBe("北京");
  });

  test("writes query timeout and supported date range into backend config shape", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    await user.click(screen.getByRole("button", { name: "±2天" }));
    await user.click(screen.getByText("查询策略", { selector: "h2" }));
    await user.click(screen.getByLabelText("增加超时时间"));

    expect(railwatchStore.getState().config.date_range).toBe("±2天");
    expect(railwatchStore.getState().config.query_timeout).toBe(41);
    expect(screen.getByRole("button", { name: "自定义" }).getAttribute("aria-pressed")).toBe("false");
    expect(screen.queryByRole("group", { name: "自定义日期" })).toBeNull();
  });

  test("date picker cannot start before today and shows no hint for a valid date", () => {
    railwatchStore.setState({
      config: { ...defaultConfig, date: isoDaysFromToday(3) },
    });

    render(
      <TripSetupPage
        busy={null}
        confirm={(async () => false) as ConfirmDialog}
        runCommand={(async () => undefined) as CommandRunner}
      />,
    );

    expect(screen.getByLabelText("出发日期").getAttribute("min")).toBe(
      todayIso(),
    );
    expect(screen.queryByText(/出发日期已过去/)).toBeNull();
    expect(screen.queryByText(/超出.*预售/)).toBeNull();
  });

  test("saving an expired departure date requires confirmation and respects a decline", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      config: { ...defaultConfig, date: "2020-01-01" },
      tripInitialized: true,
    });

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    expect(screen.getByText(/出发日期已过去/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "保存配置" }));

    expect(confirm).toHaveBeenCalledWith(
      "出发日期已过期",
      expect.stringContaining("2020-01-01"),
    );
    expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "saveConfig")).toBe(false);
  });

  test("saving an expired departure date proceeds after explicit confirmation", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => true) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      config: { ...defaultConfig, date: "2020-01-01" },
      tripInitialized: true,
    });

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    await user.click(screen.getByRole("button", { name: "保存配置" }));

    expect(confirm).toHaveBeenCalledTimes(1);
    expect(runCommand).toHaveBeenCalledWith(
      "saveConfig",
      { config: expect.objectContaining({ date: "2020-01-01" }) },
      "设置已保存",
    );
  });

  test("saving a valid date does not trigger the expired-date confirmation", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => false) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      config: { ...defaultConfig, date: isoDaysFromToday(3) },
      tripInitialized: true,
    });

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    await user.click(screen.getByRole("button", { name: "保存配置" }));

    expect(confirm).not.toHaveBeenCalled();
    expect(runCommand).toHaveBeenCalledWith(
      "saveConfig",
      { config: expect.anything() },
      "设置已保存",
    );
  });

  test("editing is locked until the saved trip has been loaded", async () => {
    railwatchStore.setState({ config: { ...defaultConfig, date: isoDaysFromToday(3) }, tripInitialized: false });
    render(<TripSetupPage busy={null} confirm={vi.fn(async () => true) as ConfirmDialog}
      runCommand={vi.fn(async () => undefined) as CommandRunner} />);

    // A fieldset disables descendants without setting their own `disabled` attribute.
    expect(screen.getByPlaceholderText("如：G1, G2, D3 或留空").matches(":disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "添加乘客" }).matches(":disabled")).toBe(true);
    expect(screen.getByRole("button", { name: /恢复上次保存/ }).matches(":disabled")).toBe(true);

    act(() => railwatchStore.getState().initializeTrip({ ...defaultConfig, passengers: "甲" }, 1,
      { status: "missing", draft: null, warning: null }));
    expect(screen.getByRole("button", { name: "添加乘客" }).matches(":disabled")).toBe(false);
    expect(screen.getByPlaceholderText("如：G1, G2, D3 或留空").matches(":disabled")).toBe(false);
    expect(railwatchStore.getState().editRevision).toBe(0);
  });

  test("saving is blocked until the saved trip has been loaded", async () => {
    const user = userEvent.setup();
    const confirm = vi.fn(async () => true) as ConfirmDialog;
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      config: { ...defaultConfig, date: isoDaysFromToday(3) },
      tripInitialized: false,
    });

    render(
      <TripSetupPage busy={null} confirm={confirm} runCommand={runCommand} />,
    );

    const saveButton = screen.getByRole("button", { name: "保存配置" }) as HTMLButtonElement;
    expect(saveButton.disabled).toBe(true);
    expect(screen.getByText(/已保存的行程尚未加载/)).toBeTruthy();
    await user.click(saveButton);
    expect(vi.mocked(runCommand).mock.calls.some(([command]) => command === "saveConfig")).toBe(false);
  });
});
