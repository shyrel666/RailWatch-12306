import path from "node:path";
import type { ConfirmationFact, ConfirmationPrompt } from "./confirmationBridge";

export const RAILWATCH_COMMANDS = [
  "retryRuntime",
  "getRuntimeInfo",
  "loadConfig",
  "saveConfig",
  "loadTripState",
  "saveTripDraft",
  "searchStations",
  "refreshStations",
  "stationSaleTimes",
  "loadTripChoices",
  "saveTrainFavorites",
  "loadTripPresets",
  "saveTripPreset",
  "deleteTripPreset",
  "exportTripBundle",
  "importTripBundle",
  "saleReminders",
  "addSaleReminder",
  "removeSaleReminder",
  "readPassengers",
  "readAlternateOptions",
  "checkEnvironment",
  "downloadChromeDriver",
  "openLogin",
  "checkLogin",
  "rehearse",
  "cancelRehearsal",
  "rehearsalHistory",
  "clearRehearsalHistory",
  "runReviews",
  "runReview",
  "queryPulse",
  "analyzeQuery",
  "startMonitor",
  "stopMonitor",
  "taskActivity",
  "continueOrder",
  "focusBrowser",
  "orderHistory",
  "orderDetail",
  "dismissOrder",
  "manualResolveOrder",
  "closeBrowser",
  "clearLocalData",
  "exportLog",
  "clearLog",
  "loadPreferences",
  "savePreferences",
  "notificationStatus",
  "testNotification",
  "syncServerTime",
] as const;

export type RailWatchCommandName = (typeof RAILWATCH_COMMANDS)[number];

export type { ConfirmationPrompt } from "./confirmationBridge";

const commandSet = new Set<string>(RAILWATCH_COMMANDS);

export function isRailWatchCommand(command: unknown): command is RailWatchCommandName {
  return typeof command === "string" && commandSet.has(command);
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

export function developmentRendererUrl(isPackaged: boolean, value?: string): string | undefined {
  if (isPackaged || !value) return undefined;
  try {
    const url = new URL(value);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password
        && ["127.0.0.1", "[::1]", "localhost"].includes(url.hostname)) return url.href;
  } catch { /* Use the bundled renderer for an invalid development URL. */ }
  return undefined;
}

export function isTrustedRailWatchUrl(frameUrl: string, allowedRendererUrl: string): boolean {
  try {
    const frame = new URL(frameUrl);
    const allowed = new URL(allowedRendererUrl);
    if (allowed.protocol === "file:") {
      return frame.href === allowed.href;
    }
    return frame.origin === allowed.origin;
  } catch {
    return false;
  }
}

const ALLOWED_EXTERNAL_HOSTS = new Set(["github.com"]);

export function isAllowedExternalUrl(value: unknown): value is string {
  if (typeof value !== "string") {
    return false;
  }
  try {
    const url = new URL(value);
    if (url.origin === "https://kyfw.12306.cn" && url.pathname === "/index/view/infos/sale_time.html"
        && !url.username && !url.password && !url.search && !url.hash) return true;
    return url.protocol === "https:" && ALLOWED_EXTERNAL_HOSTS.has(url.hostname.toLowerCase());
  } catch {
    return false;
  }
}

