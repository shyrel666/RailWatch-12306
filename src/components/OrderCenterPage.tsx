import { AlternateReview } from "./AlternateReview";
import { PaymentMeta } from "./PaymentMeta";
import { useEffect, useState, type ReactNode } from "react";
import { Button, Drawer, Select } from "antd";
import { ArrowRight, ChevronRight, History, Info, ListFilter, ReceiptText, RefreshCw, SearchX } from "lucide-react";
import type { AlternateChoice, OrderHistoryDetail, OrderHistoryPage, OrderHistorySummary, OrderTimelineEvent } from "../types";
import { getTripDateStatus, useBeijingToday } from "../lib/tripDate";
import { useRailWatchStore } from "../store/useRailWatchStore";
import type { CommandRunner } from "./componentTypes";

type Tone = "go" | "wait" | "stop" | "info" | "neutral";
type Group = "attention" | "active" | "ended";

const statusLabels: Record<string, string> = {
  history_risk: "历史风险", submitting: "正在提交", pending_payment: "待支付", active: "候补已生效",
  fulfilled: "购票成功", unknown: "结果待核对", verification: "需要核验",
  dismissed: "本地核对已结束", cancelled: "官方已取消", expired: "已过期",
  failed: "候补兑现失败", sold_out: "无票", not_submitted: "未提交",
};

const statusTones: Record<string, Tone> = {
  fulfilled: "go", active: "go", pending_payment: "wait", unknown: "wait", verification: "wait",
  submitting: "info", failed: "stop", cancelled: "stop", expired: "stop", sold_out: "stop",
};

const finalOfficial = new Set(["fulfilled", "cancelled", "expired", "failed"]);
// Mirrors TERMINAL in railwatch_orders.py: nothing further happens locally.
const terminal = new Set(["sold_out", "not_submitted", "fulfilled", "cancelled", "expired", "failed", "dismissed"]);

const groups: { id: Group; title: string; tone: Tone }[] = [
  { id: "attention", title: "需要你处理", tone: "wait" },
  { id: "active", title: "进行中", tone: "go" },
  { id: "ended", title: "已结束", tone: "neutral" },
];

const filterOption = (value: string) => ({ value, label: statusLabels[value] });
const filterOptions = [
  { value: "all", label: "全部状态" }, filterOption("history_risk"),
  { label: "需要处理", title: "需要处理", options: ["pending_payment", "verification", "unknown"].map(filterOption) },
  { label: "进行中", title: "进行中", options: ["submitting", "active"].map(filterOption) },
  { label: "已结束", title: "已结束", options: ["fulfilled", "failed", "cancelled", "expired", "sold_out", "not_submitted", "dismissed"].map(filterOption) },
];

const pageKey = (cursor: string | null, status: string | null) => `${cursor ?? ""}|${status ?? ""}`;

const shanghai = { timeZone: "Asia/Shanghai" } as const;

