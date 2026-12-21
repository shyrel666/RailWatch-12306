import type { ReactNode } from "react";
import { Bell, Check, CircleMinus, Clock3, ShieldCheck, TrainFront, UserRound } from "lucide-react";
import { queryTargets } from "../lib/queryResults";
import { beijingTimestamp } from "../lib/saleCalendar";
import type { MonitorConfirmation } from "../types";
import "../styles/monitorConfirmation.css";

function displayTime(value: string) {
  const time = Date.parse(value);
  if (!Number.isFinite(time) || !/(?:Z|[+-]\d\d:\d\d)$/.test(value)) return value;
  const fraction = value.match(/\.\d+/)?.[0];
  return beijingTimestamp(time) + (fraction && /[1-9]/.test(fraction) ? fraction : "");
}

function TravelDate({ day, short = false }: { day: string; short?: boolean }) {
  const date = new Date(`${day}T00:00:00Z`);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== day) return day;
  return <time dateTime={day}>
    {short ? day : `${date.getUTCFullYear()}年${date.getUTCMonth() + 1}月${date.getUTCDate()}日`}
    <span>周{"日一二三四五六"[date.getUTCDay()]}</span>
  </time>;
}

function TicketItems({ items, fallback = "不限" }: { items: string[]; fallback?: string }) {
  if (!items.length) return fallback;
  return <>{items.map((item, index) => <span className="monitor-ticket-item" key={index}>
    {item}{index < items.length - 1 ? "、" : ""}
  </span>)}</>;
}

function Itinerary({ data }: { data: MonitorConfirmation }) {
  const trains = queryTargets(data.trains);
  const seats = queryTargets(data.seats);
  const passengers = data.passengers.split(/[,，、]+/).map(name => name.trim()).filter(Boolean);
  const compact = data.dates.length === 1 && trains.length <= 1 && seats.length <= 1 && passengers.length <= 1
    && !data.autoStopAt && !data.maintenance;
  return <section className="monitor-ticket" aria-label="本次行程">
    <div className="monitor-ticket-head">
      <div className="monitor-ticket-route">
        <strong>{data.from}</strong>
        <span><span className="sr-only">至</span><TrainFront size={18} aria-hidden="true" /></span>
        <strong>{data.to}</strong>
      </div>
      {data.dates.length === 1 && <div className="monitor-ticket-dates" role="group" aria-label="执行日期">
        <TravelDate day={data.dates[0]} />
      </div>}
    </div>
    {compact ? <div className="monitor-ticket-summary">
      <span>{trains.length ? <b>{trains[0]}</b> : <span>车次不限</span>}{seats[0] || "席别不限"}</span>
      <span><UserRound size={16} aria-hidden="true" /><span className="sr-only">乘车人</span>
        {passengers[0] || "未指定乘车人"}</span>
      <span><Clock3 size={16} aria-hidden="true" />
        {data.saleAt ? `${displayTime(data.saleAt)} 起售（北京时间）` : "立即开始"}</span>
    </div> : <dl className="monitor-ticket-list">
      {data.dates.length !== 1 && <div>
        <dt>执行日期</dt>
        <dd className="monitor-ticket-dates">{data.dates.length
          ? data.dates.map((day, i) => <TravelDate key={i} day={day} short />) : "未指定"}</dd>
      </div>}
      <div>
        <dt>{trains.length > 1 ? "车次优先级" : "车次"}</dt>
        <dd className={trains.length ? "monitor-ticket-trains" : undefined}><TicketItems items={trains} /></dd>
      </div>
      <div>
        <dt>{seats.length > 1 ? "席别优先级" : "席别"}</dt>
        <dd><TicketItems items={seats} /></dd>
      </div>
      <div><dt>乘车人</dt><dd><TicketItems items={passengers} fallback="未指定" /></dd></div>
      <div>
        <dt>{data.saleAt ? "起售时刻" : "启动方式"}</dt>
        <dd>{data.saleAt ? <>{displayTime(data.saleAt)}<small>北京时间</small></> : "立即开始"}</dd>
      </div>
      {data.autoStopAt && <div><dt>自动停止</dt>
        <dd>{displayTime(data.autoStopAt)}{!data.saleAt && <small>北京时间</small>}</dd></div>}
      {data.maintenance && <div><dt>维护休眠</dt>
        <dd>{data.maintenance}{!data.saleAt && !data.autoStopAt && <small>北京时间</small>}</dd></div>}
    </dl>}
  </section>;
}

function ActionRow({ title, children }: { title: string; children: ReactNode }) {
  return <div className="monitor-action">
    <dt>{children ? <><Check size={17} strokeWidth={3} aria-hidden="true" />
      <span className="sr-only">已开启</span></> : <CircleMinus size={17} aria-hidden="true" />}
      {title}
    </dt>
    <dd>{children || <span className="monitor-action-off">已关闭</span>}</dd>
  </div>;
}

export function MonitorReview({ data }: { data: MonitorConfirmation }) {
  const { submit, alternate, watch } = data;
  return <div className="monitor-review" tabIndex={0} role="region" aria-label="监控配置">
    <Itinerary data={data} />
    {(submit || alternate) && <dl className="monitor-actions">
      <ActionRow title="自动提交">{submit}</ActionRow>
      <ActionRow title="自动候补">
        {alternate && <>
          <div className="monitor-alternate">
            <span>{alternate.plan}</span>
            <div>
              <span>{alternate.deadline ? `${alternate.deadline}截止兑现` : "未选截止兑现时间"}</span>
              <span>{alternate.newTrains ? "接受新增列车" : "不接受新增列车"}</span>
            </div>
          </div>
          {alternate.newTrains && <>
            <div className="monitor-windows" role="group" aria-label="新增列车时段">
              {alternate.newTrains.windows.length
                ? alternate.newTrains.windows.map((slot, i) => <span key={i}>{slot}</span>)
                : "未设置时段"}
            </div>
            <p>{alternate.newTrains.conditions}</p>
          </>}
          <p>{alternate.terms}</p>
        </>}
      </ActionRow>
      <ActionRow title="订单核对">{watch}</ActionRow>
    </dl>}
  </div>;
}

export function MonitorNotice({ data }: { data: MonitorConfirmation }) {
  const automated = data.submit || data.alternate;
  const Icon = automated ? ShieldCheck : Bell;
  return <div className="monitor-notice">
    <Icon size={18} aria-hidden="true" />
    <div><strong>{automated ? "仅授权本次监控" : "仅查询余票并提醒"}</strong>
      <p>{data.notice}</p></div>
  </div>;
}