export function getCommandConfirmation(command: RailWatchCommandName, payload: Record<string, unknown>,
  options?: { maintenanceSleep?: boolean; orderSummary?: Record<string, unknown> }): ConfirmationPrompt | null {
  if (command === "clearRehearsalHistory") {
    return { title: "清除彩排记录", message: "清除全部本地彩排报告及其预测数据？清除后无法恢复，订单和实战复盘记录会保留。" };
  }
  if (command === "rehearse") {
    const config = isRecord(payload.config) ? payload.config : payload;
    const remaining = typeof config.sale_at === "string" ? Date.parse(config.sale_at) - Date.now() : Infinity;
    return { title: "开始起售彩排", message: "彩排会打开 12306 乘车人页面和余票查询页，并进行 1 次查询；交易步骤只在本地断网页面中演练，不会在官方页面点击预订或提交，也不会创建订单。是否继续？"
      + (remaining >= 0 && remaining < 900_000 ? "\n距离起售不足 15 分钟，请留意准备时间。" : "") };
  }
  if (command === "dismissOrder") {
    return {
      title: "结束本次核对",
      message: `结束意图 ${payload.intent_id} 的本地核对并保留历史。此操作不会取消12306订单，请先在官网核实。是否继续？`,
    };
  }
  if (command === "manualResolveOrder") {
    const summary = options?.orderSummary;
    const formatBeijing = (value: unknown) => {
      if (typeof value !== "number" || !Number.isFinite(value)) return "";
      const date = new Date(value * 1000);
      if (Number.isNaN(date.getTime())) return "";
      return new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      }).format(date);
    };
    const tripParts = [
      typeof summary?.date === "string" ? summary.date : "",
      typeof summary?.train_code === "string" ? summary.train_code : "",
      typeof summary?.from_station === "string" && typeof summary?.to_station === "string"
        ? `${summary.from_station} → ${summary.to_station}` : "",
      typeof summary?.seat === "string" ? summary.seat : "",
    ].filter(Boolean);
    const orderId = typeof summary?.order_id === "string" && summary.order_id.trim() ? summary.order_id.trim() : "";
    const officialStatus = typeof summary?.official_status === "string" ? summary.official_status : "";
    const officialLabels: Record<string, string> = {
      pending_payment: summary?.kind === "alternate" ? "候补待支付" : "待支付",
      active: "候补已生效",
      fulfilled: "购票成功",
      cancelled: "官方已取消",
      expired: "已过期",
      failed: "候补兑现失败",
    };
    const officialParts: string[] = [];
    const verifiedAt = formatBeijing(summary?.official_verified_at);
    if (verifiedAt) officialParts.push(`${verifiedAt} 核对`);
    const review = isRecord(summary?.review) ? summary.review : null;
    if (officialStatus === "pending_payment") {
      const deadlineAt = formatBeijing(review?.payment_deadline_at);
      if (deadlineAt) officialParts.push(`支付截止 ${deadlineAt}`);
    } else if (officialStatus === "active" && typeof summary?.deadline === "string" && summary.deadline.trim()) {
      officialParts.push(`截止兑现 ${summary.deadline.trim()}`);
    }
    const officialText = officialStatus
      ? `${officialLabels[officialStatus] ?? officialStatus}${officialParts.length ? `（${officialParts.join("，")}）` : ""}`
      : "尚无匹配的官网记录";
    const risks = Array.isArray(summary?.history_risks)
      ? summary.history_risks.filter((item): item is string => typeof item === "string" && Boolean(item.trim()))
      : [];
    const facts: ConfirmationFact[] = [
      ...(tripParts.length ? [{ label: "行程", value: tripParts.join(" · ") }] : []),
      orderId
        ? { label: "单号", value: orderId, tone: "mono" as const }
        : { label: "意图", value: String(payload.intent_id ?? ""), tone: "mono" as const },
      { label: "官网状态", value: officialText, ...(officialStatus === "pending_payment" || officialStatus === "active" ? { tone: "warn" as const } : {}) },
      ...(risks.length ? [{ label: "风险", value: risks.join("、"), tone: "warn" as const }] : []),
    ];
    const notes = [
      "不会取消 12306 官网订单，仅解除本地锁定并保留原始记录。",
      "请确认已在 12306 核实该单已结束，无待支付或进行中的重复订单。",
    ];
    return {
      title: "确认人工核实并解除锁定",
      okText: "确认解除",
      danger: true,
      facts,
      notes,
      message: [...facts.map(fact => `${fact.label}：${fact.value}`), ...notes].join("\n"),
    };
  }
  if (command === "clearLocalData") {
    return {
      title: "清除本地数据",
      okText: "清除数据", danger: true,
      message: "将关闭 RailWatch 受控浏览器，并删除本地配置、12306 登录信息、订单与复盘记录、日志、界面/窗口状态、更新缓存和下载的驱动。不会取消官方订单。是否继续？",
    };
  }
  if (command === "closeBrowser") {
    return {
      title: "关闭浏览器",
      message: "是否关闭受控的 Chrome 会话？",
    };
  }
  if (command === "startMonitor") {
    const config = isRecord(payload.config) ? payload.config : payload;
    const dates = Array.isArray(payload.expected_dates) ? payload.expected_dates.join("、") : String(config.date || "未指定");
    return {
      title: "核对本次监控",
      message: [
        `执行日期：${dates}`,
        `路线：${config.from_station_cn || "未指定"} → ${config.to_station_cn || "未指定"}`,
        `车次优先顺序：${config.train_code || "不限"}`,
        `席别优先顺序：${config.seat_keyword || "不限"}`,
        `乘客：${config.passengers || "未指定"}`,
        `起售时刻：${config.timer_enabled ? config.sale_at || "未设置" : "未启用定时"}`,
        ...(options?.maintenanceSleep === true ? ["夜间维护休眠：常规 01:00–05:00（周二 23:30 起）自动暂停，05:00 恢复（北京时间）"] : []),
        ...(typeof config.auto_stop_at === "string" && config.auto_stop_at.trim()
          ? [`自动停止时间（北京时间）：${config.auto_stop_at}`] : []),
        `自动提交：${config.auto_submit ? "开" : "关"}；自动候补：${config.auto_alternate ? "开" : "关"}`,
        config.alternate_mode === "multiple" ? `候补清单：最多${config.alternate_max_combinations ?? 5}个已配置组合、3个日期，合并为一个订单`
          : "候补清单：首个可用组合",
        ...(config.auto_submit ? ["仅本次授权自动提交并确认与上述行程完全一致的普通单核对信息。"] : []),
        ...(config.auto_alternate ? [
          `截止兑现时间：${config.alternate_deadline || "未选择"}（提交前核对官网选项）`,
          config.alternate_accept_new_trains ? `接受新增列车：开启；${Array.isArray(config.alternate_new_train_windows)
            ? config.alternate_new_train_windows.filter(isRecord).map(w => `${w.date} ${w.start_hour}点–${w.end_hour}点`).join("；") : "未设置时段"}；区间包含同城站，席别同候补方案，票价不高于预付款`
            : "接受新增列车：关闭",
          "仅本次授权自动确认官网静音车厢提示和候补提交确认，限二等座静音提示与上述截止时间的标准条款。预付款须本人完成。",
        ] : []),
        config.order_watch_enabled === false ? "持续订单核对：关闭" : `持续订单核对：开启，生效后每${config.order_watch_interval_seconds ?? 60}秒核对；可停止`,
        "确认后按上述配置启动。核验和支付仍需在官方页面完成。",
      ].join("\n"),
    };
  }
  return null;
}

function normalizeExportPath(filePath: string): string {
  return path.resolve(filePath);
}

export function recordExportPathGrant(filePath: string | null | undefined, grants: Set<string>): void {
  if (filePath) {
    grants.add(normalizeExportPath(filePath));
  }
}

export function isExportPathAllowed(
  command: RailWatchCommandName,
  payload: Record<string, unknown>,
  grants: Set<string>,
): boolean {
  if (command !== "exportLog" || typeof payload.path !== "string" || !payload.path) {
    return true;
  }
  return grants.has(normalizeExportPath(payload.path));
}

export function consumeExportPathGrant(command: RailWatchCommandName, payload: Record<string, unknown>, grants: Set<string>): void {
  if (command === "exportLog" && typeof payload.path === "string" && payload.path) {
    grants.delete(normalizeExportPath(payload.path));
  }
}