function time(value: number | null) {
  return value === null ? "未记录" : new Intl.DateTimeFormat("zh-CN", { ...shanghai,
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
    .format(new Date(value * 1000));
}

function shortTime(value: number | null) {
  return value === null ? "未记录" : new Intl.DateTimeFormat("zh-CN", { ...shanghai,
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(new Date(value * 1000));
}

function clockTime(value: number) {
  return new Intl.DateTimeFormat("zh-CN", { ...shanghai, hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" })
    .format(new Date(value * 1000));
}

function shanghaiDate(value: number) {
  return new Intl.DateTimeFormat("en-CA", { ...shanghai, year: "numeric", month: "2-digit", day: "2-digit" })
    .format(new Date(value * 1000));
}

function tripParts(value: string) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) return null;
  const weekday = "日一二三四五六"[new Date(Date.UTC(+match[1], +match[2] - 1, +match[3])).getUTCDay()];
  return { day: `${Number(match[2])}月${Number(match[3])}日`, weekday: `周${weekday}` };
}

function tripDate(value: string) {
  const parts = tripParts(value);
  return parts ? `${parts.day} ${parts.weekday}` : value;
}

// An alternate order that waits for payment is waiting for its prepayment.
function statusLabel(status: string, kind?: OrderHistorySummary["kind"]) {
  if (status === "pending_payment" && kind === "alternate") return "候补待支付";
  return statusLabels[status] ?? status;
}

const kindLabel = (item: OrderHistorySummary) => item.kind === "alternate" ? "候补订单" : "普通订单";

function officialSummary(item: OrderHistorySummary, short = false) {
  if (item.archive_reviewed && item.official_status) return `上次官网记录为${statusLabel(item.official_status, item.kind)}，未更新官网状态`;
  if (!item.official_status) return "尚无匹配的官方状态证据";
  if (item.official_status === "active") return item.observing
    ? "候补已生效；正在持续核对兑现状态"
    : "候补已生效；当前未持续核对，可点击继续核对";
  return `${statusLabel(item.official_status, item.kind)} · 核对于 ${short ? shortTime(item.official_verified_at) : time(item.official_verified_at)}`;
}

const pendingPayment = (item: OrderHistorySummary) =>
  item.status === "pending_payment" || item.official_status === "pending_payment";

// What the user still has to do in the official site, if anything. A final
// official status is newer evidence than an unresolved local result, and a
// dismissed record only keeps its last official observation, which may be stale.
function nextStep(item: OrderHistorySummary): string | null {
  if (item.history_risks?.length) return `本地意图 ${item.intent_id} · ${item.history_risks.join("、")}。请打开官网订单详情后继续核对。`;
  if (item.status === "dismissed" || (item.official_status && finalOfficial.has(item.official_status))) return null;
  if (pendingPayment(item)) return item.kind === "alternate"
    ? "请立即在 12306 官方页面完成预付款，支付后候补才生效" : "请尽快在 12306 官方页面完成支付";
  if (item.status === "verification") return "请在官方页面完成核验";
  if (item.status === "unknown") return "请在官方页面核对订单结果";
  return null;
}

function orderGroup(item: OrderHistorySummary): Group {
  if (nextStep(item)) return "attention";
  if (!item.observing && (terminal.has(item.status) || (item.official_status && finalOfficial.has(item.official_status)))) return "ended";
  return "active";
}

// Finished records show their newest evidence: a final official status outranks the local result.
function settledStatus(item: OrderHistorySummary) {
  return item.official_status && finalOfficial.has(item.official_status) ? item.official_status : item.status;
}

function checkResult(status: string) {
  return status === "error" ? "页面读取失败" : statusLabels[status] ?? status;
}

function StatusBadge({ status, kind }: { status: string; kind?: OrderHistorySummary["kind"] }) {
  return <span className={"order-status " + (statusTones[status] ?? "neutral")}>{statusLabel(status, kind)}</span>;
}

function Route({ item }: { item: OrderHistorySummary }) {
  return <div className="order-route">
    <span className="order-station" title={item.from_station}>{item.from_station}</span>
    <span className="order-track"><strong className="order-train">{item.train_code}</strong></span>
    <span className="sr-only">至</span>
    <span className="order-station" title={item.to_station}>{item.to_station}</span>
  </div>;
}

function ChoiceList({ choices }: { choices: AlternateChoice[] }) {
  return <details className="order-choice-list">
    <summary><ChevronRight size={14} aria-hidden="true" />已保存的候补组合（{choices.length}个）</summary>
    <ol>{choices.map(choice => <li key={[choice.date, choice.train_code, choice.from_station, choice.to_station, choice.seat].join(":")}>
      <span title={choice.date}>{tripDate(choice.date)}</span>
      <strong className="mono">{choice.train_code}</strong>
      <span>{choice.from_station} → {choice.to_station}</span>
      <span>{choice.seat}</span>
    </li>)}</ol>
  </details>;
}

function CheckFacts({ item }: { item: OrderHistorySummary }) {
  return <dl className="order-facts">
    <div><dt>最近核对</dt><dd>{shortTime(item.last_checked_at)} · {item.observing ? "本地观察中" : "当前未观察"}</dd></div>
    {item.observing && item.next_check_at != null ? <div><dt>下次核对</dt>
      <dd>{shortTime(item.next_check_at)}{item.check_failures ? " · 暂未取得新证据，已放慢核对" : ""}</dd></div> : null}
    {item.last_check_status ? <div><dt>核对结果</dt><dd>{checkResult(item.last_check_status)}</dd></div> : null}
  </dl>;
}

function departureNote(date: string, today: Date) {
  const days = getTripDateStatus(date, today).daysFromToday;
  if (days === null) return null;
  return days < 0 ? "已过出发日期" : days === 0 ? "今天出发" : days === 1 ? "明天出发" : `${days} 天后出发`;
}

function Departure({ date, today }: { date: string; today: Date }) {
  const parts = tripParts(date);
  const note = departureNote(date, today);
  return <div className="order-departure" title={date}>
    <strong>{parts?.day ?? date}</strong>
    {parts ? <span>{parts.weekday}{note ? ` · ${note}` : ""}</span> : null}
  </div>;
}

function OrderTicket({ item, group, actions, today }: { item: OrderHistorySummary; group: Group; actions: ReactNode; today: Date }) {
  const step = nextStep(item);
  const tone = group === "attention" ? "wait" : statusTones[item.status] ?? "neutral";
  return <article className={"order-history-item order-ticket is-" + group}
    aria-label={`${item.train_code} ${item.from_station}至${item.to_station}`}>
    <div className="order-ticket-main">
      <div className="order-ticket-head">
        <Route item={item} />
        <Departure date={item.date} today={today} />
      </div>
      <div className="order-meta">
        <span>{item.seat}</span>
        <span>{kindLabel(item)}</span>
        {item.order_id ? <span>单号 <span className="mono">{item.order_id}</span></span> : null}
      </div>
      <PaymentMeta review={item.review} pendingPayment={Boolean(step) && pendingPayment(item)} />
      {item.kind === "alternate" ? <AlternateReview review={item.review} deadline={item.deadline} windows={item.new_train_windows} /> : null}
      {item.choices && item.choices.length > 1 ? <ChoiceList choices={item.choices} /> : null}
      <CheckFacts item={item} />
    </div>
    <div className="order-ticket-stub">
      <strong className={"order-stub-status " + tone}>
        <i className={"lamp" + (item.observing ? " live" : "")} aria-hidden="true" />{statusLabel(item.status, item.kind)}
      </strong>
      <p className="order-official"><span>官方状态</span>{officialSummary(item, true)}</p>
      {step ? <p className="order-next-step"><ArrowRight size={14} aria-hidden="true" />{step}</p> : null}
      <div className="order-ticket-actions">{actions}</div>
    </div>
  </article>;
}

function OrderRow({ item, actions }: { item: OrderHistorySummary; actions: ReactNode }) {
  const status = settledStatus(item);
  const official = status === item.official_status;
  return <article className="order-history-item order-row" aria-label={`${item.train_code} ${item.from_station}至${item.to_station}`}>
    <strong className="order-train">{item.train_code}</strong>
    <span className="order-row-route" title={`${item.from_station} → ${item.to_station}`}>{item.from_station} → {item.to_station}</span>
    <span className="order-meta">
      <span className="order-date" title={item.date}>{tripDate(item.date)}</span>
      <span>{item.seat}</span>
      <span>{kindLabel(item)}</span>
      {item.order_id ? <span className="mono">{item.order_id}</span> : null}
    </span>
    <span className="order-row-status">
      <span className={"order-status-text " + (statusTones[status] ?? "neutral")}><i className="lamp" aria-hidden="true" />{item.archive_reviewed ? "已人工复核" : statusLabel(status, item.kind)}</span>
      <small>{official ? `官方确认${item.official_verified_at === null ? "" : ` · ${shortTime(item.official_verified_at)}`}`
        : `本地记录 · ${shortTime(item.updated_at)}`}</small>
    </span>
    <div className="order-row-actions">{actions}</div>
    <PaymentMeta review={item.review} />
  </article>;
}

// Newest first, grouped by Beijing calendar day.
function Timeline({ events }: { events: OrderTimelineEvent[] }) {
  const days: { day: string; events: OrderTimelineEvent[] }[] = [];
  for (const event of [...events].reverse()) {
    const day = shanghaiDate(event.at);
    if (days.at(-1)?.day !== day) days.push({ day, events: [] });
    days.at(-1)!.events.push(event);
  }
  return <div className="order-timeline">{days.map(({ day, events: items }) => <section key={day}>
    <h4>{tripDate(day)}</h4>
    <ol>{items.map(event => <li key={event.sequence} className={event.scope}>
      <time dateTime={new Date(event.at * 1000).toISOString()} title={time(event.at)}>{clockTime(event.at)}</time>
      <span className="order-timeline-scope">{event.scope === "official" ? "官方页面证据" : "本地处理"}</span>
      <p>{event.message}</p>
    </li>)}</ol>
  </section>)}</div>;
}

function Skeleton() {
  return <div className="order-history-list" aria-hidden="true">{[0, 1].map(key => <div key={key} className="order-ticket is-skeleton">
    <div className="order-ticket-main"><i style={{ width: "46%", height: 22 }} /><i style={{ width: "62%" }} /><i style={{ width: "34%" }} /></div>
    <div className="order-ticket-stub"><i style={{ width: "48%", height: 18 }} /><i style={{ width: "86%" }} /><i style={{ width: "64%" }} /></div>
  </div>)}</div>;
}

export function OrderCenterPage({ runCommand, busy }: { runCommand: CommandRunner; busy: string | null }) {
  const [page, setPage] = useState<OrderHistoryPage>({ items: [], next_cursor: null });
  const [cursor, setCursor] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<string | null>(null);
  const [detail, setDetail] = useState<OrderHistoryDetail | null>(null);
  // Background refreshes keep the current list; only a new page or filter shows the placeholder.
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshRevision, setRefreshRevision] = useState(0);
  const [failedKey, setFailedKey] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);
  const stopping = useRailWatchStore(state => state.status.task?.status === "stopping");
  const scan = useRailWatchStore(state => state.status.history_scan);
  const activity = useRailWatchStore(state => state.status.activity);
  const monitoring = useRailWatchStore(state => state.status.monitoring);
  const [openId, setOpenId] = useState<string | null>(null);
  const currentRevision = useRailWatchStore(state => state.status.order?.order_revision);
  const orderUpdated = useRailWatchStore(state => state.status.order?.updated_at);
  const today = useBeijingToday();
  const key = pageKey(cursor, statusFilter);
  const failed = failedKey === key;
  const hasCurrentPage = loadedKey === key;
  const loading = !hasCurrentPage && !failed;

  useEffect(() => {
    let current = true;
    let inFlight = false;
    const read = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const result = await runCommand<OrderHistoryPage>("orderHistory", { limit: 20, cursor, status: statusFilter });
        if (!current) return;
        if (result) {
          setPage(result);
          setLoadedKey(key);
          setFailedKey(null);
        } else {
          setFailedKey(key);
        }
      } catch {
        if (current) setFailedKey(key);
      } finally {
        inFlight = false;
        if (current) setRefreshing(false);
      }
    };
    void read();
    const timer = monitoring ? window.setInterval(() => void read(), 5000) : null;
    return () => { current = false; if (timer !== null) window.clearInterval(timer); };
  }, [runCommand, cursor, statusFilter, key, orderUpdated, currentRevision, monitoring, scan?.state, scan?.count, refreshRevision]);

  const closeDetail = () => {
    setOpenId(null);
    setDetail(null);
  };
  useEffect(() => {
    if (!openId) return;
    let current = true;
    void runCommand<OrderHistoryDetail>("orderDetail", { intent_id: openId }).then(result => {
      if (current) setDetail(result || null);
    }, () => { if (current) setDetail(null); });
    return () => { current = false; };
  }, [openId, runCommand, monitoring, currentRevision, scan?.count, refreshRevision]);
  const refresh = () => {
    setCursor(null); closeDetail(); setRefreshing(true);
    setFailedKey(null);
    setRefreshRevision(value => value + 1);
  };
  const perform = (key: string, command: string, payload?: Record<string, unknown>) => {
    setPending(key);
    const finish = () => {
      setPending(null);
      setRefreshRevision(value => value + 1);
    };
    void (payload ? runCommand(command, payload) : runCommand(command)).then(finish, finish);
  };
  const filterBy = (value: string | null) => { setStatusFilter(value); setCursor(null); };
  const canReview = (item: OrderHistorySummary) => !failed && !loading && (item.recovery_required || Boolean(item.history_risks?.length))
    && item.intent_id && item.order_revision && !monitoring && !stopping && !pending && activity?.state !== "busy";
  const target = (item: OrderHistorySummary) => ({ intent_id: item.intent_id, order_revision: item.order_revision });
  const focusBrowserAction = <Button size="small" loading={busy === "focusBrowser"}
    onClick={() => void runCommand("focusBrowser")}>切到受控浏览器</Button>;

  const cardActions = (item: OrderHistorySummary, compact = false) => <>
    {nextStep(item) ? focusBrowserAction : null}
    {item.observing ? <Button size="small" loading={pending === "stop:" + item.intent_id}
      onClick={() => perform("stop:" + item.intent_id, "stopMonitor")}>停止本地核对</Button> : null}
    {canReview(item) ? <Button size="small" type="primary" loading={pending === "continue:" + item.intent_id}
      onClick={() => perform("continue:" + item.intent_id, "continueOrder", target(item))}>继续核对</Button> : null}
    <Button size="small" type={compact ? "text" : "default"} icon={<History size={13} aria-hidden="true" />}
      onClick={() => setOpenId(item.intent_id)}>查看时间线</Button>
  </>;

  const grouped = groups.map(group => ({ ...group, items: page.items.filter(item => orderGroup(item) === group.id) }))
    .filter(group => group.items.length);
  const attention = grouped.find(group => group.id === "attention")?.items.length ?? 0;
  const openedSummary = detail?.summary;
  const latestSummary = openedSummary && page.items.find(item => item.intent_id === openedSummary.intent_id
    && (item.updated_at > openedSummary.updated_at ||
        (item.order_revision && openedSummary.order_revision && /^\d+-/.test(item.order_revision)
         && /^\d+-/.test(openedSummary.order_revision)
         && BigInt(item.order_revision.split("-")[0]) > BigInt(openedSummary.order_revision.split("-")[0]))));
  const summary = latestSummary ?? openedSummary;
  const samePermission = summary && page.items.some(item => item.intent_id === summary.intent_id
    && item.order_revision === summary.order_revision && item.can_dismiss === true);
  const detailStep = summary ? nextStep(summary) : null;

  const historyScan = page.history_scan ?? scan;
  return <div className="order-center">
    {historyScan && historyScan.state !== "clear" ? <p role="alert" className="order-callout wait">
      历史订单检查{historyScan.count === null ? "未完成" : `发现 ${historyScan.count} 项风险`}。新交易、常规安装与清除已暂停。请保全数据并逐项核对。无当前未决时可使用保留数据的应用内更新。超过查询期的错归档请保留同单终态凭证，退出应用后按独立人工复核流程处理。
      <Button size="small" onClick={() => filterBy("history_risk")}>查看历史风险</Button>
    </p> : null}
    <header className="order-toolbar">
      <p className="order-summary" aria-live="polite">
        {loading ? "正在读取…" : hasCurrentPage && page.items.length ? <><span><strong>{page.items.length}</strong> 条订单</span>
          {attention ? <span className="order-summary-attention"><strong>{attention}</strong> 条需要你处理</span> : null}</> : null}
      </p>
      <div className="order-toolbar-actions">
        <Select aria-label="按状态筛选" prefix={<ListFilter size={14} aria-hidden="true" />} value={statusFilter ?? "all"}
          onChange={value => filterBy(value === "all" ? null : value)} options={filterOptions} popupMatchSelectWidth={false} />
        <Button icon={<RefreshCw size={14} aria-hidden="true" />} loading={refreshing} onClick={refresh}>刷新</Button>
      </div>
    </header>

    {failed ? <p role="alert">订单记录读取失败，请点击刷新重试。</p> : null}
    {loading ? <><p className="sr-only" role="status">正在读取订单记录…</p><Skeleton /></> : !hasCurrentPage ? null : page.items.length === 0 ?
      <div className="order-empty">
        <span className="order-empty-icon">{statusFilter ? <SearchX size={20} aria-hidden="true" /> : <ReceiptText size={20} aria-hidden="true" />}</span>
        {statusFilter ? <><strong>没有「{statusLabels[statusFilter] ?? statusFilter}」的订单</strong>
          <span>换个状态，或查看全部订单。</span>
          <Button size="small" onClick={() => filterBy(null)}>查看全部订单</Button></>
          : <><strong>暂无订单</strong><span>自动提交或候补的订单会出现在这里。</span></>}
      </div> :
      grouped.map(group => <section key={group.id} className={"order-section is-" + group.id} aria-labelledby={"order-group-" + group.id}>
        <h2 className="order-section-title" id={"order-group-" + group.id}>
          <i className={group.tone === "neutral" ? "lamp" : "lamp " + group.tone} aria-hidden="true" />{group.title}
          <span className="order-section-count">{group.items.length}</span>
        </h2>
        {group.id === "ended"
          ? <div className="order-row-list">{group.items.map(item => <OrderRow key={item.intent_id} item={item} actions={cardActions(item, true)} />)}</div>
          : <div className="order-history-list">{group.items.map(item =>
            <OrderTicket key={item.intent_id} item={item} group={group.id} actions={cardActions(item)} today={today} />)}</div>}
      </section>)}

    {!loading && !failed && (cursor || page.next_cursor) ? <nav className="order-pager" aria-label="订单分页">
      {cursor ? <Button onClick={() => { setCursor(null); closeDetail(); }}>回到最新</Button> : null}
      {page.next_cursor ? <Button onClick={() => { setCursor(page.next_cursor); closeDetail(); }}>
        下一页<ChevronRight size={14} aria-hidden="true" /></Button> : null}
    </nav> : null}

    <Drawer
      open={Boolean(detail)}
      onClose={closeDetail}
      size={520}
      className="order-drawer"
      title={summary ? <span className="order-drawer-title">
        <span className="order-drawer-route"><strong className="order-train">{summary.train_code}</strong>
          <span>{summary.from_station} → {summary.to_station}</span></span>
        <StatusBadge status={summary.status} kind={summary.kind} />
      </span> : null}
      footer={summary && (detailStep || canReview(summary)) ? <div className="order-drawer-actions">
        {detailStep ? focusBrowserAction : null}
        {canReview(summary) ? <Button type="primary" loading={pending === "continue:" + summary.intent_id}
          onClick={() => perform("continue:" + summary.intent_id, "continueOrder", target(summary))}>继续核对</Button>
          : null}
        {canReview(summary) && samePermission && summary.can_dismiss === true ? <Button loading={pending === "dismiss:" + summary.intent_id}
          onClick={() => perform("dismiss:" + summary.intent_id, "dismissOrder", target(summary))}>
          结束本地核对（不取消官方订单）</Button> : null}
      </div> : null}
    >
      {detail && summary ? <section className="order-detail" aria-label="订单时间线">
        <p className="order-detail-meta">
          <span className="order-date" title={summary.date}>{tripDate(summary.date)}</span>
          <span>{kindLabel(summary)}</span><span>{summary.seat}</span>
          {summary.order_id ? <span>单号 <span className="mono">{summary.order_id}</span></span> : <span>尚未取得官方单号</span>}
        </p>
        <dl className="order-detail-status">
          <div><dt>本地结果</dt><dd>{statusLabel(summary.status, summary.kind)}</dd></div>
          <div><dt>官方状态</dt><dd>{officialSummary(summary)}</dd></div>
          <div><dt>最近核对</dt><dd>{time(summary.last_checked_at)} · {summary.observing ? "本地观察中" : "当前未观察"}
            {summary.last_check_status ? ` · ${checkResult(summary.last_check_status)}` : ""}</dd></div>
        </dl>
        {detailStep ? <p className="order-callout wait"><ArrowRight size={14} aria-hidden="true" />{detailStep}</p> : null}
        <PaymentMeta review={summary.review} pendingPayment={Boolean(detailStep) && pendingPayment(summary)} />
        {summary.kind === "alternate" ? <div className="order-detail-block">
          <h3>候补条件</h3>
          <AlternateReview review={summary.review} deadline={summary.deadline} windows={summary.new_train_windows} />
        </div> : null}
        {summary.review?.deadline_reselection ? <p className="order-callout">核对不会更改截止时间。解除风险后请回到行程设置修改并重新授权。</p> : null}
        {summary.status === "dismissed" ? <p className="order-callout"><Info size={14} aria-hidden="true" />
          {summary.archive_reviewed ? "已凭独立终态凭证人工复核，原官网记录已保留。" :
            summary.history_risks?.length ? "该记录曾被本地归档，官网订单风险仍未解除。" : "已结束本地核对。官网订单不会因此取消。"}</p> : null}
        {!detail.history_complete ? <p className="order-callout" role="status"><Info size={14} aria-hidden="true" />历史事件不完整；缺失的时间不会推测补齐。</p> : null}
        {detail.events_truncated ? <p className="order-callout" role="status"><Info size={14} aria-hidden="true" />仅显示最近 500 条事件，更早记录仍保存在本地。</p> : null}
        <div className="order-detail-block">
          <h3>处理时间线{detail.events.length ? <small>最新在前 · {detail.events.length} 条</small> : null}</h3>
          {detail.events.length ? <Timeline events={detail.events} /> : <p className="order-callout">暂无事件记录。</p>}
        </div>
      </section> : null}
    </Drawer>
  </div>;
}
