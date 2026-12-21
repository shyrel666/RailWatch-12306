// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { getCommandConfirmation } from "../electron/ipcSecurity";
import { RailWatchApp } from "./App";
import { MonitorNotice, MonitorReview } from "./components/MonitorConfirmation";
import { railwatchApi } from "./lib/railwatchApi";
import { defaultConfig, defaultRuntimeInfo } from "./store/railwatchStore";

vi.mock("./components/Shell", () => ({ ShellLayout: () => null }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const trip = {
  date: "2026-12-23", from_station_cn: "北京", to_station_cn: "上海",
  train_code: "G17", seat_keyword: "一等座", passengers: "李南",
  auto_submit: true, auto_alternate: true, alternate_deadline: "开车前1小时",
};

test.each([false, true])("the monitor dialog shows the pending trip and answers once (accepted=%s)", async accepted => {
  const requests = vi.spyOn(railwatchApi, "onConfirmRequest");
  const answer = vi.spyOn(railwatchApi, "respondConfirmation");
  vi.spyOn(railwatchApi, "command").mockImplementation(async name => {
    if (name === "getRuntimeInfo") return defaultRuntimeInfo;
    if (name === "loadTripState") return { saved_config: defaultConfig, draft: { status: "missing" } };
    if (name === "loadPreferences") return { theme: "light", notification_settings: {} };
    return {};
  });
  render(<RailWatchApp />);
  const prompt = getCommandConfirmation("startMonitor", { config: trip })!;
  await act(async () => requests.mock.lastCall![0]({ id: "start", ...prompt }));
  const ticket = await screen.findByRole("region", { name: "本次行程" });
  expect(ticket.textContent).toContain("北京至上海");
  expect(ticket.textContent).toContain("2026年12月23日周三");
  expect(ticket.textContent).toContain("G17一等座");
  expect(ticket.textContent).toContain("李南");
  expect(screen.getByText("立即开始")).toBeTruthy();
  expect(screen.getByText(/与本次行程完全一致/)).toBeTruthy();
  expect(screen.getByText("首个可用组合")).toBeTruthy();
  expect(screen.getByText("开车前1小时截止兑现")).toBeTruthy();
  expect(screen.getByText("不接受新增列车")).toBeTruthy();
  expect(screen.getByText(/二等座静音车厢提示.*标准候补条款/)).toBeTruthy();
  expect(screen.getByText("仅授权本次监控")).toBeTruthy();
  expect(screen.getByText(/预付款.*须本人在官网完成/)).toBeTruthy();
  expect(answer).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: accepted ? "确认启动" : /取\s*消/ }));
  await waitFor(() => expect(answer.mock.calls).toEqual([["start", accepted]]));
});

test("the detailed layout preserves execution dates, priority, Beijing times and new-train limits", () => {
  const config = {
    ...trip, train_code: "G21；G17 G19", seat_keyword: "商务座，一等座", passengers: "李南、A B",
    timer_enabled: true, sale_at: "2026-12-21T16:30:00Z", auto_stop_at: "2026-12-23T00:30:00.123456+08:00",
    alternate_mode: "multiple", alternate_max_combinations: 4, alternate_accept_new_trains: true,
    alternate_new_train_windows: [{ date: "2026-12-24", start_hour: 0, end_hour: 24 }],
    order_watch_interval_seconds: 90, maintenance_sleep: false, password: "never-forward-this",
  };
  const dates = ["2026-12-24", "2026-12-26"];
  const prompt = getCommandConfirmation("startMonitor", { config, expected_dates: dates }, { maintenanceSleep: true })!;
  expect(JSON.stringify(prompt)).not.toContain(config.password);
  const { container } = render(<MonitorReview data={prompt.monitor!} />);
  expect([...container.querySelectorAll("time")].map(el => el.dateTime)).toEqual(dates);
  for (const value of ["G21、G17、G19", "商务座、一等座", "李南、A B", "2026-12-22 00:30:00", "北京时间",
    "2026-12-23 00:30:00.123456", "周二 23:30 起", "最多 4 个已选组合", "2026-12-24 00:00–24:00",
    "区间包含同城站", "每 90 秒"]) expect(container.textContent).toContain(value);
});

test("notification-only runs omit inactive authorizations, stale timers and unrelated order tracking", () => {
  const config = { ...trip, auto_submit: false, auto_alternate: false, timer_enabled: false,
    sale_at: "2026-12-21T16:30:00Z", maintenance_sleep: true, order_watch_enabled: true };
  const data = getCommandConfirmation("startMonitor", { config })!.monitor!;
  const { container } = render(<><MonitorReview data={data} /><MonitorNotice data={data} /></>);
  expect(container.textContent).toContain("仅查询余票并提醒");
  expect(container.textContent).toContain("立即开始");
  expect(container.textContent).not.toMatch(/授权|候补|订单核对|16:30|维护休眠/);
});
