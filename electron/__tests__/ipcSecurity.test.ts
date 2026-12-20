import path from "node:path";
import { describe, expect, test } from "vitest";
import {
  consumeExportPathGrant,
  developmentRendererUrl,
  getCommandConfirmation,
  isAllowedExternalUrl,
  isExportPathAllowed,
  isRailWatchCommand,
  isTrustedRailWatchUrl,
  recordExportPathGrant,
} from "../ipcSecurity";

describe("ipcSecurity", () => {
  test("accepts only known RailWatch runtime commands", () => {
    expect(isRailWatchCommand("getRuntimeInfo")).toBe(true);
    expect(isRailWatchCommand("checkLogin")).toBe(true);
    expect(isRailWatchCommand("stationSaleTimes")).toBe(true);
    expect(isRailWatchCommand("clearLocalData")).toBe(true);
    for (const command of ["loadTripPresets", "saveTripPreset", "deleteTripPreset", "exportTripBundle", "importTripBundle"]) {
      expect(isRailWatchCommand(command)).toBe(true);
    }
    expect(isRailWatchCommand("shell")).toBe(false);
  });

  test("only unpackaged loopback servers can supply the renderer", () => {
    for (const url of ["https://example.org", "file:///tmp/page", "http://localhost.example", "http://user@localhost"]) {
      expect(developmentRendererUrl(false, url)).toBeUndefined();
    }
    for (const url of ["http://127.0.0.1:5173/", "http://[::1]:5173/", "http://localhost:5173/"]) {
      expect(developmentRendererUrl(true, url)).toBeUndefined();
      expect(developmentRendererUrl(false, url)).toBe(url);
    }
  });

  test("trusts only the configured renderer URL", () => {
    expect(isTrustedRailWatchUrl("http://127.0.0.1:5173/settings", "http://127.0.0.1:5173")).toBe(true);
    expect(isTrustedRailWatchUrl("http://localhost:5173/settings", "http://127.0.0.1:5173")).toBe(false);
    expect(isTrustedRailWatchUrl("file:///app/dist/index.html", "file:///app/dist/index.html")).toBe(true);
    expect(isTrustedRailWatchUrl("file:///app/dist/other.html", "file:///app/dist/index.html")).toBe(false);
  });

  test("opens only https GitHub links externally", () => {
    expect(isAllowedExternalUrl("https://github.com/shyrel666/RailWatch-12306")).toBe(true);
    expect(isAllowedExternalUrl("https://github.com/shyrel666/RailWatch-12306/releases")).toBe(true);
    expect(isAllowedExternalUrl("http://github.com/shyrel666/RailWatch-12306")).toBe(false);
    expect(isAllowedExternalUrl("https://gist.github.com/example")).toBe(false);
    expect(isAllowedExternalUrl("https://github.com.evil.example/")).toBe(false);
    expect(isAllowedExternalUrl("file:///C:/Windows/System32/calc.exe")).toBe(false);
    expect(isAllowedExternalUrl("javascript:alert(1)")).toBe(false);
    expect(isAllowedExternalUrl(42)).toBe(false);
  });

  test("allows only the specific official sale-time page", () => {
    expect(isAllowedExternalUrl("https://kyfw.12306.cn/index/view/infos/sale_time.html")).toBe(true);
    expect(isAllowedExternalUrl("https://kyfw.12306.cn/otn/login/init")).toBe(false);
    expect(isAllowedExternalUrl("https://kyfw.12306.cn/index/view/infos/sale_time.html?url=evil")).toBe(false);
    expect(isAllowedExternalUrl("https://kyfw.12306.cn.evil.example/index/view/infos/sale_time.html")).toBe(false);
  });

  test("requires main-process confirmation for destructive or automated commands", () => {
    const clearPrompt = getCommandConfirmation("clearLocalData", {});
    expect(clearPrompt).toMatchObject({ title: "清除本地数据" });
    expect(clearPrompt?.message).toContain("更新缓存");
    expect(getCommandConfirmation("closeBrowser", {})).toMatchObject({ title: "关闭浏览器" });
    expect(getCommandConfirmation("startMonitor", { config: { auto_submit: true } })).toMatchObject({ title: "核对本次监控" });
    expect(getCommandConfirmation("startMonitor", { config: { auto_alternate: true } })).toMatchObject({ title: "核对本次监控" });
    expect(getCommandConfirmation("startMonitor", { confirmed: true, config: { auto_submit: false, auto_alternate: false } })).toMatchObject({ title: "核对本次监控" });
    expect(isRailWatchCommand("manualResolveOrder")).toBe(true);
    const startPrompt = getCommandConfirmation("startMonitor", { config: { auto_submit: true, auto_alternate: true } });
    expect(startPrompt?.facts).toBeUndefined();
    expect(clearPrompt?.facts).toBeUndefined();
    const manualPrompt = getCommandConfirmation("manualResolveOrder", { intent_id: "i-1", order_revision: "1-abc" }, {
      orderSummary: {
        kind: "alternate",
        date: "2026-12-20", train_code: "G531", from_station: "北京南", to_station: "上海虹桥", seat: "二等座",
        order_id: "DD0004070170000400",
        official_status: "pending_payment",
        official_verified_at: 1797672834,
        review: { payment_deadline_at: 1797674034 },
        history_risks: ["待支付或生效后缺少可信终态"],
      },
    });
    expect(manualPrompt).toMatchObject({ title: "确认人工核实并解除锁定", danger: true });
    expect(manualPrompt?.facts?.map(fact => fact.label)).toEqual(["行程", "单号", "官网状态", "风险"]);
    expect(manualPrompt?.facts?.find(fact => fact.label === "官网状态")?.value).toContain("候补待支付");
    expect(manualPrompt?.facts?.find(fact => fact.label === "官网状态")?.value).toContain("支付截止");
    expect(manualPrompt?.notes?.join("\n")).toContain("不会取消 12306 官网订单");
    expect(manualPrompt?.message).toContain("G531");
    expect(manualPrompt?.message).toContain("DD0004070170000400");
    expect(manualPrompt?.message).toContain("不会取消 12306 官网订单");

    const invalidDatePrompt = getCommandConfirmation("manualResolveOrder", { intent_id: "i-bad", order_revision: "1-abc" }, {
      orderSummary: {
        kind: "regular",
        official_status: "pending_payment",
        official_verified_at: 1e16,
        review: { payment_deadline_at: 1e16 },
      },
    });
    expect(invalidDatePrompt?.facts?.find(fact => fact.label === "官网状态")?.value).toBe("待支付");
  });

  test("allows the trusted renderer to focus the existing browser without confirmation", () => {
    expect(isRailWatchCommand("focusBrowser")).toBe(true);
    expect(getCommandConfirmation("focusBrowser", {})).toBeNull();
  });

  test("allows export paths only after the save dialog granted them", () => {
    const grants = new Set<string>();
    const chosenPath = path.join("C:", "Users", "test", "events.txt");
    const otherPath = path.join("C:", "Users", "test", "other.txt");

    expect(isExportPathAllowed("exportLog", { path: chosenPath }, grants)).toBe(false);
    recordExportPathGrant(chosenPath, grants);
    expect(isExportPathAllowed("exportLog", { path: chosenPath }, grants)).toBe(true);
    expect(isExportPathAllowed("exportLog", { path: otherPath }, grants)).toBe(false);

    consumeExportPathGrant("exportLog", { path: chosenPath }, grants);
    expect(isExportPathAllowed("exportLog", { path: chosenPath }, grants)).toBe(false);
    expect(isExportPathAllowed("exportLog", {}, grants)).toBe(true);
  });

  test("summarizes scheduled maintenance and auto-stop only when configured", () => {
    const autoStopAt = "2026-11-25T00:30:00+08:00";
    const combined = getCommandConfirmation("startMonitor", {
      config: { maintenance_sleep: false, auto_stop_at: autoStopAt },
    }, { maintenanceSleep: true })?.message;
    expect(combined).toContain("夜间维护休眠：常规 01:00–05:00（周二 23:30 起）自动暂停，05:00 恢复（北京时间）");
    expect(combined).toContain(`自动停止时间（北京时间）：${autoStopAt}`);

    const onlyAutoStop = getCommandConfirmation("startMonitor", { auto_stop_at: autoStopAt })?.message;
    expect(onlyAutoStop).toContain(autoStopAt);
    expect(onlyAutoStop).not.toContain("夜间维护休眠");

    const disabled = getCommandConfirmation("startMonitor", { config: { maintenance_sleep: true, auto_stop_at: "" } },
      { maintenanceSleep: false })?.message;
    expect(disabled).not.toContain("夜间维护休眠");
    expect(disabled).not.toContain("自动停止时间");
    expect(getCommandConfirmation("startMonitor", { maintenance_sleep: true, maintenanceSleep: true })?.message)
      .not.toContain("夜间维护休眠");
  });
});

test("rehearsal commands are restricted and explain the offline boundary", () => {
  expect(isRailWatchCommand("clearRehearsalHistory")).toBe(true);
  expect(getCommandConfirmation("clearRehearsalHistory", {})?.message).toContain("订单和实战复盘记录会保留");
  for (const command of ["rehearse", "cancelRehearsal", "rehearsalHistory", "runReviews", "runReview", "queryPulse"]) expect(isRailWatchCommand(command)).toBe(true);
  const prompt = getCommandConfirmation("rehearse", { config: { sale_at: new Date(Date.now() + 600_000).toISOString() } });
  expect(prompt?.message).toContain("不会创建订单");
  expect(prompt?.message).toContain("不足 15 分钟");
  expect(getCommandConfirmation("cancelRehearsal", {})).toBeNull();
});
