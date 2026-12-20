import { RehearsalPanel } from "./RehearsalPanel";
import { AlternateReview } from "./AlternateReview";
import { PaymentMeta } from "./PaymentMeta";
import { useState } from "react";
import { Alert, Button } from "antd";
import { useClock } from "../lib/useClock";
import { hasUnresolvedOrder } from "../lib/dashboardState";
import { automationConfigIssue } from "../lib/automationReadiness";
import { DATE_STRATEGIES, dateStrategy, dateStrategySummary } from "../lib/dateStrategy";
import { ORDER_POLICY, orderPolicySummary } from "../lib/orderPolicy";
import { Bell, BellRing, CalendarRange, ChevronRight, Layers, Lock, Play, ShieldCheck, Square } from "lucide-react";
import { Hint } from "./DisplayPrimitives";
import { useRailWatchStore } from "../store/useRailWatchStore";
import { railwatchStore, tripFingerprint } from "../store/railwatchStore";
import { displayedConfig, isAutoStopWaiting, isMaintenanceWaiting, taskLabels } from "../lib/taskDisplay";
import {
  executionReference,
  getDateRangeStatus,
  useBeijingToday,
} from "../lib/tripDate";
import type { TicketHit, TripChoices } from "../types";
import type { CommandRunner } from "./componentTypes";
import { QueryResults } from "./QueryResults";
import { prefillStageLabel } from "./PrefillProgress";
import { missingTargetsNotice, queryTargets, replaceTrainCode, selectableQueryTrains } from "../lib/queryResults";
import { RenumberSuggestions } from "./RenumberSuggestions";
import { countdown as saleCountdown } from "../lib/saleCalendar";
import { DepartureBoard, TrainCodes, type BoardTone } from "./DepartureBoard";

