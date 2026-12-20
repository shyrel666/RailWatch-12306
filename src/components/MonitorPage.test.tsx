// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { defaultConfig, defaultRuntimeInfo, defaultStatus, railwatchStore } from "../store/railwatchStore";
import { MonitorPage } from "./MonitorPage";
import { isoDaysFromToday, todayIso } from "../lib/tripDate";
import type { CommandRunner } from "./componentTypes";
import { queryConfig, querySnapshot } from "../test/queryFixtures";

function resetStore() {
  railwatchStore.setState({
    rehearsalEnabled: false,
    runtime: { ...defaultRuntimeInfo, state: { ...defaultStatus } },
    status: { ...defaultStatus },
    config: { ...defaultConfig, train_code: "G101" },
    logs: [],
    results: [],
    queryViews: {},
    queryConfig: null,
    activeQuery: null,
    manualQueryPending: false,
    manualQueryError: null,
    editRevision: 0,
    tripInitialized: true,
    monitorLoops: 0,
    missingTargets: null,
    queryRenumber: null,
    hits: [],
    notifications: [],
    lastHumanAction: null,
    activePage: "购票监控",
    logPaused: false,
    eventPanelVisible: true,
  });
}

describe("MonitorPage", () => {
  beforeEach(resetStore);
  afterEach(cleanup);

  const prefill = {
    run_id: "prefill-original", fallback: false, submissions: 0,
    candidates: [{ train: "G8843", date: "2026-11-22", from: "大兴机场", to: "天津西", seat: "二等座",
      status: "armed", confirmed: false, bound: false }],
  };

  test("armed prefill explains zero queries and shows the prepared trip", () => {
    const config = { ...defaultConfig, timer_enabled: true, sale_at: new Date(Date.now() + 60_000).toISOString() };
    railwatchStore.setState({ config, status: { ...defaultStatus, monitoring: true, current_config: config,
      task: { run_id: "prefill-original", status: "waiting" }, prefill } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByText("余票查询次数").parentElement?.textContent).toContain("0");
    expect(screen.getByText("预填提交次数").parentElement?.textContent).toContain("0");
    expect(screen.getByText("预填已就绪，到点后直接购票")).toBeTruthy();
    expect(screen.queryByText("暂无查询结果")).toBeNull();
    expect(screen.queryByText("暂无命中")).toBeNull();
    expect(screen.getByRole("heading", { name: "官方预填进度" })).toBeTruthy();
    expect(screen.getByRole("table").textContent).toContain("大兴机场 → 天津西");
  });

  test("a timed run that prepared without the requested prefill says why", () => {
    const config = { ...defaultConfig, timer_enabled: true, auto_submit: true, sale_at: new Date(Date.now() + 60_000).toISOString() };
    const waiting = { ...defaultStatus, monitoring: true, current_config: config, task: { run_id: "no-prefill", status: "waiting" } };
    railwatchStore.setState({ config, status: { ...waiting, prefill_notice: "距起售不足 90 秒，直接采用常规查询准备" } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByText("本次未使用官方预填")).toBeTruthy();
    expect(screen.getByText("距起售不足 90 秒，直接采用常规查询准备。到点后按常规余票查询执行，自动提交设置不变。")).toBeTruthy();
    expect(screen.getByText("未使用预填，到点后常规查询")).toBeTruthy();
    expect(screen.queryByText("预填已就绪，到点后直接购票")).toBeNull();
    // An ordinary timed run, an armed pre-fill and a stopped task show no notice.
    for (const status of [waiting, { ...waiting, prefill, prefill_notice: "过期的原因" },
      { ...waiting, monitoring: false, prefill_notice: "距起售不足 90 秒" }]) {
      act(() => railwatchStore.setState({ status }));
      expect(screen.queryByText("本次未使用官方预填")).toBeNull();
      expect(screen.queryByText("未使用预填，到点后常规查询")).toBeNull();
    }
  });

  test.each([
    ["12306 夜间维护休眠中，05:00 恢复", "夜间维护休眠", "12306 夜间维护休眠中，05:00 恢复", "距恢复监控"],
    ["等待自动停止时间", "等待自动停止", "监控将在定时开始查询前停止", "距自动停止"],
  ])("%s shows its own countdown with a scheduled sale time", (status_message, heading, message, caption) => {
    const config = { ...defaultConfig, timer_enabled: true,
      sale_at: new Date(Date.now() + 60_000).toISOString() };
    railwatchStore.setState({ config, status: { ...defaultStatus, monitoring: true, current_config: config,
      status_message,
      task: { run_id: "maintenance", status: "waiting", next_query_at: Date.now() / 1000 + 3600 } } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    const board = within(screen.getByRole("region", { name: "监控控制" }));
    expect(board.getByRole("heading", { name: heading })).toBeTruthy();
    expect(board.getByText(message)).toBeTruthy();
    expect(board.getByText(caption)).toBeTruthy();
    expect(screen.queryByText("距定时开售")).toBeNull();
  });

  test("starting a monitoring run confirms eligible custom dates in order", async () => {
    const date = isoDaysFromToday(1);
    const custom_dates = [isoDaysFromToday(3), date, isoDaysFromToday(16)];
    const config = { ...defaultConfig, date, date_range: "自定义", custom_dates };
    railwatchStore.setState({ config });
    const runCommand = vi.fn(async () => undefined);
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    await userEvent.click(screen.getByRole("button", { name: "启动监控" }));
    expect(runCommand).toHaveBeenCalledWith("startMonitor", { config, expected_dates: custom_dates.slice(0, 2) });
  });

  test("prefill payment shows one confirmation without manufacturing query rows or hits", () => {
    railwatchStore.setState({ status: { ...defaultStatus, monitoring: true,
      task: { run_id: "recovery", status: "pending_payment" },
      order: { status: "pending_payment", order_id: "E123456", recovery_required: false },
      prefill: { ...prefill, submissions: 1, candidates: [{ ...prefill.candidates[0], status: "pending_payment", confirmed: true, bound: true }] },
    } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByText("余票查询次数").parentElement?.textContent).toContain("0");
    expect(screen.getByText("预填提交次数").parentElement?.textContent).toContain("1");
    expect(screen.getByText("已绑定官方订单")).toBeTruthy();
    expect(screen.queryByText("暂无查询结果")).toBeNull();
    expect(railwatchStore.getState().hits).toEqual([]);
    expect(railwatchStore.getState().results).toEqual([]);
  });

  test("recovery retains fallback query evidence but a new run clears it", () => {
    const snapshot = querySnapshot();
    const original = { ...defaultStatus, monitoring: true, task: { run_id: "prefill-original", sequence: 1 },
      prefill: { ...prefill, fallback: true } };
    railwatchStore.setState({ status: original, monitorLoops: 3, queryConfig,
      queryViews: { first: { owner: "run", latest: snapshot, success: snapshot } }, results: snapshot.rows });
    railwatchStore.getState().applyState({ ...original, task: { run_id: "recovery", sequence: 1 } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByText("余票查询次数").parentElement?.textContent).toContain("3");
    expect(screen.getByRole("heading", { name: "余票查询结果" })).toBeTruthy();
    expect(railwatchStore.getState().results).toEqual(snapshot.rows);
    act(() => railwatchStore.getState().applyState({ ...defaultStatus, monitoring: true,
      task: { run_id: "new-run", sequence: 1 }, prefill: null }));
    expect(railwatchStore.getState().monitorLoops).toBe(0);
    expect(screen.queryByRole("heading", { name: "官方预填进度" })).toBeNull();
  });

  test("automation still shows both flags without the removed adjustment link", () => {
    railwatchStore.setState({ config: { ...defaultConfig, auto_submit: true, auto_alternate: false } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    const card = screen.getByRole("heading", { name: "自动化" }).closest<HTMLElement>(".st-automation-flags")!;
    expect(within(card).getByText("自动提交").parentElement?.textContent).toContain("已开启");
    expect(within(card).getByText("自动候补").parentElement?.textContent).toContain("关闭");
    expect(within(card).queryByRole("button", { name: "调整自动化" })).toBeNull();
    expect(screen.queryByText("调整自动化")).toBeNull();
  });

  test("running date strategy comes from the launch snapshot", () => {
    railwatchStore.setState({ config: { ...defaultConfig, date_strategy: "inventory_first" },
      status: { ...defaultStatus, monitoring: true,
        current_config: { ...defaultConfig, date_range: "±1天", date_strategy: "preferred_date" } } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.getByLabelText("本次日期策略").textContent).toContain("先查首选日期");
    expect(screen.getByLabelText("本次日期策略").textContent).not.toContain("限时扫描多日期现票");
  });

  test("rehearsal is hidden until enabled and disappears when disabled", () => {
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.queryByRole("region", { name: "起售彩排" })).toBeNull();
    act(() => railwatchStore.getState().setRehearsalEnabled(true));
    expect(screen.getByRole("region", { name: "起售彩排" })).toBeTruthy();
    act(() => railwatchStore.getState().setRehearsalEnabled(false));
    expect(screen.queryByRole("region", { name: "起售彩排" })).toBeNull();
  });

  test("explains an unrestricted seat before starting automation and recovers after selection", async () => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso(), train_code: "G9",
      passengers: "测试乘客", auto_submit: true, seat_keyword: "" } });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    expect(screen.getByText("自动化配置待完善")).toBeTruthy();
    expect(screen.getByText(/请选择明确席别/)).toBeTruthy();
    expect(screen.queryByText("行程已配置，可启动监控")).toBeNull();
    const start = screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    await userEvent.click(start);
    expect(runCommand).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "完善自动化配置" }));
    expect(railwatchStore.getState().pageSection).toBe("trip-basics");
    act(() => railwatchStore.getState().setConfig({ seat_keyword: "二等座" }));
    expect(start.disabled).toBe(false);
    expect(screen.queryByText("自动化配置待完善")).toBeNull();
    await userEvent.click(start);
    expect(runCommand).toHaveBeenCalledWith("startMonitor", expect.objectContaining({
      config: expect.objectContaining({ seat_keyword: "二等座", auto_submit: true }),
    }));
  });

  test("allows unrestricted seats for monitoring without automation", () => {
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso(), seat_keyword: "",
      train_code: "", passengers: "", auto_submit: false, auto_alternate: false } });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect((screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  test("running route results cannot be applied to a different next-run draft route", () => {
    const snapshot = querySnapshot();
    const draft = { ...queryConfig, from_station_cn: "广州", to_station_cn: "深圳", train_code: "G6001" };
    railwatchStore.setState({ config: draft,
      status: { ...defaultStatus, monitoring: true, current_config: queryConfig },
      queryConfig, queryViews: { first: { owner: "run", latest: snapshot, success: snapshot } }, results: snapshot.rows,
    });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    expect(screen.queryByRole("checkbox", { name: /选择.*G101/ })).toBeNull();
    expect(screen.getByText(/部分查询结果与当前草稿的路线或日期不一致/)).toBeTruthy();
    expect(railwatchStore.getState().config).toEqual(draft);
  });

  test("applying matching running results preserves the draft's train priority", async () => {
    const snapshot = querySnapshot();
    railwatchStore.setState({ config: { ...queryConfig, train_code: "G202" },
      status: { ...defaultStatus, monitoring: true, current_config: queryConfig },
      queryConfig, queryViews: { first: { owner: "run", latest: snapshot, success: snapshot } }, results: snapshot.rows,
    });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: /选择.*G101/ }));
    await user.click(screen.getByRole("button", { name: /将选中车次加入行程/ }));
    expect(railwatchStore.getState().config.train_code).toBe("G202, G101");
    expect(railwatchStore.getState().status.current_config.train_code).toBe("G101");
  });

  test("results cannot be added to the trip before the saved trip loads", async () => {
    const snapshot = querySnapshot();
    railwatchStore.setState({ config: { ...queryConfig, train_code: "" }, tripInitialized: false,
      queryConfig, queryViews: { first: { owner: "manual", latest: snapshot, success: snapshot } }, results: snapshot.rows,
    });
    render(<MonitorPage busy={null} runCommand={vi.fn(async () => undefined)} />);
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: /选择.*G101/ }));
    await user.click(screen.getByRole("button", { name: /将选中车次加入行程/ }));
    expect(screen.getByText(/已保存的行程尚未加载/)).toBeTruthy();
    expect(railwatchStore.getState().config.train_code).toBe("");
    expect(railwatchStore.getState().editRevision).toBe(0);
  });

  test("keeps monitor controls gated by query and monitoring state", async () => {
    const user = userEvent.setup();
    const runCommand = vi.fn(async () => undefined) as CommandRunner;

    render(<MonitorPage busy={null} runCommand={runCommand} />);

    expect((screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /停止/ }) as HTMLButtonElement).disabled).toBe(true);

    act(() => {
      railwatchStore.setState({
        status: { ...defaultStatus, query_ready: false, monitoring: false, summary: "配置有效" },
        config: { ...defaultConfig, date: todayIso(), train_code:"G101" },
      });
    });

    await user.click(screen.getByRole("button", { name: /启动监控/ }));

    expect(runCommand).toHaveBeenCalledWith("startMonitor", expect.objectContaining({
      config: expect.objectContaining({ train_code: "G101" }), expected_dates: expect.arrayContaining([todayIso()]),
    }));

    act(() => {
      railwatchStore.setState({
        status: { ...defaultStatus, query_ready: true, monitoring: true, summary: "监控中" },
      });
    });

    expect((screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement).disabled).toBe(true);

    await user.click(screen.getByRole("button", { name: /停止/ }));

    expect(runCommand).toHaveBeenCalledWith("stopMonitor");
  });

  test("start sends an immutable snapshot for the main-process confirmation", async () => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso(), train_code: "G101", seat_keyword: "二等座" }, editRevision: 1 });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    await userEvent.setup().click(screen.getByRole("button", { name: /启动监控/ }));
    act(() => railwatchStore.getState().setConfig({ train_code: "G102" }));
    expect(runCommand).toHaveBeenCalledWith("startMonitor", expect.objectContaining({ config: expect.objectContaining({ train_code: "G101" }) }));
    expect(vi.mocked(runCommand).mock.calls[0][1]).not.toHaveProperty("confirmed");
  });

  test("surfaces and dismisses a human-action handoff banner", async () => {
    const user = userEvent.setup();

    act(() => {
      railwatchStore.setState({
        lastHumanAction: {
          title: "需要人工操作",
          message: "候补需要人工核验，请在浏览器中完成。",
          train_code: "G101",
        },
      });
    });

    const { container } = render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);

    expect(screen.getByText("候补需要人工核验，请在浏览器中完成。")).toBeTruthy();

    const closeButton = container.querySelector(".ant-alert-close-icon");
    expect(closeButton).not.toBeNull();
    await user.click(closeButton as HTMLElement);

    expect(railwatchStore.getState().lastHumanAction).toBeNull();
    expect(screen.queryByText("候补需要人工核验，请在浏览器中完成。")).toBeNull();
  });

  test("pending orders show payment evidence and can focus the browser during monitoring", async () => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({ status: { ...defaultStatus, monitoring: true, order: {
      status: "pending_payment", order_id: "E123456", review: {
        payment_deadline_at: Date.now() / 1000 + 240, ticket_price: "661.0", seat_assignments: ["09车02A号"],
      },
    } } });
    render(<MonitorPage busy="continueOrder" runCommand={runCommand} />);
    const order = within(document.getElementById("monitor-attention")!);
    expect(order.getByRole("timer")).toBeTruthy();
    expect(order.getByText("¥661.0")).toBeTruthy();
    expect(order.getByText("09车02A号")).toBeTruthy();
    expect(runCommand).not.toHaveBeenCalled();
    await userEvent.click(order.getByRole("button", { name: "切到受控浏览器" }));
    expect(runCommand).toHaveBeenCalledExactlyOnceWith("focusBrowser");
  });

  test.each(["verification", "unknown"])("offers the browser in the %s order and human handoff alerts", async status => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      status: { ...defaultStatus, order: { status } },
      lastHumanAction: { title: "需要人工操作", message: "请核对官方页面。" },
    });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    for (const id of ["monitor-attention", "monitor-human"]) {
      await userEvent.click(within(document.getElementById(id)!).getByRole("button", { name: "切到受控浏览器" }));
    }
    expect(vi.mocked(runCommand).mock.calls).toEqual([["focusBrowser"], ["focusBrowser"]]);
  });

  test("shows the backend loop count as the query count", () => {
    act(() => {
      railwatchStore.setState({
        status: { ...defaultStatus, query_ready: true, monitoring: true },
        monitorLoops: 12,
        results: [{ train: "G55", raw: "G55 北京 上海 二等座 有" }],
      });
    });

    render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);

    expect(screen.getByText("12")).toBeTruthy();
    expect(screen.getByText("G55")).toBeTruthy();
  });

  test("warns about a target train the running task keeps missing, only for that run", () => {
    const missingTargets = { run_id: "run", rounds: 3, items: [{ train: "K1234", date: "2026-11-25" }] };
    act(() => {
      railwatchStore.setState({ status: { ...defaultStatus, monitoring: true, task: { run_id: "run", status: "querying" } }, missingTargets });
    });
    const { rerender } = render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);
    expect(screen.getByText("目标车次可能已换号")).toBeTruthy();
    expect(screen.getByText(/K1234（2026-11-25）已连续 3 次不在查询结果中/)).toBeTruthy();

    act(() => {
      railwatchStore.setState({ status: { ...defaultStatus, monitoring: true, task: { run_id: "next", status: "querying" } } });
    });
    rerender(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);
    expect(screen.queryByText("目标车次可能已换号")).toBeNull();
  });

  const candidate = { train: "N1234", from_station: "上海虹桥", to_station: "南京南", departure_time: "08:00",
    arrival_time: "10:05", arrival_day_offset: 0, seen_date: "2026-11-20" };

  test("after the run stops, a matched new number replaces the old one in the trip and the route's favorites", async () => {
    const calls: [string, Record<string, unknown> | undefined][] = [];
    const runCommand = (async (command: string, payload?: Record<string, unknown>) => {
      calls.push([command, payload]);
      return command === "loadTripChoices" ? { recent_routes: [], favorites: [
        { from_station: defaultConfig.from_station_cn, to_station: defaultConfig.to_station_cn, trains: ["K1234", "G7"] },
      ] } : undefined;
    }) as CommandRunner;
    act(() => {
      railwatchStore.setState({ config: { ...defaultConfig, train_code: "K1234, G101" },
        status: { ...defaultStatus, monitoring: false, task: { run_id: "run", status: "stopped" } },
        missingTargets: { run_id: "run", rounds: 3, items: [{ train: "K1234", date: "2026-11-25", candidates: [candidate] }] } });
    });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    expect(screen.getByText("K1234 → N1234")).toBeTruthy();
    expect(screen.getByText(/上海虹桥 08:00 → 南京南 10:05，与 2026-11-20 记录的 K1234 一致/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "替换为 N1234" }));
    expect(railwatchStore.getState().config.train_code).toBe("K1234, G101");
    await userEvent.click(await screen.findByRole("button", { name: /^替\s*换$/ }));
    expect(railwatchStore.getState().config.train_code).toBe("N1234, G101");
    await vi.waitFor(() => expect(calls.at(-1)).toEqual(["saveTrainFavorites",
      { from_station: defaultConfig.from_station_cn, to_station: defaultConfig.to_station_cn, trains: ["N1234", "G7"] }]));
    expect(screen.queryByText("目标车次可能已换号")).toBeNull();
  });

  test("a running task's match edits only the draft and says so", () => {
    act(() => {
      railwatchStore.setState({ config: { ...defaultConfig, train_code: "K1234" },
        status: { ...defaultStatus, monitoring: true, task: { run_id: "run", status: "querying" } },
        missingTargets: { run_id: "run", rounds: 3, items: [{ train: "K1234", date: "2026-11-25", candidates: [candidate] }] } });
    });
    render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);
    expect(screen.getByRole("button", { name: "替换为 N1234" })).toBeTruthy();
    expect(screen.getByText(/当前任务仍按原车次运行，停止后重新启动生效/)).toBeTruthy();
  });

  test("a manual query shows matches only for trains still in the trip", () => {
    act(() => {
      railwatchStore.setState({ config: { ...defaultConfig, train_code: "K1234" }, queryConfig: { ...defaultConfig, train_code: "K1234" },
        queryRenumber: { request_id: "q", items: [{ train: "K1234", date: "2026-11-25", candidates: [candidate] },
          { train: "K5678", date: "2026-11-25", candidates: [{ ...candidate, train: "N5678" }] }] } });
    });
    render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);
    const alert = document.getElementById("query-renumber")!;
    expect(within(alert).getByText("K1234 → N1234")).toBeTruthy();
    expect(within(alert).queryByText("K5678 → N5678")).toBeNull();
  });

  test("pending order blocks new submission and continues only the saved intent", async () => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso() }, status: {
      ...defaultStatus, order: { status: "pending_payment", stage: "alternate_pending_payment", label: "候补待支付", order_id: "E123456", intent: { intent_id: "saved", kind: "alternate", train_code: "G1", seat: "二等座", date: todayIso() }, order_revision: "rev" },
    } });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    expect(screen.getByText("候补待支付")).toBeTruthy();
    expect((screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement).disabled).toBe(true);
    await userEvent.setup().click(screen.getByRole("button", { name: "继续核对" }));
    expect(runCommand).toHaveBeenCalledWith("continueOrder", { intent_id: "saved", order_revision: "rev" });
  });

  test("missing identity, missing permission and stopping never expose unsafe actions", () => {
    const intent = { intent_id: "saved", kind: "alternate", train_code: "G1", seat: "二等座", date: todayIso() };
    const order = { status: "unknown", order_revision: "rev", recovery_required: true };
    railwatchStore.setState({ status: { ...defaultStatus, order } });
    render(<MonitorPage busy={null} runCommand={vi.fn() as CommandRunner} />);
    expect(screen.queryByRole("button", { name: "继续核对" })).toBeNull();
    act(() => railwatchStore.setState({ status: { ...defaultStatus, order: { ...order, intent } } }));
    expect(screen.queryByText("结束本次核对")).toBeNull();
    act(() => railwatchStore.setState({ status: { ...defaultStatus, task: { status: "stopping" },
      order: { ...order, intent, can_dismiss: true } } }));
    expect(screen.queryByRole("button", { name: "继续核对" })).toBeNull();
    expect(screen.queryByText("结束本次核对")).toBeNull();
  });

  test("legacy time without a full sale date cannot silently start tomorrow", () => {
    railwatchStore.setState({ config: { ...defaultConfig, date: todayIso(), timer_enabled: true, target_time: "08:00:00", sale_at: "" } });
    render(<MonitorPage busy={null} runCommand={(async () => undefined) as CommandRunner} />);
    expect((screen.getByRole("button", { name: /启动监控/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  test("history risk banner links to Order Center and stuck unresolved order offers manual resolve", async () => {
    const runCommand = vi.fn(async () => undefined) as CommandRunner;
    railwatchStore.setState({
      config: { ...defaultConfig, date: todayIso(), auto_submit: true },
      status: {
        ...defaultStatus,
        history_scan: { state: "blocked", count: 2 },
        order: {
          status: "unknown", order_revision: "rev-2", recovery_required: true,
          can_dismiss: false, can_manual_resolve: true,
          intent: { intent_id: "stuck-1", kind: "regular", train_code: "G7", seat: "一等座", date: todayIso() },
        },
      },
    });
    render(<MonitorPage busy={null} runCommand={runCommand} />);
    await userEvent.setup().click(screen.getByRole("button", { name: "已核实，解除锁定" }));
    expect(runCommand).toHaveBeenCalledWith("manualResolveOrder", { intent_id: "stuck-1", order_revision: "rev-2" }, "已记录人工核实并解除锁定");
    await userEvent.setup().click(screen.getByRole("button", { name: "前往订单中心" }));
    expect(railwatchStore.getState().activePage).toBe("订单中心");
  });
});