function formatTripDate(date: string) {
  if (!date) return "—";
  const parsed = new Date(`${date}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return date;
  const weekday = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"][
    parsed.getDay()
  ];
  return `${parsed.getMonth() + 1}月${parsed.getDate()}日 ${weekday}`;
}

function formatShortBeijing(seconds: number) {
  if (!Number.isFinite(seconds)) return "";
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return "";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(date);
}

function HitCard({ hit }: { hit: TicketHit }) {
  return (
    <div className="hit-card">
      <div className="hit-card-indicator">
        <BellRing size={14} />
      </div>
      <div className="hit-card-body">
        <strong>
          {hit.train_code} · {hit.seat_type}
        </strong>
        <span>{hit.label || hit.status}</span>
        {hit.detail ? <small>{hit.detail}</small> : null}
      </div>
      <span className="hit-card-source">{hit.source}</span>
    </div>
  );
}

export function MonitorPage({
  busy,
  runCommand,
}: {
  busy: string | null;
  runCommand: CommandRunner;
}) {
  const [startError, setStartError] = useState("");
  const [selectionError, setSelectionError] = useState("");
  const draftConfig = useRailWatchStore((state) => state.config);
  const editRevision = useRailWatchStore((state) => state.editRevision);
  const status = useRailWatchStore((state) => state.status);
  const rehearsalEnabled = useRailWatchStore(state => state.rehearsalEnabled);
  const results = useRailWatchStore((state) => state.results);
  const queryViews = useRailWatchStore((state) => state.queryViews);
  const activeQuery = useRailWatchStore((state) => state.activeQuery);
  const queryConfig = useRailWatchStore((state) => state.queryConfig);
  const setConfig = useRailWatchStore((state) => state.setConfig);
  const setActivePage = useRailWatchStore((state) => state.setActivePage);
  const manualPending = useRailWatchStore((state) => state.manualQueryPending);
  const manualError = useRailWatchStore((state) => state.manualQueryError);
  const hits = useRailWatchStore((state) => state.hits);
  const monitorLoops = useRailWatchStore((state) => state.monitorLoops);
  const missingTargets = useRailWatchStore((state) => state.missingTargets);
  const queryRenumber = useRailWatchStore((state) => state.queryRenumber);
  const lastHumanAction = useRailWatchStore((state) => state.lastHumanAction);
  const clearHumanAction = useRailWatchStore((state) => state.clearHumanAction);

  const config = displayedConfig(draftConfig, status);
  const now = useClock();
  const today = useBeijingToday();
  const windowDays = useRailWatchStore(
    (state) => state.runtime.date_policy?.presale_window_days,
  );
  const dateRange = getDateRangeStatus(
    draftConfig.date,
    draftConfig.date_range,
    executionReference(draftConfig, today),
    windowDays,
    draftConfig.custom_dates,
  );
  const seconds = status.task?.started_at
    ? Math.max(0, Math.floor(now / 1000 - status.task.started_at))
    : 0;
  const elapsed = [
    Math.floor(seconds / 3600),
    Math.floor(seconds / 60) % 60,
    seconds % 60,
  ]
    .map((value) => String(value).padStart(2, "0"))
    .join(":");
  const countdown = status.task?.next_query_at
    ? `${Math.max(0, Math.ceil(status.task.next_query_at - now / 1000))}s`
    : status.task?.status === "querying"
      ? "查询中"
      : "—";
  const fromStation = config.from_station_cn || "未设置";
  const toStation = config.to_station_cn || "未设置";
  const tripDate = formatTripDate(config.date);
  const seatPref =
    config.seat_keyword ||
    (config.seat_prefer === "无偏好" ? "" : config.seat_prefer) ||
    "不限";
  const autoSubmitEnabled = config.auto_submit;
  const autoAlternateEnabled = config.auto_alternate;

  const order = status.order;
  const historyBlocked = status.history_scan && status.history_scan.state !== "clear";
  const canReview = order?.intent?.intent_id && order.order_revision && !status.monitoring &&
    status.activity?.state !== "busy" && status.task?.status !== "stopping";

  const prefill = status.prefill;
  const prefillDirect = Boolean(prefill && !prefill.fallback);
  // Set only when the run asked for the pre-fill and prepared without it.
  const prefillNotice = status.monitoring && !prefill ? status.prefill_notice : null;
  const unresolvedOrder = hasUnresolvedOrder(order);
  const seatCapabilities = useRailWatchStore(state => state.runtime.seat_capabilities);
  const automationIssue = automationConfigIssue(draftConfig, seatCapabilities);
  const canStart = Boolean(
    draftConfig.from_station_cn.trim() &&
      draftConfig.to_station_cn.trim() &&
      dateRange.valid.length &&
      !status.monitoring &&
      !unresolvedOrder && !(historyBlocked && (draftConfig.auto_submit || draftConfig.auto_alternate)) &&
      !automationIssue &&
      (!draftConfig.timer_enabled || draftConfig.sale_at),
  );
  const canStop = status.monitoring;
  const trainCodes = queryTargets(config.train_code.toUpperCase());
  const draftTrains = queryTargets(draftConfig.train_code.toUpperCase());
  // A run's report stays after it stops while a matched number is still in the trip, so it can be replaced.
  const runMissing = missingTargets?.run_id === status.task?.run_id ? missingTargets : null;
  const runNotice = missingTargetsNotice(runMissing);
  const showRunMissing = Boolean(runNotice && (status.monitoring ||
    runMissing!.items.some(item => item.candidates?.length && draftTrains.includes(item.train))));
  const manualRenumber = !status.monitoring && queryConfig
    ? (queryRenumber?.items ?? []).filter(item => draftTrains.includes(item.train)) : [];
  const replaceTrain = async (route: { from: string; to: string }, from: string, to: string) => {
    setConfig({ train_code: replaceTrainCode(railwatchStore.getState().config.train_code, from, to) });
    const choices = await runCommand<TripChoices>("loadTripChoices");
    const favorite = choices?.favorites.find(item => item.from_station === route.from.trim() && item.to_station === route.to.trim());
    if (favorite?.trains.includes(from)) {
      await runCommand("saveTrainFavorites", { from_station: favorite.from_station, to_station: favorite.to_station,
        trains: queryTargets(replaceTrainCode(favorite.trains.join(","), from, to)) }, `已将本路线收藏车次 ${from} 替换为 ${to}`);
    }
  };
  const maintenanceWaiting = isMaintenanceWaiting(status);
  const autoStopWaiting = isAutoStopWaiting(status);
  const waitingHeadline = maintenanceWaiting ? "夜间维护休眠" : autoStopWaiting ? "等待自动停止" : null;
  const waitingCaption = maintenanceWaiting ? "距恢复监控" : autoStopWaiting ? "距自动停止" : null;
  const headline = unresolvedOrder
    ? "当前订单待处理"
    : lastHumanAction
      ? "等待人工处理"
      : status.error_message
        ? "监控异常"
        : !status.monitoring && automationIssue
          ? "自动化配置待完善"
          : waitingHeadline || taskLabels[status.task?.status || ""] ||
            (canStart ? "监控就绪" : "等待就绪");
  const message = unresolvedOrder
    ? "请先处理当前订单，再开始下一次监控"
    : lastHumanAction
      ? "请按照下方提示在官方页面继续操作"
      : status.error_message ||
        (status.monitoring
          ? autoStopWaiting ? "监控将在定时开始查询前停止" : status.status_message
          : automationIssue ||
            (canStart ? "行程已配置，可启动监控" : "请配置有效的行程日期"));
  const waiting = status.monitoring && status.task?.status === "waiting";
  const waitingForSale = waiting && !waitingCaption;
  const boardTone: BoardTone =
    unresolvedOrder || lastHumanAction
      ? "wait"
      : status.error_message
        ? "stop"
        : status.monitoring
          ? waiting
            ? "wait"
            : "go"
          : automationIssue
            ? "wait"
            : "idle";
  const saleAt = config.timer_enabled && config.sale_at ? Date.parse(config.sale_at) : NaN;
  const display =
    waitingCaption
      ? { caption: waitingCaption, value: saleCountdown((status.task?.next_query_at ?? 0) * 1000, now), tone: "led" as const }
      : waitingForSale && Number.isFinite(saleAt) && saleAt > now
      ? { caption: "距定时开售", value: saleCountdown(saleAt, now), note: prefillDirect ? "预填已就绪，到点后直接购票" : prefillNotice ? "未使用预填，到点后常规查询" : "到点后自动开始查询", tone: "led" as const }
      : status.monitoring
        ? {
            caption: "已运行",
            value: elapsed,
            note: prefillDirect ? `官方预填 · 已确认提交 ${prefill!.submissions} 次`
              : status.task?.status === "querying" ? "正在查询" : `已查询 ${monitorLoops} 次`,
            tone: "go" as const,
          }
        : { caption: "运行时间", value: "00:00:00", note: "监控未运行", tone: "dim" as const };
  const refreshProgress =
    status.monitoring && status.task?.next_query_at && config.interval > 0
      ? Math.min(1, Math.max(0, 1 - (status.task.next_query_at - now / 1000) / config.interval))
      : 0;

  const startWithSummary = async () => {
    if (!canStart) return;
    const snapshot = structuredClone(draftConfig);
    const dates = [...dateRange.valid];
    setStartError("");
    await runCommand("startMonitor", { config: snapshot, expected_dates: dates });
  };
  const focusBrowserAction = <Button size="small" loading={busy === "focusBrowser"}
    onClick={() => void runCommand("focusBrowser")}>切到受控浏览器</Button>;
  const primaryFocusBrowserAction = <Button size="small" type="primary" loading={busy === "focusBrowser"}
    onClick={() => void runCommand("focusBrowser")}>切到受控浏览器</Button>;

  return (
    <div className="signal-tower">
      <DepartureBoard
        label="监控控制"
        kicker={!status.monitoring && unresolvedOrder ? "下次监控配置 · 当前订单详情见下方" : undefined}
        id="monitor-controls"
        className="monitor-board"
        tone={boardTone}
        live={status.monitoring && boardTone === "go"}
        status={<h2>{headline}</h2>}
        message={message ? <p>{message}</p> : undefined}
        from={fromStation}
        to={toStation}
        trackLabel={trainCodes.length ? `${trainCodes.length} 车次` : "车次不限"}
        display={display}
        facts={[
          {
            label: "车次",
            value: <TrainCodes codes={trainCodes} highlighted={hits.map((hit) => hit.train_code)} />,
          },
          { label: "日期", value: `${tripDate} · ${config.date_range || "单日"}` },
          { label: "席别", value: seatPref },
        ]}
        actions={
          <>
            {!status.monitoring && !unresolvedOrder && automationIssue ? (
              <Button onClick={() => setActivePage("行程设置", "trip-basics")}>完善自动化配置</Button>
            ) : null}
            {startError ? <span role="alert">{startError}</span> : null}
            <Button
              className="st-btn-start"
              disabled={!canStart}
              icon={<Play size={15} />}
              loading={busy === "startMonitor"}
              onClick={() => void startWithSummary()}
              type="primary"
            >
              启动监控
            </Button>
            <Button
              className="st-btn-stop"
              disabled={!canStop}
              icon={<Square size={15} />}
              loading={busy === "stopMonitor"}
              onClick={() => void runCommand("stopMonitor")}
              danger
            >
              停止
            </Button>
          </>
        }
      />

      {prefillNotice ? (
        <Alert id="monitor-prefill-notice" type="info" showIcon message="本次未使用官方预填"
          description={`${prefillNotice}。到点后按常规余票查询执行，自动提交设置不变。`} />
      ) : null}

      {historyBlocked ? (
        <div role="alert" className="order-risk-strip">
          <span className="order-risk-metric" aria-hidden="true">
            {status.history_scan?.count == null ? <i className="lamp wait" /> : status.history_scan.count}
          </span>
          <div className="order-risk-copy">
            <strong>{status.history_scan?.count == null ? "历史订单检查未完成" : "历史订单待核实"}</strong>
            <span>自动交易已暂停，余票查询正常</span>
          </div>
          <Button type="text" size="small" className="order-risk-link" onClick={() => setActivePage("订单中心")}>
            前往订单中心
            <ChevronRight size={14} aria-hidden="true" />
          </Button>
        </div>
      ) : null}
      {order?.status ? (
        <Alert
          id="monitor-attention"
          type={
            order.status === "fulfilled" || order.status === "active"
              ? "success"
              : "warning"
          }
          showIcon
          message={
            order.label ||
            taskLabels[order.stage || order.status] ||
            "订单待核对"
          }
          description={
            <div>
              {order.intent || order.order_id ? (
                <p>
                  {[
                    order.intent?.train_code,
                    order.intent?.date,
                    order.intent?.seat,
                    order.order_id ? `订单 ${order.order_id}` : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
              ) : null}
              <p>
                {order.reason ||
                  (order.status === "pending_payment"
                    ? "请在官方页面完成支付；候补预付款支付后才生效。"
                    : "状态以匹配的官方订单证据为准。")}
              </p>
              <PaymentMeta review={order.review} pendingPayment={order.status === "pending_payment"} />
              {order.intent?.kind === "alternate" ? <AlternateReview review={order.review} deadline={order.intent.deadline} windows={order.intent.new_train_windows} /> : null}
              {unresolvedOrder ? (
                <div className="st-command-actions">
                {["pending_payment", "active"].includes(order.status) || order.official_status === "pending_payment" || order.official_status === "active"
                  ? primaryFocusBrowserAction
                  : ["verification", "unknown"].includes(order.status) ? focusBrowserAction : null}
                {canReview ? <Button disabled={busy !== null} loading={busy === "continueOrder"}
                  onClick={() => void runCommand("continueOrder", { intent_id: order.intent!.intent_id, order_revision: order.order_revision })}>
                  继续核对
                </Button> : null}
                {canReview && order.can_dismiss === true ? (
                  <Button
                    disabled={status.monitoring || busy !== null}
                    loading={busy === "dismissOrder"}
                    onClick={() => void runCommand("dismissOrder", { intent_id: order.intent!.intent_id, order_revision: order.order_revision }, "已结束本次本地核对")}
                  >
                    结束本次核对
                  </Button>
                ) : null}
                {canReview && order.can_manual_resolve === true && !order.observing ? (
                  <Button
                    disabled={status.monitoring || busy !== null}
                    loading={busy === "manualResolveOrder"}
                    onClick={() => void runCommand("manualResolveOrder", { intent_id: order.intent!.intent_id, order_revision: order.order_revision }, "已记录人工核实并解除锁定")}
                  >
                    已核实，解除锁定
                  </Button>
                ) : null}
                {order.manual_resolve_after != null && !order.can_manual_resolve && !order.can_dismiss ? (() => {
                  const gateText = formatShortBeijing(order.manual_resolve_after);
                  const prefix = order.official_status === "active" || order.status === "active" ? "乘车日结束后" : "截止后";
                  return gateText ? <span className="order-resolve-gate">{prefix}（{gateText}）可手动核实</span> : null;
                })() : null}
                </div>
              ) : null}
            </div>
          }
        />
      ) : null}
      {lastHumanAction ? (
        <Alert
          className="st-human-action"
          id="monitor-human"
          type="warning"
          showIcon
          closable
          message={lastHumanAction.title}
          description={<>
            <p>{lastHumanAction.message}</p>
            <div className="st-command-actions">{focusBrowserAction}</div>
          </>}
          onClose={clearHumanAction}
        />
      ) : null}
      {showRunMissing ? (
        <Alert id="monitor-missing-targets" type="warning" showIcon message="目标车次可能已换号"
          description={<>
            {runNotice}
            <RenumberSuggestions items={runMissing!.items} trainCode={draftConfig.train_code}
              onReplace={(from, to) => void replaceTrain({ from: config.from_station_cn, to: config.to_station_cn }, from, to)} />
            {status.monitoring && runMissing!.items.some(item => item.candidates?.length)
              ? <small className="field-help">替换只修改行程草稿，当前任务仍按原车次运行，停止后重新启动生效。</small> : null}
          </>} />
      ) : null}
      {manualRenumber.length && queryConfig ? (
        <Alert id="query-renumber" type="warning" showIcon message="目标车次可能已换号"
          description={<>
            以下车次不在本次查询结果中，同区间有一趟出发、到达站和时刻都与此前记录一致的车次。请在官方页面核对后替换。
            <RenumberSuggestions items={manualRenumber} trainCode={draftConfig.train_code}
              onReplace={(from, to) => void replaceTrain({ from: queryConfig.from_station_cn, to: queryConfig.to_station_cn }, from, to)} />
          </>} />
      ) : null}
      <ul className="st-policy-strip" aria-label="本次运行策略">
        <li aria-label="本次日期策略">
          <CalendarRange size={14} aria-hidden="true" />
          <span>日期</span>
          <strong>{config.date_range === "单日" ? "单日查询" : DATE_STRATEGIES[dateStrategy(config)].label}</strong>
          <Hint label="日期策略" text={dateStrategySummary(config)} />
        </li>
        {autoSubmitEnabled || autoAlternateEnabled ? <li aria-label="本次候补与核对策略">
          <Layers size={14} aria-hidden="true" />
          {autoAlternateEnabled ? <>
            <span>候补</span>
            <strong>{config.alternate_mode === "multiple"
              ? `最多${config.alternate_max_combinations ?? ORDER_POLICY.alternate_max_combinations}个组合` : "首个可用组合"}</strong>
          </> : null}
          <span>订单核对</span>
          <strong>{(config.order_watch_enabled ?? ORDER_POLICY.order_watch_enabled)
            ? `每${config.order_watch_interval_seconds ?? ORDER_POLICY.order_watch_interval_seconds}秒` : "关闭"}</strong>
          <Hint label="候补与核对" text={orderPolicySummary(config)} />
        </li> : null}
        <li className="st-policy-note">
          <ShieldCheck size={14} aria-hidden="true" />
          <span>核验与支付在官网完成，订单状态以官网为准</span>
        </li>
        {status.monitoring ? <li className="st-policy-note" role="status">修改行程将在下次运行生效</li> : null}
      </ul>
      {/* ── Metrics Signal Strip ── */}
      {rehearsalEnabled ? <RehearsalPanel busy={busy} runCommand={runCommand} /> : null}
      <section className="st-metrics-strip" aria-label="运行指标">
        <div className="st-metric">
          <em>{prefill ? "余票查询次数" : "查询次数"}</em>
          <strong className="st-mono">{monitorLoops}</strong>
          {prefillDirect && monitorLoops === 0 ? <small>预填直达，无需轮询余票</small> : null}
        </div>
        <div className="st-metric">
          <em>{prefill ? "预填提交次数" : "命中记录"}</em>
          <strong
            className={`st-mono ${(prefill ? prefill.submissions : hits.length) > 0 ? "st-accent-green" : ""}`}
          >
            {prefill ? prefill.submissions : hits.length}
          </strong>
        </div>
        <div className="st-metric">
          <em>{waitingCaption ?? (prefillDirect ? (waitingForSale ? "起售倒计时" : "订单状态") : "下次刷新")}</em>
          <strong className="st-mono">
            {prefillDirect && !waiting
              ? (status.task?.status === "reconciling" ? "核对中" : order?.status === "pending_payment" ? "待支付"
                : order?.status === "submitting" ? "等待结果" : taskLabels[order?.status || ""] || "已就绪")
              : status.monitoring ? countdown : "—"}
          </strong>
          <span className="st-progress" aria-hidden="true">
            <i style={{ width: `${refreshProgress * 100}%` }} />
          </span>
        </div>
        <div className="st-metric">
          <em>{prefillDirect ? "执行方式" : "刷新间隔"}</em>
          <strong className="st-mono">{prefillDirect ? "预填直达" : `${config.interval}s`}</strong>
        </div>
      </section>

      {/* ── Two-Column Body ── */}
      {status.monitoring && tripFingerprint(draftConfig) !== tripFingerprint(config) ? <div className="st-running-draft-note" role="status">
        <span>本次运行 <strong>{config.date} · {config.from_station_cn} → {config.to_station_cn} · {config.train_code || "不限车次"}</strong></span>
        <span>下次运行 <strong>{draftConfig.date} · {draftConfig.from_station_cn} → {draftConfig.to_station_cn} · {draftConfig.train_code || "不限车次"}</strong></span>
      </div> : null}
      {selectionError ? <p role="alert">{selectionError}</p> : null}
      <div className="st-body">
        {/* Left: Results */}
        <QueryResults views={queryViews} rows={results} prefill={prefill} config={queryConfig ?? config} editableRoute={draftConfig}
          onSelectTrains={trains => {
            const state = railwatchStore.getState();
            if (!state.tripInitialized) {
              setSelectionError("已保存的行程尚未加载，请稍后再选择车次。");
              return;
            }
            const allowed = selectableQueryTrains(state.queryViews, state.config);
            if (state.editRevision !== editRevision || !trains.length || trains.some(train => !allowed.has(train))) {
              setSelectionError("草稿或查询结果已变化，请重新选择当前路线的车次。");
              return;
            }
            const current = queryTargets(state.config.train_code.toUpperCase());
            setConfig({ train_code: [...new Set([...current, ...trains])].join(", ") });
            setSelectionError("");
            setActivePage("行程设置");
          }} status={status}
          now={now / 1000} pending={manualPending} error={manualError} activeQuery={activeQuery} />

        {/* Right: Hits + Config */}
        <aside className="st-side-panel">
          {/* Hit Feed */}
          <div className="st-hit-feed">
            <div className="st-panel-head">
              <h3>
                <BellRing size={15} />
                {prefill ? "预填记录" : "命中记录"}
              </h3>
              {hits.length > 0 ? (
                <span className="st-hit-badge">{hits.length}</span>
              ) : null}
            </div>
            {prefill ? <div className="st-hit-list">
              {prefill.candidates.filter(item => item.status !== "armed").map((item, index) => <div className="hit-card" key={`${item.train}-${item.seat}-${index}`}>
                <div className="hit-card-body"><strong>{item.train} · {item.seat}</strong><span>{prefillStageLabel(item)}</span></div>
                <span className="hit-card-source">官方预填</span>
              </div>)}
              {prefill.candidates.every(item => item.status === "armed") ? <p className="query-context">{prefill.fallback ? "已转常规余票查询" : "预填已就绪，等待起售"}</p> : null}
              {hits.length > 0 ? <p className="query-context">常规余票命中</p> : null}
              {hits.map((hit, index) => <HitCard key={`${hit.train_code}-${hit.seat_type}-${index}`} hit={hit} />)}
            </div> : hits.length === 0 ? (
              <div className="st-empty-hits">
                <Bell size={24} />
                <span>暂无命中</span>
              </div>
            ) : (
              <div className="st-hit-list">
                {hits.map((hit, index) => (
                  <HitCard
                    key={`${hit.train_code}-${hit.seat_type}-${index}`}
                    hit={hit}
                  />
                ))}
              </div>
            )}
          </div>

          {/* Automation Flags */}
          <div className="st-automation-flags">
            <div className="st-panel-head">
              <h3>
                <Lock size={15} />
                自动化
              </h3>
            </div>
            <div className="st-flag-row">
              <i className={"lamp" + (autoSubmitEnabled ? " go" : "")} aria-hidden="true" />
              <span>自动提交</span>
              <strong>{autoSubmitEnabled ? "已开启" : "关闭"}</strong>
            </div>
            <div className="st-flag-row">
              <i className={"lamp" + (autoAlternateEnabled ? " go" : "")} aria-hidden="true" />
              <span>自动候补</span>
              <strong>{autoAlternateEnabled ? "已开启" : "关闭"}</strong>
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
