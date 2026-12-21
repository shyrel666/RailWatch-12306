"""Conservative adapters for page-visible 12306 order forms and order records.

No order APIs, page globals, payment clicks, or generic success-message detection.
Unknown layouts fail closed and retain the durable intent for reconciliation.
"""
from __future__ import annotations

import re
import time
import uuid
import hashlib
import json
from dataclasses import replace
from enum import Enum
from urllib.parse import urlparse
from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException
from selenium.webdriver.common.by import By
from railwatch_orders import OrderResult, precheck_failure
from railwatch_policies import ORDER_POLICIES, TRAIN_CODE_BODY, TRAIN_CODE_PREFIX
from railwatch_selectors import CONFIRM_DIALOG_HELPER_JS, REGULAR_PROMPT_JS, TRANSIENT_ERROR_PATTERN
from railwatch_task import (TaskCancelled, browser_tab_lifecycle, browser_tab_restore_failed,
                            driver_call_section, is_session_lost, restore_browser_tab)
from railwatch_alternate_options import FORM_OPTIONS_JS, canonical_deadline, deadline_minutes, form_review, new_train_summary_matches


class ConfirmationOutcome(Enum):
    REJECTED = "rejected_before_dispatch"
    DISPATCHED = "dispatched"
    UNKNOWN = "unknown"


class _OrderTiming:
    """In-memory checkpoints; no browser calls or writes on the submit path."""

    def __init__(self):
        self.started = self.last = time.monotonic()
        self.current = None
        self.steps = []

    def step(self, name=None):
        now = time.monotonic()
        if self.current is not None:
            self.steps.append({"id": self.current,
                               "start_ms": round((self.last - self.started) * 1000, 3),
                               "duration_ms": round((now - self.last) * 1000, 3)})
        self.current, self.last = name, now


SNAPSHOT_JS = CONFIRM_DIALOG_HELPER_JS + r"""
const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility === 'visible');
const txt = e => (e?.innerText || '').replace(/\s+/g,' ').trim();
const all = (s,r=document) => [...r.querySelectorAll(s)].filter(visible);
const val = (s,r=document) => {const e=r.querySelector(s);return e?.value || txt(e);};
function paymentCountdown(root, buttons) {
  const clocks=all('#J-payment-showTime,#J-lineUp-showTime',root);
  for (const node of [...clocks,...buttons.filter(visible)]) {
    const match=/(\d+)\s*分\s*(\d{1,2})\s*秒/.exec(txt(node));
    if (!match) continue;
    const seconds=Number(match[1])*60+Number(match[2]);
    if (Number.isSafeInteger(seconds)) return seconds;
  }
  return null;
}
function seatCells(rows, seatIndex) {
  if (seatIndex<0) return [];
  const occupied=[], seats=[];
  for (const row of rows) {
    let col=0;
    for (const cell of row.cells) {
      while (occupied[col]>0) col++;
      if (col===seatIndex && cell.matches('td') && visible(cell)) seats.push(cell);
      for (let end=col+cell.colSpan; col<end; col++) occupied[col]=cell.rowSpan;
    }
    for (let i=0; i<occupied.length; i++) occupied[i]--;
  }
  return seats;
}
function regularPaymentMeta(root, cells) {
  const ticketPrice=all('.txt-price',root).map(e=>/^(?:[¥￥]\s*)?(\d+(?:\.\d+)?)\s*元?$/.exec(txt(e))).find(Boolean);
  const seatAssignments=cells.flatMap(cell=>cell.innerText.split('\n').map(value=>value.trim()));
  return {
    ticket_price:ticketPrice?.[1]||'',
    seat_assignments:[...new Set(seatAssignments.filter(value=>/^\d+车/.test(value)))].slice(0,20)
  };
}
function trainCodes(root) {
  // Keep every visible structured value, including conflicting attributes and
  // labels. Free text is checked separately in record_matches, never promoted
  // to a single authoritative train code here.
  const sources=all('[data-train-code],.train-num,.train-number,.ticket-number',root)
    .flatMap(node=>[node.getAttribute('data-train-code')||'',txt(node)]);
  // The regular card prints the train after the station names in its title.
  for (const title of all('.order-info-ticket .txt-bold.txt-lg',root)) {
    const code=/\S\s+(""" + TRAIN_CODE_BODY + r""")\s*次?$/i.exec(txt(title));
    if (code) sources.push(code[1]);
  }
  return [...new Set(sources.flatMap(source=>[...source.matchAll(
    /(?:^|[^0-9A-Za-z])(""" + TRAIN_CODE_PREFIX + r"""\d{1,5}|\d{1,5})(?![0-9A-Za-z])/gi
  )].map(match=>match[1].toUpperCase())))];
}
function passengers(root) {
  const named=all('.passenger-name strong[title],.name-yichu[title],.passenger-info .name[title]',root).map(e=>e.getAttribute('title').trim());
  if(named.length) return named;
  // Refunded waitlist cards keep this order's passenger list collapsed behind
  // the official 展开 toggle. Read only that list of a waitlist card, without
  // expanding it; other hidden names stay ignored.
  if(root.matches?.('.order-item') && txt(root.querySelector('.order-item-hd')).includes('候补单号')) {
    const collapsed=[...root.querySelectorAll('.passenger-card-list.tuipiaoHide .passenger-name strong[title]')].map(e=>e.getAttribute('title').trim());
    if(collapsed.length) return collapsed;
  }
  const fields=all('input[id^="passenger_name_"],input.name-input',root).map(e=>e.value.trim()).filter(Boolean);
  if(fields.length) return fields;
  const names=[];
  for(const table of (root.matches?.('table') ? [root] : all('table',root))) {
    const headers=[...table.querySelectorAll('th')].map(txt);
    const i=headers.findIndex(h=>h==='姓名'||h==='乘车人');
    if(i<0) continue;
    for(const row of all('tr',table)) {
      const cells=row.querySelectorAll('td');
      if(cells.length>i) {const name=val('input',cells[i])||txt(cells[i]); if(name) names.push(name);}
    }
  }
  return names;
}
const cardDetail=c=>({train:txt(c.querySelector('.ticket-number')),
 date:txt(c.querySelector('.ticket-date')),
 from:c.querySelector('.ticket-station-start .ticket-station-name')?.getAttribute('title')||'',
 to:c.querySelector('.ticket-station-end .ticket-station-name')?.getAttribute('title')||'',
 departure:txt(c.querySelector('.ticket-station-start .ticket-station-time')),
 fulfilled:c.classList.contains('success'),
 seat:txt(c.querySelector('.ticket-info-txt span'))});
const details=all('#ticket_card_list .ticket-card').map(cardDetail);
// An empty tab keeps one visible .order-item that only wraps the official
// "no orders" placeholder (observed 2026-11-10), the unloaded #not_complete
// container before its AJAX finishes, or the official seat-adjustment banner.
const isEmptyPlaceholder = root => {
  const emptyNodes = [...root.querySelectorAll(':scope > .order-empty')].filter(visible);
  return emptyNodes.length === 1
    && [...root.children].filter(visible).length === 1
    && !root.querySelector('.order-item-hd,.order-item-bd,.order-item-ft,table,button,input,select,[data-sequence],[data-sequenceno],.pay_order');
};
const isSeatAdjustNotice = root => !root.querySelector('.order-item-hd,.order-item-bd,.order-item-ft')
  && !!root.querySelector('.icon-plaint-fill')
  && /^因列车运行组织调整[，,]您的车次座位进行了如下调整[。.]不便之处[，,]请您谅解[！!]?$/.test(txt(root));
const orders=all('.order-item').filter(root=>!isEmptyPlaceholder(root) && !(root.id==='not_complete' && !root.children.length && !txt(root)) && !isSeatAdjustNotice(root)).map(root=>{
 const header=txt(root.querySelector('.order-item-hd'));
 const ids=[...header.matchAll(/(?:候补单号|订单号码?)\s*[：:]\s*([A-Za-z0-9]+)/g)].map(m=>m[1]);
 // The regular unpaid card shows only its booking date in the header. Its
 // visible payment/cancel controls carry the order identity in data-sequence.
 // Read only this card's DOM attributes; conflicting identities fail closed.
 if(root.id==='not_complete'&&!header.includes('候补单号')) {
   ids.push(...all('.order-item-ft a[data-sequence],.order-item-ft button[data-sequence]',root)
     .filter(e=>/^(去支付|立即支付|继续支付|取消订单)$/.test(txt(e)))
     .map(e=>(e.getAttribute('data-sequence')||'').trim()));
 }
 const orderId=ids.length&&ids.every(id=>/^[A-Za-z0-9]+$/.test(id))&&new Set(ids).size===1?ids[0]:'';
 const ticketStates=all('.ticket-status-name',root).map(txt);
 const state=ticketStates.length?ticketStates.join(' '):all('.order-item-hd .pull-right,.order-item-hd .txt-second,.order-status',root).map(txt).join(' ');
 const buttons=all('a,button',root);
 const payment=buttons.some(e=>{
   if (/^(去支付|立即支付|网上支付|继续支付|支付)$/.test(txt(e))) return true;
   // The official waitlist control includes a countdown. Scope this exception
   // to its own order card and control; never match arbitrary payment text.
   if (!header.includes('候补单号') || !e.matches('a.pay_order')) return false;
   const clocks=all('#J-payment-showTime',e);
   if (clocks.length!==1 || !/^\d+分\d{1,2}秒$/.test(txt(clocks[0]))) return false;
   return /^继续支付\s*[(（]\s*\d+分\d{1,2}秒\s*[)）]$/.test(txt(e));
 });
 const body=[];
 const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
 while(walker.nextNode()) {
   const node=walker.currentNode;
   if(visible(node.parentElement) && !node.parentElement.closest('.order-item-hd,.order-item-ft')) body.push(node.textContent);
 }
 const kind=header.includes('候补单号')?'alternate':'regular';
 const regularTable=kind==='regular' && root.querySelector('.order-item-bd .order-item-table');
 const columns=regularTable ? [...regularTable.querySelectorAll(':scope > colgroup > col')] : [];
 const seats=regularTable ? seatCells(all('tr',regularTable),columns.findIndex(e=>e.classList.contains('col-seat'))) : [];
 const payButtons=buttons.filter(e=>/^(?:去支付|立即支付|网上支付|继续支付|支付)(?:$|[\s(（])/.test(txt(e)));
 return {order_id:orderId,kind,
   payment_countdown_seconds:paymentCountdown(root,payButtons),
   ...(kind==='regular' ? regularPaymentMeta(root,seats) : {}),
   text:body.join(' ').replace(/\s+/g,' ').trim(),state,state_conflict:new Set(ticketStates).size>1,payment,passengers:passengers(root),
   train_codes:trainCodes(root), choices:all('.ticket-card-list .ticket-card,.ticket-card-list .ticket-card-queue',root).map(cardDetail),
   new_train_fulfilled:all('.success-temporary-train',root).some(e=>/临客.*兑现成功/.test(txt(e))),
   new_train_button:all('a.hb-add-train,a.hb-add-train2,a.hb-add-train3',root).filter(e=>txt(e)==='详情').length===1?
     all('a.hb-add-train,a.hb-add-train2,a.hb-add-train3',root).filter(e=>txt(e)==='详情')[0]:null,
   new_train_accepted:all('a.hb-add-train,a.hb-add-train2,a.hb-add-train3',root).length>0,
   success_rate:all('.success-rate',root).length===1?txt(root.querySelector('.success-rate strong')):'',
   prepay_amount:all('.order-item-ft-houbu .pull-left',root).filter(e=>/^待支付金额/.test(txt(e)))
      .map(e=>txt(e.querySelector('.txt-price .txt-mlg'))).join('|'),
   detail_button:all('a.hb-detail,a.hb-detail2,a.hb-detail3',root).filter(e=>txt(e)==='详情')[0]||null};
});
// The immediate payment page uses a legacy ticket table, not .order-item cards.
const paymentTitle = document.querySelector('#show_title_ticket');
const paymentRows = document.querySelector('#show_ticket_message');
const paymentTable = paymentRows?.closest('table');
const paymentButton = document.querySelector('#payButton');
if (!orders.length && visible(paymentTitle) && visible(paymentRows) && visible(paymentButton) &&
    !visible(document.querySelector('#show_title_ticket_fc'))) {
  const ids = [...new Set([...txt(document.body).matchAll(/订单号(?:码)?\s*[：:]\s*([A-Za-z0-9]+)/g)].map(m=>m[1]))];
  const headers = [...(paymentTable?.querySelectorAll('th') || [])].map(txt);
  const seatIndex = headers.findIndex(h=>h==='席别');
  const seats = seatIndex < 0 ? [] : all('tr',paymentRows).map(row=>txt(row.querySelectorAll('td')[seatIndex])).filter(Boolean);
  if (ids.length === 1 && paymentTable && seats.length) orders.push({
    order_id:ids[0], kind:'regular', checkout:true, text:txt(paymentTitle),
    state:'待支付', payment:true, passengers:passengers(paymentTable), seat_names:seats,
    train_codes:trainCodes(paymentTable),
    payment_countdown_seconds:paymentCountdown(document,[paymentButton]),
    ...regularPaymentMeta(paymentTable,seatCells(all('tr',paymentRows),seatIndex)),
  });
}
const dialogs=all('.dhtmlx_window_active,.layui-layer,.modal,[role="dialog"],.up-box').map(txt).filter(Boolean);
// The official post-confirmation progress dialog is not an .order-queue.
const officialProgress = all('#orderResultInfo_id .tit').some(e =>
 /^(?:正在处理[，,]请稍候[。.]?|订单已经提交[，,](?:系统正在处理中[，,]请稍等[。.]?|(?:预计等待时间超过30分钟|最新预估等待时间.+)[，,]请耐心等待[。.]?))$/.test(txt(e))) &&
 all('#iamge_status_id.i-work,#iamge_status_id.i-queue').length > 0;
// The current train_order page uses .order-queue for BOTH waiting and failure.
// A failed queue must not extend observation indefinitely or permit resubmission.
const queueFailed = all('.order-queue').some(e => /排队失败|排队已取消|排队超时/.test(txt(e)));
const queueWaiting = !queueFailed && all('.order-queue').some(e =>
 /排队|处理中/.test(txt(e)) && !/失败|取消成功|已取消|超时|异常/.test(txt(e)));
const alternatePayRoot=document.querySelector('#J-payConfirm');
const alternatePayButton=document.querySelector('#J-lineUp-toPay');
const alternateCheckout=/(?:^|\/)lineUp_payConfirm\.html$/.test(location.pathname) &&
   visible(alternatePayRoot) && visible(alternatePayButton) &&
   visible(document.querySelector('#J-lineUp-cancel')) &&
   /^\d+分\d{1,2}秒$/.test(txt(document.querySelector('#J-lineUp-showTime')));
const pendingEmptyPattern=/^(?:您没有(?:待支付(?:订单)?|未完成的?订单)|(?:暂无|没有)(?:待支付|未完成的?)订单?)(?:哦)?[～~。！]?(?:\s+您可以通过车票预订功能[，,]来制定出行计划[。！]?)?$/;
const isLoadingNode=e=>e.matches('.loading,.loading-box,#J-loading')||!!e.querySelector('img[alt="loading"],img[src*="loading"]');
const isOrderAlert=e=>!!e.closest('.subway-order,.panel-tab,#J-order-payment,#not_complete,#not_travel')||/失败|异常|错误|繁忙|超时|冲突|无法|未登录/.test(txt(e));
return {url:location.href, orders, dialogs, details, alternateCheckout,
 payment_countdown_seconds:alternateCheckout ? paymentCountdown(alternatePayRoot,[alternatePayButton]) : null,
 alternateCart:visible(document.querySelector('#hbSubmit')),
 quietCar:visible(document.querySelector('#content_defaultwarningAlert_id')) &&
   /静音车厢/.test(txt(document.querySelector('#content_defaultwarningAlert_id'))),
 regular:txt(document.querySelector('#ticket_info')||document.querySelector('#ticket_tit_id')), passengers:passengers(document),
 seats:all('select[id^="seatType_"]').map(e=>e.selectedOptions[0]?.textContent.trim()||''),
 ticketTypes:all('select[id^="ticketType_"]').filter(visible).map(e=>e.selectedOptions[0]?.textContent.trim()||''),
 deadline:val('#dafaultTime')||val('#deadline_time')||val('input.deadline-time'),
 extra:all('#planList .group-ticket,#planList .list-item').length,
 planText:txt(document.querySelector('#planList')),
 alternatePopup:visible(document.querySelector('#popup')),
 addedTrain:!!document.querySelector('#addTrainInput:checked,#addTrainInput input:checked,#contact_train:checked'),
 standing:txt(document.querySelector('#is_open')),
 pendingEmpty:all('#J-order-payment,#not_complete').some(e=>(e.id!=='not_complete'||isEmptyPlaceholder(e))&&pendingEmptyPattern.test(txt(e))) && orders.length===0 && !queueFailed && !queueWaiting && !officialProgress && !all('#chupiao_error,.panel-error,#paiduierror,.error-box,.order-error').length && !all('[role="alert"]').some(isOrderAlert) && !all('.loading,.loading-box,#J-loading,.mask').some(isLoadingNode),
 formReady:!(/(?:^|\/)prefill_list\.html$|(?:^|\/)prefill-editor\.html$/.test(location.pathname)) &&
   (visible(document.querySelector('#normal_passenger_id')) || visible(document.querySelector('#passenge_list'))),
 confirmation:visible(document.querySelector('#qr_submit_id')) || !!rwPrefillConfirmModal(),
 verification:all('#nc_1_n1z,.nc_scale,.slide-verify,#randCode,#J-loginImg').length>0,
 queueFailed, processing:!queueFailed && (officialProgress || queueWaiting) };
"""

PASSENGER_FIELDS_JS = r"""
const visible=e=>!!(e&&e.getClientRects().length&&getComputedStyle(e).visibility==='visible');
const allInputs=[...document.querySelectorAll('#normal_passenger_id input[type="checkbox"],#passenge_list input.chose-pass-dom')]
 .filter(e=>visible(e.closest('#normal_passenger_id,#passenge_list')));
const inputs=allInputs.filter(visible);
const label=e=>e.closest('label')||[...(e.labels||[])][0];
const name=e=> {const l=label(e);
 return (l?.getAttribute('title') || l?.innerText || '').replace(/[（(](?:学生|儿童|成人)[）)]/g,'').trim();};
const ticketType=e=> {
 const l=label(e), text=[e.dataset.ticketType,l?.dataset.ticketType,l?.innerText].filter(Boolean).join(' ');
 const kinds=[[/学生|\bstudent\b/i,'student'],[/儿童|\bchild\b/i,'child'],[/成人|\badult\b/i,'adult']]
   .filter(([pattern])=>pattern.test(text)).map(([,kind])=>kind);
 if (e.matches('#passenge_list input.chose-pass-dom') && e.hasAttribute('passengerInfo')) {
   // Official adult labels omit the type. Read only the type/name prefix of
   // this DOM attribute; never transport its document/token fields to Python.
   const prefix=/^([123])#([^#]+)#[^#]+#/.exec(e.getAttribute('passengerInfo')||'');
   const kind=prefix && ({'1':'adult','2':'child','3':'student'})[prefix[1]];
   if (!kind || prefix[2]!==name(e)) return 'unknown';
   kinds.push(kind);
 }
 return kinds.length && new Set(kinds).size===1 ? kinds[0] : 'unknown';
};
"""

SELECT_PASSENGERS_JS = PASSENGER_FIELDS_JS + r"""
const wanted=arguments[0], regular=arguments[1]===true;
if(!wanted.length || new Set(wanted).size!==wanted.length) return '乘车人名单为空或姓名重复，请核对行程设置';
// Collapsed rows are hidden, not absent: uniqueness must cover the whole list.
if(allInputs.some(e=>e.checked&&!inputs.includes(e))) return '官方乘客列表折叠区存在已勾选乘客，请展开核对';
for(const n of wanted) {
 if(allInputs.filter(e=>name(e)===n).length>1) return '官方乘客列表存在同名记录，无法唯一选择，请人工核对';
 const matches=inputs.filter(e=>name(e)===n);
 if(!matches.length) return '官方乘客列表未找到完整姓名匹配项，请检查列表是否已加载或展开';
 const type=ticketType(matches[0]);
 if(type==='student'||type==='child') return '目标乘客标记为学生或儿童，当前自动交易仅支持成人票';
 // Regular checkout provides a passenger-specific ticket selector after selection.
 // Unknown list labels are not adult evidence; verify_form must confirm every row.
 if(type!=='adult'&&!regular) return '候补乘客列表未明确票种，请在官方页面核对';
}
const changes=inputs.filter(e=>e.checked!==wanted.includes(name(e)));
if(changes.some(e=>e.disabled)) return '乘客勾选项不可操作，请检查官方页面';
// iCheck cancels native input clicks; its visible label is the user control.
// A normal HTML label also toggles its associated checkbox exactly once.
for(const input of changes) if(input.checked!==wanted.includes(name(input))) (label(input)||input).click();
const actual=inputs.filter(e=>e.checked).map(name);
return actual.length===wanted.length && wanted.every(n=>actual.includes(n)) || '乘客勾选结果与目标名单不一致';
"""

# The official list is rendered asynchronously after the form shell. Return
# only a count and whether every target name is present, never the names.
PASSENGER_LIST_READY_JS = PASSENGER_FIELDS_JS + r"""
const wanted=arguments[0], names=new Set(allInputs.map(name));
return {count:allInputs.length, complete:wanted.length>0 && wanted.every(n=>names.has(n))};
"""

READ_PASSENGER_BOOK_JS = r"""
// Personal-centre list, verified 2026-09-28. Read-only; never return data-val,
// checkbox values, phone numbers, tokens or full document numbers.
const visible=e=>!!(e&&e.getClientRects().length&&getComputedStyle(e).visibility==='visible');
const text=e=>(e?.innerText||'').trim();
const root=document.querySelector('#content_list');
const headers=[...(root?.querySelectorAll('.order-panel-head th')||[])].map(text);
const expected=['序号','姓名','证件类型','证件号码','手机／电话','核验状态','操作'];
const table=root?.querySelector('.order-item-table');
const unknown={recognized:false,items:[],page:0,total_pages:null,has_next:false,complete:false};
if(!visible(root)||!visible(table)||JSON.stringify(headers)!==JSON.stringify(expected)) return unknown;
const search=document.querySelector('#_search_name');
if(search?.value.trim() && search.value.trim()!=='请输入乘客姓名') return unknown;
const rows=[...table.querySelectorAll('tr')].filter(visible);
if(rows.length>10 || rows.length!==table.querySelectorAll('tr').length) return unknown;
const items=[];
for(const row of rows){
  const cells=[...row.cells];
  const nameNode=cells[1]?.querySelector('.name-yichu[title]');
  if(cells.length!==7||!visible(nameNode)||!nameNode.title.trim()||nameNode.title.trim()!==text(nameNode)) return unknown;
  const identity=cells[5].querySelector('.verification-status-user[title]');
  const label=visible(identity)?identity.title.trim():'';
  let verification='unknown';
  // Preserve pre-pass as a distinct state; it is not an official rejection.
  if(label==='已通过'&&identity.classList.contains('user-check-success')) verification='passed';
  else if(label==='预通过') verification='prepassed';
  else if(identity?.classList.contains('user-check-error')) {
    if(/未经核验|待核验/.test(label)) verification='pending';
    else if(/未通过|不再支持|重复/.test(label)) verification='failed';
  }
  const edit=cells[6].querySelector('.one-edit[data-val]');
  const self=!!cells[0].querySelector('input.UserSelf');
  // Non-self rows embed the profile type in the edit link; never click it.
  // For self there is no edit link, so the type must remain unknown. A non-self
  // row can lack type data too (hidden link, changed data-val), so self is reported apart.
  const fields=!self&&visible(edit)?edit.getAttribute('data-val').split('#'):[];
  const code=fields.length===7&&fields[0]===nameNode.title.trim()?fields[3]:'';
  const ticket_type=({'1':'adult','2':'child','3':'student'})[code]||'unknown';
  const documentText=text(cells[3]);
  const hint=documentText.length>5 ? documentText.slice(0,2)+'***'+documentText.slice(-2):'';
  items.push({name:nameNode.title.trim(),ticket_type,unsupported_ticket_type:code==='4',
    type_source:code?'profile_metadata':'unavailable',account_holder:self,verification,
    identity_hint:/^[^*＊\s]{1,2}\*{3}[^*＊\s]{1,2}$/.test(hint)?hint:''});
}
const pager=document.querySelector('.pagination');
const totalText=text(pager?.querySelector('.page-all strong'));
const currentText=text(pager?.querySelector('.page-num .active'));
const total=/^\d+$/.test(totalText)?Number(totalText):null;
const page=/^\d+$/.test(currentText)?Number(currentText):0;
const next=pager?.querySelector('a.next');
const has_next=visible(next)&&!next.classList.contains('disabled')&&next.getAttribute('aria-disabled')!=='true';
const coherent=total!==null&&total>=1&&page>=1&&page<=total&&has_next===(page<total);
return {recognized:true,items,page,total_pages:total,has_next,complete:coherent&&page===total,
  pagination_valid:coherent};
"""


READ_PASSENGER_CANDIDATES_JS = PASSENGER_FIELDS_JS + r"""
const mask=value=>{const text=(value||'').trim();return text.length>5?text.slice(0,2)+'***'+text.slice(-2):'';};
return inputs.slice(0,100).map(input=>{
 const identity=mask(label(input)?.dataset.identity||input.dataset.identity||'');
 return {name:name(input),ticket_type:ticketType(input),identity_hint:identity};
});
"""

SEAT_PREFERENCE_JS = r"""
const wanted = arguments[0] === '靠窗优先' ? ['A','F','靠窗','窗'] : ['C','D','靠过道','过道'];
const count = arguments[1];
const visible = e => !!(e && e.getClientRects().length);
const selects = [...document.querySelectorAll('select')].filter(e => visible(e) && !e.disabled &&
  !/^seatType_/.test(e.id) && [...e.options].some(o => wanted.includes(o.text.trim())));
if (selects.length === count) {
  for (const select of selects) {
    const option = [...select.options].find(o => !o.disabled && wanted.includes(o.text.trim()));
    if (!option) return false;
    select.value = option.value;
    select.dispatchEvent(new Event('change',{bubbles:true}));
  }
  return selects.every(e => wanted.includes(e.selectedOptions[0]?.text.trim()));
}
const choices = [...document.querySelectorAll('#erdeng1 a,#yideng1 a,#seat_select [data-seat]')]
  .filter(e => visible(e) && !e.classList.contains('disabled') && e.getAttribute('aria-disabled') !== 'true');
const label = e => (e.getAttribute('data-seat') || e.textContent).trim();
const selected = e => e.classList.contains('cur') || e.classList.contains('selected') || e.getAttribute('aria-pressed') === 'true';
const targets = choices.filter(e => wanted.includes(label(e)));
if (targets.length < count) return false;
const picked = targets.slice(0,count);
for (const choice of choices) if (selected(choice) !== picked.includes(choice)) choice.click();
const actual = choices.filter(selected);
return actual.length === count && actual.every(e => picked.includes(e));
"""

# Observe the DOM event, independently of WebDriver's command acknowledgement.
# The marker belongs to RailWatch, never to 12306's private application state.
CONFIRM_RECEIPT_JS = CONFIRM_DIALOG_HELPER_JS + r"""
const token = arguments[0], action = arguments[1];
if (action === 'observe') {
  const qr = rwQrConfirm();
  const prefill = qr ? null : rwPrefillConfirmModal();
  const button = qr ? qr.button : (prefill ? prefill.button : null);
  if (!button) return null;
  const receipt = {token, button, delivered: false, kind: qr ? 'qr' : 'prefill'};
  // The official handler can remove its modal synchronously. Keep one receipt
  // on this document so reading a delivered event does not depend on live DOM.
  // A navigation creates a new document and intentionally loses this evidence.
  document.__railwatchConfirmReceipt = receipt;
  button.addEventListener('click', () => { receipt.delivered = true; }, {capture:true, once:true});
  return true;
}
const receipt = document.__railwatchConfirmReceipt;
if (!receipt || receipt.token !== token) return null;
if (action === 'read') return receipt.delivered;
return null;
"""


def needs_person(snap):
    """Identify login, verification and official limits from one snapshot."""
    return bool(snap.get("verification") or re.search(
        r"登录|核验|验证码|滑块|频繁|操作过快|稍后再试|候补.*(?:上限|限额)", " ".join(snap.get("dialogs", [])))
        or re.search(r"login\.html|/login/init", snap.get("url", "")))


def transient_order_error(snap):
    """Allow only observed temporary errors, never login/rate limits or mixed dialogs."""
    if (any(snap.get(key) for key in ("verification", "confirmation", "quietCar", "queueFailed", "processing", "orders"))
            or re.search(r"login\.html|/login/init", snap.get("url", ""))):
        return False
    dialogs = snap.get("dialogs", [])
    if not dialogs:
        return False
    for dialog in dialogs:
        text = re.sub(r"\s+", "", dialog)
        if not re.fullmatch(TRANSIENT_ERROR_PATTERN, text):
            return False
    return True


# Observed on 2026-11-10 after a delivered confirmation for a passenger who already
# held a ticket for the same trip (tests/fixtures/order-conflict-live-20261110.json).
# The same notice is listed by its outer window and its inner box.
TRIP_CONFLICT_PATTERN = r"订票失败.*不能购买行程冲突车票。乘车人.{1,80}已订车票与本次购票行程冲突"


def trip_conflict_rejection(snap):
    """The official refusal to sell a ticket that overlaps one the passenger holds."""
    if any(snap.get(key) for key in ("verification", "confirmation", "quietCar", "queueFailed", "processing")):
        return False
    dialogs = snap.get("dialogs", [])
    return bool(dialogs) and all(re.search(TRIP_CONFLICT_PATTERN, re.sub(r"\s+", "", dialog)) for dialog in dialogs)


def normalized_date(value):
    match = re.search(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})", str(value))
    return "{}-{:02d}-{:02d}".format(match[1], int(match[2]), int(match[3])) if match else ""


_TOKEN_START = r"(?:(?<![0-9A-Za-z\u4e00-\u9fff])|(?<=次))"


def contains_token(text, token):
    # Avoid matching G1 inside G101, or a passenger name inside a longer name.
    # \w also matches CJK in Python, which would reject the packed official
    # format "G1307次北京丰台站"; a token may sit flush only behind the train
    # suffix 次, never inside a longer station or passenger name.
    return bool(token and re.search(_TOKEN_START + re.escape(token)
                                   + r"(?![0-9A-Za-z\u4e00-\u9fff])", str(text)))


def train_token(text, code):
    # The code may run flush into the next field: "G1307次北京丰台站（09:29开）".
    return bool(code and re.search(_TOKEN_START + re.escape(code)
                                   + r"(?:\s*次)?(?![0-9A-Za-z])", str(text)))


def seat_label(value):
    """Remove only a displayed fare, retaining the exact seat class."""
    return re.sub(r"\s*[（(]\s*[¥￥]?\s*\d+(?:\.\d+)?\s*元\s*[）)]\s*$", "", str(value)).strip()


def _form_match(text, token, suffix):
    # The optional suffix (次/站) absorbs the official page's glued layout; the
    # CJK end boundary keeps 北京 from matching inside 北京南.
    return token and re.search(_TOKEN_START + re.escape(token)
                               + r"(?:\s*" + suffix + r")?(?![0-9A-Za-z\u4e00-\u9fff])", str(text))


def form_token(text, token, suffix):
    return bool(_form_match(text, token, suffix))


def stations_in_order(text, origin, destination):
    first = _form_match(text, origin, "站")
    last = _form_match(text, destination, "站")
    return bool(first and last and first.end() <= last.start())


def record_matches(record, intent, *, known_id=""):
    if intent.kind == "alternate":
        if bool(record.get("new_train_accepted")) != bool(intent.new_train_windows):
            return False
        if intent.new_train_windows and not record.get("new_train_verified"):
            return False
        if record.get("new_train_fulfilled"):
            from railwatch_alternate_options import added_fulfillment_matches
            return added_fulfillment_matches(record, intent, known_id)
    if record.get("detail_button") and not record.get("details_verified"):
        # A collapsed official card is only a preview, not the full choice set.
        return False
    if intent.kind == "alternate" and len(intent.combinations) > 1:
        from railwatch_alternate_plan import AlternateChoice
        try:
            actual = tuple(AlternateChoice.from_detail(item) for item in record.get("choices", []))
        except (KeyError, TypeError, ValueError):
            return False
        if (record.get("kind") != "alternate" or not actual or len(set(actual)) != len(actual)
                or sorted(record.get("passengers", [])) != sorted(intent.passengers)):
            return False
        expected = set(intent.combinations)
        if set(actual) == expected:
            return True
        # A fulfilled card may retain just the winning choice. Only the bound
        # waitlist ID and an explicit fulfilled state can authorize that subset.
        return bool(known_id and record.get("order_id") == known_id and len(actual) == 1
                    and set(actual) <= expected and re.search("兑现成功|已兑现", record.get("state", "")))
    text = record.get("text", "")
    dates = {normalized_date(m[0]) for m in re.finditer(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}", text)}
    clean_text = re.sub(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}(?:日)?|\d{1,2}:\d{2}", "", text)
    structured = {str(value).strip().upper()
                  for value in [record.get("train_code", ""), *record.get("train_codes", [])]
                  if str(value).strip()}
    suffixed = {value.upper() for value in re.findall(
        r"(?<![0-9A-Za-z])(" + TRAIN_CODE_PREFIX + r"\d{1,5}|\d{1,5})\s*次(?![0-9A-Za-z])", clean_text, re.I
    )}
    # Combine independent evidence instead of letting one field hide a second
    # train. Bare numbers outside dedicated train fields may still be fares.
    prefixed = {value.upper() for value in re.findall(
        r"(?<![0-9A-Za-z])(" + TRAIN_CODE_PREFIX + r"\d{1,5})(?![0-9A-Za-z])", clean_text, re.I
    )}
    trains = structured | suffixed | prefixed
    if record.get("checkout"):
        return (record.get("kind") == intent.kind == "regular" and train_token(text, intent.train_code)
                and trains == {intent.train_code} and dates == {intent.date}
                and stations_in_order(text, intent.from_station, intent.to_station)
                and sorted(record.get("passengers", [])) == sorted(intent.passengers)
                and [seat_label(value) for value in record.get("seat_names", [])] == [intent.seat] * len(intent.passengers))
    seats = {value for value in ("二等座", "一等座", "商务座", "特等座", "无座", "硬座", "软座", "硬卧", "软卧", "高级软卧", "动卧") if contains_token(text, value)}
    return (record.get("kind") == intent.kind and train_token(text, intent.train_code)
            and trains == {intent.train_code} and dates == {intent.date} and seats == {intent.seat}
            and contains_token(text, intent.seat) and stations_in_order(text, intent.from_station, intent.to_station)
            and sorted(record.get("passengers", [])) == sorted(intent.passengers))


def _payment_review(record, observed_at):
    """Presentation metadata for a previously verified order."""
    review = {}
    countdown = record.get("payment_countdown_seconds")
    if type(countdown) is int and 0 <= countdown < 2 ** 53:
        review.update(payment_deadline_at=observed_at + countdown, payment_countdown_observed_at=observed_at)
    price = record.get("ticket_price")
    if isinstance(price, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", price):
        review["ticket_price"] = price
    seats = record.get("seat_assignments")
    if isinstance(seats, list):
        assignments = [seat for seat in seats if isinstance(seat, str) and re.match(r"^[0-9]+车", seat)][:20]
        if assignments:
            review["seat_assignments"] = assignments
    return review


class OrderPage:
    RESULT_UNKNOWN_TIMEOUT = 60.0
    RESULT_POLL_INTERVAL = 0.5

    def __init__(self, driver, stop=lambda: False, wait=None, mark=None, *, allow_fixture=False, log=None,
                 poll_interval=0.1, trip_route=None):
        self.driver, self.stop = driver, stop
        self.allow_fixture = allow_fixture
        self.wait = wait or time.sleep
        self.mark = mark or (lambda stage, detail=None: None)
        self.log = log or (lambda message: None)
        self.poll_interval = poll_interval
        # The configured (possibly city-level) stations, recorded with official
        # options so trip settings can find them; never order evidence.
        self.trip_route = trip_route
        self._people_error = ""
        self.bind_intent = None
        self.alternate_editor = None
        self.verified_alternate_signature = ""
        self.submission_allowed = lambda: self.allow_fixture and urlparse(str(self.driver.current_url)).scheme == "file"
        self.verify_account = None
        self.prefill_marker = None
        self.trip_times = ()
        self._attempted = set()

    def action_stopped(self):
        # A purchase deadline must leave read-only reconciliation available.
        return self.stop() or not self.submission_allowed()

    def dispatch_stopped(self):
        # The only account read for a dispatch is BEFORE its durable marker.
        # Check local cancellation and deadline again after a slow read.
        if self.action_stopped():
            return True
        if self.verify_account is None:
            return False
        return not self.verify_account() or self.action_stopped()

    def _save_timing(self, intent, timing):
        timing.step()
        try:
            self.mark("order_timing", {"kind": intent.kind, "steps": timing.steps})
        except Exception:
            # Timing evidence is optional and cannot change an order's outcome.
            pass

    def apply_seat_preference(self, preference, passenger_count):
        if preference not in ("靠窗优先", "靠过道优先"):
            return False
        return self.driver.execute_script(SEAT_PREFERENCE_JS, preference, passenger_count) is True

    def snapshot(self):
        try:
            value = self.driver.execute_script(SNAPSHOT_JS)
            if isinstance(value, dict):
                origin = urlparse(value.get("url", ""))
                if (origin.hostname == "kyfw.12306.cn" and origin.scheme == "https") or (self.allow_fixture and origin.scheme == "file"):
                    return value
            return {}
        except Exception:
            return {}

    def result(self, intent, *, submitted=False, known_id="", allow_empty=False):
        return self._result_from_snapshot(self.snapshot(), intent, submitted=submitted,
                                          known_id=known_id, allow_empty=allow_empty)

    def _result_with_alternate_details(self, snap, intent, *, submitted=True, known_id="", allow_empty=False):
        # A single saved choice can also be displayed as a collapsed order card.
        if intent.kind == "alternate":
            from railwatch_alternate_records import read_details
            try:
                snap = read_details(self, snap, intent, known_id)
                if intent.new_train_windows:
                    from railwatch_alternate_records import read_added_conditions
                    snap = read_added_conditions(self, snap, intent, known_id)
            except ValueError as exc:
                return OrderResult("verification", str(exc), order_id=known_id)
        return self._result_from_snapshot(snap, intent, submitted=submitted, known_id=known_id, allow_empty=allow_empty)

    def _result_from_snapshot(self, snap, intent, *, submitted=False, known_id="", allow_empty=False):
        if not snap:
            return OrderResult("unknown", "无法读取订单页面")
        if (needs_person(snap) or snap.get("dialogs")) and snap.get("orders"):
            return OrderResult("verification", "请在官方页面完成登录、核验或处理限制")
        # Only an identified, matching order can establish payment or fulfillment.
        matching = [r for r in snap.get("orders", []) if r.get("order_id")
                    and record_matches(r, intent, known_id=known_id) and (not known_id or r["order_id"] == known_id)]
        if len(matching) == 1 and not matching[0].get("state_conflict"):
            record = matching[0]
            state = record.get("state", "")
            stage = None
            if re.search("兑现失败", state): stage = "failed"
            elif re.search("已取消|已退单", state): stage = "cancelled"
            elif re.search("已过期|支付超时", state): stage = "expired"
            elif re.search("兑现成功|已兑现|交易成功", state): stage = "fulfilled"
            elif re.search("已支付", state): stage = "active" if intent.kind == "alternate" else "fulfilled"
            elif re.search("待兑现|候补中", state) and intent.kind == "alternate": stage = "active"
            elif record.get("payment") or re.search("待支付|等待支付", state): stage = "pending_payment"
            if stage:
                # A historical completed/cancelled order can have exactly the
                # same trip. It cannot establish the outcome of an unbound
                # submission, even when it is the only visible matching card.
                if stage != "pending_payment" and not known_id:
                    return OrderResult("unknown", "尚未取得本次提交的订单号，历史订单不能证明本次结果，请人工核对")
                from railwatch_alternate_options import record_review
                observed_at = time.time()
                review = record_review(record) if intent.kind == "alternate" else {}
                review.update(_payment_review(record, observed_at))
                return OrderResult(stage, order_id=record["order_id"], review=review, evidence={
                    "matched": True, "url": snap.get("url", "").split("?")[0],
                    "observed_at": observed_at, "state": state[:100],
                    "fulfillment_verified": bool(known_id and re.search("兑现成功|已兑现", state)),
                    **({"fulfilled_choices": record.get("choices", [])} if stage == "fulfilled" and intent.kind == "alternate" else {})})
        if len(matching) == 1 and matching[0].get("state_conflict"):
            return OrderResult("unknown", "已匹配到订单，但订单内车票状态不一致（如部分退票或改签），请在官方订单详情人工核对",
                               order_id=known_id)
        dialogs = " ".join(snap.get("dialogs", []))
        if snap.get("quietCar"):
            return OrderResult("verification", "官网提示可能候补到静音车厢，请在官网确认是否接受；处理后继续核对")
        if transient_order_error(snap):
            return OrderResult("verification", "官网暂时繁忙或网络超时，请核对原订单结果",
                               evidence={"transient_order_error": True})
        if needs_person(snap):
            return OrderResult("verification", "请在官方页面完成登录、核验或处理限制")
        if snap.get("queueFailed"):
            return OrderResult("verification", "官方显示排队失败，请核对原订单结果，请勿重复提交", order_id=known_id, evidence={"queue": "queueFailed"})
        if snap.get("processing"):
            return OrderResult("unknown", "官方仍在处理订单，请勿重复提交", evidence={"queue": "queuing"})
        if trip_conflict_rejection(snap):
            # Name the cause without the passenger. Ownership stays until a person
            # has checked the official orders; nothing is retried automatically.
            return OrderResult("verification",
                               "官方提示订票失败：乘车人已订车票与本次购票行程冲突。请在官方订单中核对已购车票；本工具不会自动重试",
                               evidence={"trip_conflict": True})
        # An explicit rejection before final submission cannot have created an order.
        if re.search(r"余票不足|车票已售罄|没有足够的余票|席位已售完|票已售完|已售完|已售罄|无余票", dialogs):
            if not submitted and len(snap.get("dialogs", [])) == 1 and re.fullmatch(
                    "余票不足|车票已售罄|没有足够的余票|席位已售完|票已售完|已售完|已售罄|无余票", dialogs):
                return precheck_failure("官方提示余票不足", sold_out=True)
            return OrderResult("unknown" if submitted else "verification", "官方提示余票不足")
        if dialogs and not snap.get("confirmation"):
            return OrderResult("verification", "存在未识别的订单提示，请在官方页面检查")
        # An empty view cannot prove that an in-flight or externally created
        # order does not exist. Only a known pre-submit failure releases ownership.
        return OrderResult("unknown", "未获得匹配的订单证据，请打开官方订单详情核对")

    def poll(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not self.stop():
            value = predicate()
            if value:
                return value
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.wait(min(self.poll_interval, remaining))
        return None

    def button(self, selectors):
        from railwatch_selectors import ACTION_READY_JS
        try:
            return self.driver.execute_script(ACTION_READY_JS + r"""
              for (const selector of arguments[0]) {
                for (const el of document.querySelectorAll(selector)) {
                  if (!rwActionReady(el)) continue;
                  // Official anchors are ready only after their handler is bound.
                  if (selector === '#qr_submit_id' &&
                      (!el.classList.contains('btn92s') || el.classList.contains('btn92'))) continue;
                  return el;
                }
              }
              return null;
            """, list(selectors))
        except Exception:
            return None

    def _prefill_confirmation_button(self):
        try:
            return self.driver.execute_script(
                CONFIRM_DIALOG_HELPER_JS + "return rwPrefillConfirmModal()?.button || null;"
            )
        except Exception:
            return None

    def confirmation_button(self):
        return self.button(("#qr_submit_id",)) or self._prefill_confirmation_button()

    def form_mismatch_report(self, intent):
        """Expected/actual diff for the pre-submit readback, safe for the event log."""
        snap = self.snapshot()
        if not snap:
            return "无法读取订单页面"
        text = snap.get("regular", "")
        actual_passengers = snap.get("passengers", [])
        masked = str(text)
        for name in sorted(set(intent.passengers) | set(actual_passengers), key=len, reverse=True):
            if not name:
                continue
            masked = masked.replace(name, "＜乘客＞")
        fields = [
            ("车次", intent.train_code + "次", "未读到", train_token(text, intent.train_code)),
            ("日期", intent.date, normalized_date(text) or "未读到", normalized_date(text) == intent.date),
            ("出发站", intent.from_station + "站", "未读到", form_token(text, intent.from_station, "站")),
            ("到达站", intent.to_station + "站", "未读到", form_token(text, intent.to_station, "站")),
            ("乘车人", f"{len(intent.passengers)} 位指定乘客", f"{len(actual_passengers)} 位，名单不一致",
             sorted(actual_passengers) == sorted(intent.passengers)),
            ("席别", "、".join([intent.seat] * len(intent.passengers)),
             "、".join(seat_label(value) for value in snap.get("seats", [])) or "未读到",
             [seat_label(value) for value in snap.get("seats", [])] == [intent.seat] * len(intent.passengers)),
            ("票种", "成人", "、".join(snap.get("ticketTypes", [])) or "未读到",
             len(snap.get("ticketTypes", [])) == len(intent.passengers) and
             all("成人" in value and "学生" not in value and "儿童" not in value
                 for value in snap.get("ticketTypes", []))),
        ]
        failed = "；".join(f"{name}：期望 {want}，实际 {got}" for name, want, got, matches in fields if not matches)
        if (form_token(text, intent.from_station, "站") and form_token(text, intent.to_station, "站")
                and not stations_in_order(text, intent.from_station, intent.to_station)):
            failed += "；区间：出发站与到达站顺序不一致"
        summary = f"；页面摘要：{masked[:120]}" if masked else "；页面摘要为空"
        return (failed or "各字段均已读到") + summary

    def alternate_options(self):
        data = self.driver.execute_script(FORM_OPTIONS_JS)
        if not isinstance(data, dict):
            return {}
        origin = urlparse(data.get("url", ""))
        trusted = (origin.scheme == "https" and origin.hostname == "kyfw.12306.cn"
                   and origin.path == "/otn/view/lineUp_toPay.html") or (self.allow_fixture and origin.scheme == "file")
        return data if trusted and data.get("available") else {}

    def alternate_signature(self, snap, options=None):
        fields = {key: snap.get(key) for key in ("url", "details", "passengers", "deadline", "standing", "extra", "planText", "addedTrain")}
        fields["new_train_summary"] = (self.alternate_options() if options is None else options).get("new_train_summary", "")
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def verify_form(self, intent, *, confirmation=False):
        if intent.kind == "alternate" and len(intent.combinations) > 1:
            if confirmation:
                # Do not reopen the alternatives editor behind the confirmation.
                if not self.verified_alternate_signature or self.alternate_signature(self.snapshot()) != self.verified_alternate_signature:
                    return False
            else:
                from railwatch_alternate_editor import AlternateEditor
                editor = self.alternate_editor or AlternateEditor(self)
                if not editor.verify(intent):
                    return False
        snap = self.snapshot()
        if not intent.passengers or sorted(snap.get("passengers", [])) != sorted(intent.passengers):
            return False
        if intent.kind == "alternate":
            details = snap.get("details", [])
            if any(window.date not in {choice.date for choice in intent.combinations} for window in intent.new_train_windows):
                return False
            if (len(details) != 1 or bool(snap.get("addedTrain")) != bool(intent.new_train_windows) or snap.get("alternatePopup")
                    or len(intent.combinations) == 1 and snap.get("extra")):
                return False
            if not new_train_summary_matches(self.alternate_options().get("new_train_summary", ""), intent):
                return False
            card = details[0]
            return (card.get("train") == intent.train_code and normalized_date(card.get("date")) == intent.date
                    and card.get("from") == intent.from_station and card.get("to") == intent.to_station
                    and card.get("seat") == intent.seat and intent.deadline
                    and self.deadline_matches(snap.get("deadline", ""), intent.deadline, intent.date)
                    and snap.get("standing", "").replace(" ", "") == "已关闭")
        text = snap.get("regular", "")
        return (train_token(text, intent.train_code) and normalized_date(text) == intent.date
                and stations_in_order(text, intent.from_station, intent.to_station)
                and len(snap.get("ticketTypes", [])) == len(intent.passengers)
                and all("成人" in value and "学生" not in value and "儿童" not in value
                        for value in snap.get("ticketTypes", []))
                and [seat_label(value) for value in snap.get("seats", [])] == [intent.seat] * len(intent.passengers))

    def select_regular_seats(self, intent):
        from railwatch_selectors import ACTION_READY_JS
        return self.driver.execute_script(ACTION_READY_JS + r"""
          const selects = [...document.querySelectorAll('select[id^="seatType_"]')].filter(rwActionReady);
          if (selects.length !== arguments[1]) return false;
          const label = value => value.replace(/\s*[（(]\s*[¥￥]?\s*\d+(?:\.\d+)?\s*元\s*[）)]\s*$/, '').trim();
          const choices = selects.map(select => [...select.options].filter(option =>
            !option.matches(':disabled') && label(option.text) === arguments[0]));
          if (choices.some(options => options.length !== 1)) return false;
          // Validate every passenger before changing any selection. The caller
          // still verifies the complete form before the native submit click.
          selects.forEach((select, i) => {
            if (select.selectedIndex !== choices[i][0].index) {
              select.selectedIndex = choices[i][0].index;
              select.dispatchEvent(new Event('change', {bubbles:true}));
            }
          });
          return true;
        """, intent.seat, len(intent.passengers)) is True

    def _pre_submit_result(self, intent, snap=None):
        """Return any page state that must stop further form actions."""
        snap = self.snapshot() if snap is None else snap
        result = self._result_from_snapshot(snap, intent)
        return result if not snap or snap.get("processing") or result.status != "unknown" else None

    def wait_people(self, intent):
        """True once the list holds every target name or stops growing.

        Stability is measured in time, not polls, so a short timed-mode poll
        interval cannot accept a list that is still rendering in batches.
        Returns an OrderResult if the page interrupts the wait, None when
        stopped and False on timeout.
        """
        timeout = ORDER_POLICIES["people_ready_timeout_seconds"]
        if timeout <= 0:
            return True
        stable_seconds = ORDER_POLICIES["people_stable_ms"] / 1000
        seen = {"count": None, "since": 0.0}
        def ready():
            snap = self.snapshot()
            if not snap:
                return False
            interrupted = self._pre_submit_result(intent, snap)
            if interrupted:
                return interrupted
            try:
                value = self.driver.execute_script(PASSENGER_LIST_READY_JS, list(intent.passengers))
            except Exception:
                return False  # The list may be replaced while it renders.
            if not isinstance(value, dict):
                # No readiness evidence at all: prepare_people still checks
                # every name and fails closed, as before this wait existed.
                return True
            count = value.get("count")
            if type(count) is not int or count <= 0:
                seen["count"] = None
                return False
            if value.get("complete") is True:
                return True
            now = time.monotonic()
            if count != seen["count"]:
                seen.update(count=count, since=now)
                return False
            return now - seen["since"] >= stable_seconds
        result = self.poll(ready, timeout)
        if result:
            return result
        return None if self.stop() else False

    def prepare_people(self, intent):
        result = self.driver.execute_script(SELECT_PASSENGERS_JS, list(intent.passengers), intent.kind == "regular")
        selected = result is True
        if not selected:
            expand = self.button(("#order_toggle",))
            if expand and expand.text.strip() == "展开":
                expand.click()
                result = self.driver.execute_script(SELECT_PASSENGERS_JS, list(intent.passengers), intent.kind == "regular")
                selected = result is True
        self._people_error = result if isinstance(result, str) else "乘车人选择未完成，请检查官方页面"
        return selected

    @staticmethod
    def deadline_matches(actual, expected, travel_date):
        if not actual or not expected:
            return False
        expected_relative = deadline_minutes(expected)
        if expected_relative is not None:
            return deadline_minutes(actual) == expected_relative
        if not re.fullmatch(r"\d{4}(?:年\d{1,2}月\d{1,2}日|-\d{1,2}-\d{1,2})\s+(?:[01]\d|2[0-3]):[0-5]\d", actual.strip()):
            return False
        expected_date = normalized_date(expected) or travel_date
        expected_time = re.search(r"\d{2}:\d{2}", expected)
        actual_time = re.search(r"\d{2}:\d{2}", actual)
        return bool(expected_time and actual_time and expected_time[0] == actual_time[0]
                    and normalized_date(actual) == expected_date)

    def set_deadline(self, deadline, travel_date, options=None):
        data = self.alternate_options() if options is None else options
        if (not deadline_minutes(deadline) or canonical_deadline(deadline) not in
                {canonical_deadline(value) for value in data.get("deadline_options", [])}):
            return False
        # Select an existing official option; never synthesize unsupported values.
        current = self.snapshot().get("deadline", "").strip()
        if self.deadline_matches(current, deadline, travel_date):
            return True
        # The official label may initially be blank and have zero height. Its
        # dropdown header remains the native click target in that state.
        selector = self.button((".sel-hd:has(> #dafaultTime)", "#dafaultTime"))
        if selector:
            selector.click()
            options = [option for option in self.driver.find_elements(By.CSS_SELECTOR, "#date_box li")
                       if option.is_displayed() and option.is_enabled() and option.get_attribute("aria-disabled") != "true"
                       and "disabled" not in (option.get_attribute("class") or "").split()
                       and self.deadline_matches(option.text, deadline, travel_date)]
            if len(options) == 1 and not self.action_stopped():
                options[0].click()
                return bool(self.poll(lambda: self.deadline_matches(self.snapshot().get("deadline", ""), deadline, travel_date), 2))
        return False

    def alternate_confirmation(self, intent, snap=None):
        """Recognize only the official deadline/terms confirmation for this form."""
        from railwatch_selectors import ACTION_READY_JS
        snap = self.snapshot() if snap is None else snap
        if (intent.kind != "alternate" or not snap.get("formReady") or snap.get("verification")
                or needs_person(snap) or snap.get("processing") or snap.get("orders") or not self.verify_form(intent, confirmation=True)):
            return None
        candidate = self.driver.execute_script(ACTION_READY_JS + r"""
          const txt=e=>(e?.innerText||'').replace(/\n/g,'').trim();
          const dialogs=[...document.querySelectorAll('.dhtmlx_window_active,.layui-layer,.modal,[role="dialog"],[role="alertdialog"],.up-box')]
            .filter(e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible');
          if(dialogs.length!==1 || !rwActionReady(dialogs[0]))return null;
          const dialog=dialogs[0];
          if(!dialog.matches('.dzp-confirm > .modal')||txt(dialog.querySelector('.modal-tit'))!=='提示')return null;
          const info=dialog.querySelector('.modal-bd .msg-info');
          const deadlines=info?.querySelectorAll('.txt-default');
          if(!deadlines||deadlines.length!==1)return null;
          const deadline=txt(deadlines[0]);
          const expected=`1、您的候补购票需求截止兑现时间为${deadline}，兑现成功车票视为已购车票，退改签按既有规则办理。`+
            '2、候补需求车次与已购其他车次时间冲突时，乘车日期在春运期间的，行程冲突车票将不予兑现；其他乘车日期仍将按您需求兑现候补车票，由此造成车票退改签时，按既有退改签规则办理。'+
            '3、请使用候补订单查询功能及时确认订单状态，交易结果以查询结果为准，合理规划出行时间，避免漏乘。';
          const controls=[...dialog.querySelectorAll('button,a,input,select,textarea,[role=button],[role=checkbox]')]
            .filter(e=>e.getClientRects().length && getComputedStyle(e).visibility==='visible');
          if(!deadline || txt(info)!==expected || txt(dialog)!=='提示'+expected+'取消确定' ||
              controls.length!==3 || !controls.every(rwActionReady))return null;
          const [close,cancel,ok]=controls;
          return dialog.querySelector(':scope > a.modal-close, .modal-hd > a.modal-close') === close && !txt(close) &&
            cancel.matches('.modal-ft a.btn.cancel') && txt(cancel)==='取消' &&
            ok.matches('.modal-ft a.btn.btn-primary.ok') && txt(ok)==='确定'
            ? {deadline,button:ok} : null;
        """)
        if (isinstance(candidate, dict)
                and self.deadline_matches(candidate.get("deadline"), intent.deadline, intent.date)):
            return candidate.get("button")
        return None

    def confirm_quiet_car(self, intent):
        """The quiet car notice is a distinct step and never opts into future choices."""
        from railwatch_selectors import ACTION_READY_JS
        snap = self.snapshot()
        key = (intent.intent_id, "quiet")
        if (self.action_stopped() or key in self._attempted or intent.kind != "alternate" or intent.seat != "二等座"
                or not snap.get("quietCar") or needs_person(snap) or snap.get("processing") or snap.get("orders")):
            return False
        script = ACTION_READY_JS + r"""
          const root=document.querySelector('#content_defaultwarningAlert_id');
          const txt=e=>(e?.innerText||'').replace(/\n/g,'').trim();
          const expected='选择该车次二等座可能候补到“静音车厢”席位，是否继续选择？'+
            '在静音车厢内须保持安静，动作轻柔避免产生噪声；将手机等电子设备调至静音或振动状态；在接打电话或相互交谈时离开静音车厢；在使用电子设备时佩戴耳机或关闭音源外放功能；携带儿童出行的旅客照看好孩子，避免喧哗、哭闹。';
          const complete='温馨提示关闭'+expected+'记住我的选择，不再提示取消选择仍然选择';
          if(!rwActionReady(root)||txt(root)!==complete)return null;
          const dialogs=[...document.querySelectorAll('.modal,.up-box,[role="dialog"],.dhtmlx_window_active,.layui-layer')].filter(rwActionReady);
          const remember=root.querySelectorAll('input[type=checkbox]');
          if(dialogs.length!==1||dialogs[0]!==root||remember.length!==1||remember[0].checked||
              root.querySelectorAll('a,button,[role=button],input').length!==4)return null;
          const yes=[...root.querySelectorAll('#qd_closeDefaultWarningWindowDialog_id')].filter(rwActionReady);
          const no=[...root.querySelectorAll('#qd_cancelDefaultWarningWindowDialog_id')].filter(rwActionReady);
          return yes.length===1&&txt(yes[0])==='仍然选择'&&no.length===1&&txt(no[0])==='取消选择'?yes[0]:null;
        """
        button = self.driver.execute_script(script)
        if button is None or self.dispatch_stopped():
            return False
        self._attempted.add(key)
        marker = self.mark("alternate_quiet_confirm")
        if (self.driver.execute_script(script) != button or needs_person(self.snapshot()) or self.action_stopped()):
            return False
        button.click()
        if not self.poll(lambda: not self.snapshot().get("quietCar"), 3):
            return False
        self.mark("alternate_quiet_accepted", {"marker_sequence": str(marker)})
        return True

    def wait_result(self, intent, submitted=True, timeout=None, *, known_id="", confirm_alternate=False):
        """Observe in-flight orders; only an unrecognized page can time out.

        A visible official queue is ongoing work, not missing evidence. Keep
        watching it without navigating or submitting again, and allow a fresh
        grace period when it disappears while the payment page loads. Read the
        result and progress from the same snapshot to avoid a navigation race.
        """
        timeout = self.RESULT_UNKNOWN_TIMEOUT if timeout is None else timeout
        started = time.monotonic()
        cap = getattr(self, "_probe_deadline", None)
        deadline = started + timeout if cap is None else min(started + timeout, cap)
        next_progress_log = started
        while True:
            snap = self.snapshot()
            result = self._result_with_alternate_details(snap, intent, submitted=submitted, known_id=known_id)
            if (intent.kind == "alternate" and submitted and result.status == "unknown"
                    and snap.get("alternateCheckout") and not self.stop()):
                return self.probe_submitted_alternate(intent, known_id)
            if snap.get("processing") or snap.get("queueFailed"):
                confirm_alternate = False
            if confirm_alternate and result.status in ("unknown", "verification") and not self.stop():
                confirmation = self.alternate_confirmation(intent, snap)
                if confirmation is not None:
                    key = (intent.intent_id, "deadline")
                    if key in self._attempted or self.dispatch_stopped():
                        return self._stopped_result(True)
                    self._attempted.add(key)
                    marker = self.mark("alternate_confirm_attempt")
                    if (self.action_stopped() or self.alternate_confirmation(intent) != confirmation
                            or self.action_stopped()):
                        return OrderResult("verification", "候补确认页面或授权已变化，请人工核实")
                    try:
                        confirmation.click()
                    except (ElementClickInterceptedException, StaleElementReferenceException):
                        self.mark("alternate_confirm_rejected", {"marker_sequence": str(marker)})
                        return OrderResult("verification", "候补确认未送达，请人工核实")
                    confirm_alternate = False
                    continue
            if result.status != "unknown" or self.stop():
                return result
            now = time.monotonic()
            if cap is not None and now >= cap:
                self.log("后台核对超时，保留当前订单状态，稍后继续核对。")
                return result
            if snap.get("processing"):
                deadline = now + timeout if cap is None else min(now + timeout, cap)
                if now >= next_progress_log:
                    self.log(f"官方仍在排队或处理订单，已等待 {int(now - started)} 秒，正在自动核对结果。")
                    next_progress_log = now + 30
            elif now >= deadline:
                self.log("暂未读到匹配的官方订单，已保留原订单记录，请打开官网订单详情后继续核对。")
                return result
            self.wait(min(self.RESULT_POLL_INTERVAL, max(0.01, deadline - now)))

    @staticmethod
    def _trip_heading_matches(heading, intent, times=()):
        from datetime import date
        if not isinstance(heading, str) or len(times) not in (0, 2):
            return False
        try:
            day = date.fromisoformat(intent.date)
        except ValueError:
            return False
        weekday = "一二三四五六日"[day.weekday()]
        clock = r"(?:[01]\d|2[0-3]):[0-5]\d"
        prefix = (rf"{re.escape(intent.date)}\s*(?:（(?:周|星期){weekday}）)?\s*"
                  rf"{re.escape(intent.train_code)}次\s*{re.escape(intent.from_station)}站?")
        suffix = rf"{re.escape(intent.to_station)}站?"
        match = re.fullmatch(prefix + rf"(?:（({clock})开）)?\s*[-—]\s*" +
                             suffix + rf"(?:（({clock})到）)?", heading)
        return bool(match and bool(match[1]) == bool(match[2]) and
                    (not times or match.groups() == tuple(times)))

    def _regular_prompt_matches(self, button, intent):
        snap = self.snapshot()
        if (not button or not snap or needs_person(snap) or intent.kind != "regular" or not intent.passengers
                or any(snap.get(k) for k in ("orders", "processing", "quietCar", "queueFailed"))):
            return False
        heading = self.driver.execute_script(REGULAR_PROMPT_JS, button, list(intent.passengers), intent.seat)
        return self._trip_heading_matches(heading, intent, self.trip_times)

    def _click_regular_confirmation(self, confirm, intent, *, direct_prefill=False):
        if (self.action_stopped() or intent.intent_id in self._attempted
                or not self._regular_prompt_matches(confirm, intent)):
            return OrderResult("verification", "普通单核对提示未与本次授权逐字匹配，请人工核实")
        if self.dispatch_stopped():
            return self._stopped_result(True)
        self._attempted.add(intent.intent_id)
        if direct_prefill:
            self.mark("regular_submit")
            if self.action_stopped():
                return self._stopped_result(True)
        token = uuid.uuid4().hex
        self.mark("regular_confirm_attempt")
        try:
            if self.action_stopped():
                return self._stopped_result(True)
            if (not self._regular_prompt_matches(confirm, intent)
                    or self.driver.execute_script(CONFIRM_RECEIPT_JS, token, "observe") is not True
                    or self.action_stopped()):
                return OrderResult("verification", "确认前页面或授权已变化，请人工核实")
            confirm.click()
            if self.driver.execute_script(CONFIRM_RECEIPT_JS, token, "read") is True:
                self.mark("regular_confirm_dispatched")
                return ConfirmationOutcome.DISPATCHED
        except Exception:
            pass
        self.log("确认结果未知，将保留当前页面并核对订单，不重复点击。")
        return ConfirmationOutcome.UNKNOWN

    def _post_submit(self, intent, confirmed_clicked):
        """Resolve the outcome after the official submit/confirm step.

        Continue observing an official queue until it resolves or the user
        stops. An unrecognized page gets a bounded grace period, after which a
        completed confirmation can be reconciled on the official order page.
        """
        result = self.wait_result(intent, submitted=True)
        temporary_error = (intent.kind == "regular" and confirmed_clicked
                           and result.status == "verification"
                           and result.evidence.get("transient_order_error") is True)
        if result.status != "unknown" and not temporary_error:
            return result
        snap = self.snapshot()
        if snap.get("processing"):
            if temporary_error:
                return self.wait_result(intent, submitted=True)
            return result  # Do not navigate away while the official queue is active.
        if snap.get("confirmation"):
            return OrderResult("verification",
                               "官方确认流程尚未结束，请保留当前页面核对官方订单，再点击“继续核对”；请勿重复提交。")
        if confirmed_clicked and not self.stop():
            if temporary_error:
                # Re-read before navigating: a captcha or queue may have replaced
                # the error. Only a delivered confirmation permits this one read.
                if not transient_order_error(snap):
                    return self._result_from_snapshot(snap, intent, submitted=True)
                self.mark("regular_auto_reconcile")
                self.log("官网暂时繁忙或网络超时，已确认提交点击送达，正在自动核对原订单。")
            reconciled = self.reconcile(intent, navigate=True, automatic=temporary_error)
            if temporary_error or reconciled.status != "unknown":
                return reconciled
        return result

    def reconcile(self, intent, known_id="", navigate=False, allow_empty=False, *, automatic=False):
        snap = self.snapshot()
        result = self._result_with_alternate_details(snap, intent, known_id=known_id, allow_empty=allow_empty)
        if result.status not in ("unknown", "verification") or not navigate:
            return result
        if snap.get("quietCar") or needs_person(snap) and not transient_order_error(snap) or trip_conflict_rejection(snap):
            return result
        if automatic and not transient_order_error(snap):
            return self.wait_result(intent, known_id=known_id) if snap.get("processing") else result
        if intent.kind == "alternate" and snap.get("alternateCheckout"):
            return self.probe_submitted_alternate(intent, known_id)
        if snap.get("processing"):
            return self.wait_result(intent, known_id=known_id)
        if snap.get("confirmation"):
            return OrderResult("unknown", "官方确认流程尚未结束，请保留当前页面核对，请勿重复提交", order_id=known_id)
        if snap.get("queueFailed"):
            return result
        # Explicit recovery or a delivered confirmation with a temporary error;
        # normal payment observation never navigates away.
        cap = getattr(self, "_probe_deadline", None)
        if self.stop() or (cap is not None and time.monotonic() >= cap):
            return result
        url = "https://kyfw.12306.cn/otn/view/" + ("lineUp_order.html" if intent.kind == "alternate" else "train_order.html")
        try:
            self.driver.get(url)
            # An unbound submitted regular order may still be entering the
            # official queue. Give it the normal result-loading grace period,
            # and extend observation while the SAME snapshot shows a queue.
            timeout = self.RESULT_UNKNOWN_TIMEOUT if intent.kind == "regular" and not known_id else self.RECOVERY_TAB_TIMEOUT
            result = self.wait_result(intent, known_id=known_id, timeout=timeout)
            if result.status != "unknown" or self.stop():
                return result
            # Only a previously bound identity may be sought in paid/history
            # tabs. A similar historical trip cannot establish a new order.
            if known_id:
                labels = (("待兑现订单", "已处理订单") if intent.kind == "alternate"
                          else ("未出行订单", "历史订单"))
                for label in labels:
                    if self.stop() or (cap is not None and time.monotonic() >= cap):
                        break
                    current = self.snapshot()
                    if current.get("processing"):
                        return self.wait_result(intent, known_id=known_id)
                    if current.get("confirmation"):
                        return OrderResult("unknown", "官方仍在确认订单，请保留当前页面核对", order_id=known_id)
                    tab = self._recovery_tab(label, url)
                    if tab is None:
                        break
                    tab.click()
                    result = self.wait_result(intent, known_id=known_id, timeout=self.RECOVERY_TAB_TIMEOUT)
                    if result.status != "unknown" or self.stop():
                        return result
            return OrderResult("unknown", "未找到匹配订单；请在官方未完成／未出行／历史订单中核对后继续核对"
                               if intent.kind == "regular" else "未找到匹配候补；请在官方待支付／待兑现／已处理订单中核对后继续核对",
                               order_id=known_id)
        except TaskCancelled:
            raise
        except Exception:
            return OrderResult("unknown", "订单核对失败，请保留当前订单并在官方页面核查", order_id=known_id)

    def probe_known_order(self, intent, known_id):
        """Read only the bound order in a disposable tab; preserve payment tabs."""
        if not known_id:
            return OrderResult("unknown", "缺少已绑定订单号，无法自动核对")
        return self._probe_order_tab(intent, known_id, max_wait=self.PROBE_TAB_MAX_WAIT)

    def probe_submitted_alternate(self, intent, known_id=""):
        """The checkout page triggers a read; only a matched official card binds an ID."""
        snap = self.snapshot()
        if (intent.kind != "alternate" or not snap.get("alternateCheckout") or snap.get("dialogs")
                or snap.get("verification") or snap.get("processing")):
            return self._result_from_snapshot(snap, intent, submitted=True, known_id=known_id)
        checkout_observed_at = time.time()
        checkout = self.driver.execute_script(r"""
          const text=e=>(e?.innerText||'').replace(/\s+/g,' ').trim();
          return {amount:text(document.querySelector('#J-payConfirm #detail_total')),
            rate:text(document.querySelector('#J-lineUp-toPay')).match(/预估成功率\s*[(（](\d+(?:\.\d+)?)%[)）]/)?.[1]||''};
        """)
        result = self._probe_order_tab(intent, known_id)
        if result.status == "pending_payment" and result.evidence.get("matched"):
            from railwatch_alternate_options import record_review
            review = record_review({"prepay_amount": checkout.get("amount", ""),
                                    "success_rate": checkout.get("rate", "") + "%"})
            review.update(_payment_review(snap, checkout_observed_at))
            # Prefer the matched card's payment metadata and rate when available.
            # Checkout metadata only accompanies the resulting matched pending order.
            merged = {**review, **result.review}
            if result.review.get("success_rate") is None and review.get("success_rate") is not None:
                merged.update({key: review[key] for key in ("success_rate", "success_rate_status", "success_rate_observed_at")})
            return replace(result, review=merged)
        return result

    def _probe_order_tab(self, intent, known_id, *, max_wait=None):
        driver = self.driver
        with driver_call_section(driver):
            if self.stop():
                raise TaskCancelled()
            original = driver.current_window_handle
            temporary = None
            primary_error = None
            previous_deadline = getattr(self, "_probe_deadline", None)
            if max_wait is not None:
                self._probe_deadline = time.monotonic() + max_wait
            try:
                # Capture our handle before cancellation can unwind the operation.
                with browser_tab_lifecycle(driver):
                    temporary = driver.execute("newWindow", {"type": "tab"})["value"]["handle"]
                    driver.execute("switchToWindow", {"handle": temporary})
                if self.stop():
                    raise TaskCancelled()
                return self.reconcile(intent, known_id=known_id, navigate=True)
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                self._probe_deadline = previous_deadline
                restore_browser_tab(driver, original, temporary, primary_error=primary_error)

    RECOVERY_TAB_TIMEOUT = 5.0
    PROBE_TAB_MAX_WAIT = 20.0

    def _recovery_tab(self, label, url):
        current = urlparse(self.driver.current_url)
        expected = urlparse(url)
        if not ((current.scheme, current.netloc, current.path, current.query)
                == (expected.scheme, expected.netloc, expected.path, expected.query)
                or self.allow_fixture and current.scheme == "file"):
            return None
        tabs = [element for element in self.driver.find_elements(By.CSS_SELECTOR, ".panel-tab .tab-hd-list > li > a")
                if element.is_displayed() and element.text.strip() == label and element.is_enabled()
                and element.get_attribute("aria-disabled") != "true"]
        return tabs[0] if len(tabs) == 1 else None

    def _resolved(self, intent, known_id, allow_empty=False):
        result = (self._result_with_alternate_details(self.snapshot(), intent, known_id=known_id, allow_empty=allow_empty)
                  if intent.kind == "alternate" else
                  self.result(intent, submitted=True, known_id=known_id, allow_empty=allow_empty))
        return result if result.status != "unknown" else None

    def regular(self, button, intent, *, seat_preference="无偏好", preference_handler=None):
        submitted = False
        stage = "打开乘车人页面"
        timing = _OrderTiming()
        timing.step("page_load")
        try:
            if self.action_stopped():
                return self._stopped_result(submitted)
            if button is not None:
                if self.dispatch_stopped(): return self._stopped_result(False)
                button.click()
            def ready():
                snap = self.snapshot()
                result = self._result_from_snapshot(snap, intent)
                return result if result.status in ("sold_out", "verification", "pending_payment", "fulfilled") else snap.get("formReady")
            ready_result = self.poll(ready)
            if isinstance(ready_result, OrderResult): return ready_result
            stage = "等待乘车人列表"
            if not ready_result:
                return OrderResult("verification", "乘客表单尚未加载，请检查官方页面")
            people = self._wait_people_result(intent, timing)
            if people: return people
            stage = "选择乘车人"
            timing.step("passengers")
            if self.action_stopped(): return self._stopped_result(False)
            if not self.prepare_people(intent):
                return OrderResult("verification", self._people_error)
            stage = "选择席别"
            timing.step("seats")
            if self.action_stopped(): return self._stopped_result(False)
            if not self.select_regular_seats(intent):
                return OrderResult("verification", "尚未点击提交订单：席别选项未能唯一匹配，请检查官方页面")
            stage = "核对订单信息"
            timing.step("readback")
            if not self.poll(lambda: self.verify_form(intent), 6):
                self.log("回读核对未通过，已停止自动提交：" + self.form_mismatch_report(intent))
                return OrderResult("verification", "车次、日期、区间、乘客、成人票种或席别回读不一致，尚未提交订单")
            submit = self.button(("#submitOrder_id",))
            if not submit: return precheck_failure("提交按钮不可用")
            interrupted = self._pre_submit_result(intent)
            if interrupted: return interrupted
            if self.dispatch_stopped(): return self._stopped_result(False)
            stage = "提交订单"
            timing.step("submit")
            self.mark("regular_submit")
            submitted = True  # Set before click: a transport error may follow a successful action.
            if self.action_stopped(): return self._stopped_result(True)
            if not self.verify_form(intent) or self._pre_submit_result(intent) or self.action_stopped():
                return OrderResult("verification", "提交前页面已变化，请人工核实")
            submit.click()
            timing.step("confirmation_wait")
            def confirm_or_result():
                result = self.result(intent, submitted=True)
                if result.evidence.get("queue"):
                    return result
                return result if result.status != "unknown" else self.button(("#qr_submit_id",))
            # Stop cancels further clicks, including confirmation. The durable
            # submit marker remains available for read-only reconciliation.
            confirm = self.poll(confirm_or_result, timeout=30)
            if self.stop():
                return self._stopped_result(submitted)
            if isinstance(confirm, OrderResult): return confirm
            confirmed_clicked = False
            if confirm is None:
                confirm = self.button(("#qr_submit_id",))
            if confirm:
                if self.action_stopped():
                    return self._stopped_result(submitted)
                if not self._regular_prompt_matches(confirm, intent):
                    return OrderResult("verification", "普通单提示内容不符，请人工核实")
                timing.step("confirmation_action")
                if seat_preference != "无偏好":
                    try:
                        applied = (preference_handler(seat_preference) if preference_handler else
                                   self.apply_seat_preference(seat_preference, len(intent.passengers))) is True
                    except Exception:
                        applied = False
                    self.log(f"座位偏好已回读确认：{seat_preference}" if applied else
                             f"未能应用座位偏好（{seat_preference}），当前页面不支持或可选位置不足，将按官方分配继续。")
                if self.action_stopped():
                    return self._stopped_result(submitted)
                stage = "确认订单"
                confirmation = self._click_regular_confirmation(confirm, intent)
                if isinstance(confirmation, OrderResult):
                    return confirmation
                confirmed_clicked = confirmation is ConfirmationOutcome.DISPATCHED
            timing.step("result_wait")
            return self._post_submit(intent, confirmed_clicked)
        except Exception as exc:
            # Exception text can contain passenger data and browser internals.
            self.log(f"自动提交在{stage}阶段中断（{type(exc).__name__}）；"
                     + ("已尝试提交，需要核对官方订单。" if submitted else "尚未点击提交订单。"))
            result = self.result(intent, submitted=submitted)
            if not submitted and result.status == "unknown":
                return OrderResult("verification", f"尚未点击提交订单：{stage}失败，请检查官方页面后继续核对")
            return result
        finally:
            self._save_timing(intent, timing)

    def alternate(self, button, intent, *, plan_config=None):
        submitted = False
        stage = "打开候补页面"
        timing = _OrderTiming()
        timing.step("page_load")
        try:
            if self.action_stopped():
                return self._stopped_result(submitted)
            # One seat-specific button has already been chosen by the query adapter.
            if button is not None:
                if self.dispatch_stopped(): return self._stopped_result(False)
                self.mark("alternate_first_action")
                if self.action_stopped(): return self._stopped_result(False)
                button.click()
            def order_page():
                snap = self.snapshot()
                if snap.get("quietCar") and self.confirm_quiet_car(intent):
                    snap = self.snapshot()
                result = self._result_from_snapshot(snap, intent)
                if result.status == "verification": return result
                if snap.get("details"): return True
                return self.button(("#hbSubmit",))
            next_step = self.poll(order_page)
            if isinstance(next_step, OrderResult): return next_step
            if next_step is not True and next_step is not None:
                if self.action_stopped(): return self._stopped_result(False)
                next_step.click()
            if not self.poll(lambda: self.snapshot().get("details")):
                return OrderResult("verification", "请检查候补需求清单并进入候补订单页")
            if plan_config is not None and plan_config.get("alternate_mode") == "multiple" and not intent.choices:
                from railwatch_alternate_editor import AlternateEditor
                if self.bind_intent is None:
                    return OrderResult("verification", "多组合候补缺少持久化通道")
                timing.step("alternatives")
                stage = "选择候补组合"
                self.alternate_editor = AlternateEditor(self, plan_config)
                intent = self.alternate_editor.populate(intent).for_choice_dates()
                self.bind_intent(intent)
            stage = "等待乘车人列表"
            people = self._wait_people_result(intent, timing)
            if people: return people
            timing.step("passengers")
            stage = "选择乘车人"
            if self.action_stopped(): return self._stopped_result(False)
            if not self.prepare_people(intent):
                return OrderResult("verification", self._people_error)
            timing.step("deadline")
            stage = "选择截止兑现时间"
            options = self.alternate_options()
            if self.action_stopped(): return self._stopped_result(False)
            if not self.set_deadline(intent.deadline, intent.date, options):
                review = form_review(intent, options, self.snapshot(), self.trip_route)
                if review["deadline_options"]:
                    self.mark("alternate_options", review)
                return OrderResult("verification", "所选截止时间不在当前官网选项中或未能回读，请核实后回到行程设置修改并重新授权",
                                   review={**review, "deadline_reselection": True})
            from railwatch_new_trains import set_new_trains
            stage = "设置新增列车条件"
            if self.action_stopped(): return self._stopped_result(False)
            set_new_trains(self, intent)
            timing.step("readback")
            stage = "核对候补信息"
            if not self.verify_form(intent):
                return OrderResult("verification", "候补组合不匹配，或包含额外车次、席别、无座设置")
            self.verified_alternate_signature = self.alternate_signature(self.snapshot())
            # Wait only for the official submit control: the success rate is a
            # display-only estimate and must never delay the submission.
            submit = self.poll(lambda: self.button(("#toPayBtn",)), 3)
            if self.stop(): return precheck_failure("提交前已停止")
            if not submit: return precheck_failure("候补提交按钮不可用")
            snap, options = self.snapshot(), self.alternate_options()
            interrupted = self._pre_submit_result(intent, snap)
            if interrupted: return interrupted
            if self.alternate_signature(snap, options) != self.verified_alternate_signature:
                return OrderResult("verification", "等待提交按钮时候补方案已变化，请核对原方案")
            review = form_review(intent, options, snap, self.trip_route)
            review["form_signature"] = self.verified_alternate_signature
            self.mark("alternate_form", review)
            if self.dispatch_stopped(): return self._stopped_result(False)
            timing.step("submit")
            stage = "提交候补订单"
            self.mark("alternate_submit")
            submitted = True
            if self.action_stopped(): return self._stopped_result(True)
            if (not self.verify_form(intent, confirmation=True) or self._pre_submit_result(intent)
                    or self.alternate_signature(self.snapshot()) != self.verified_alternate_signature or self.action_stopped()):
                return OrderResult("verification", "候补提交前页面已变化，请人工核实")
            submit.click()
            timing.step("result_wait")
            return self.wait_result(intent, confirm_alternate=True)
        except Exception as exc:
            if is_session_lost(exc):
                if submitted:
                    return OrderResult("unknown", "受控浏览器会话已失效。已尝试提交，请在官方页面核对原候补订单。")
                return OrderResult("verification", "受控浏览器会话已失效，尚未点击提交。请重新打开受控浏览器。")
            if isinstance(exc, ValueError):
                if self.stop():
                    return self._stopped_result(submitted)
                return OrderResult("verification", str(exc))
            if browser_tab_restore_failed(exc):
                return OrderResult("unknown", "未能恢复原订单标签页，请在官方页面核对已提交的候补订单。")
            self.log(f"自动候补在{stage}阶段中断（{type(exc).__name__}）；"
                     + ("已尝试提交，需要核对官方订单。" if submitted else "尚未点击提交订单。"))
            result = self.result(intent, submitted=submitted)
            if not submitted and result.status == "unknown":
                return OrderResult("verification", f"尚未点击提交订单：{stage}失败，请在官方页面检查后继续核对")
            return result
        finally:
            self._save_timing(intent, timing)

    def _wait_people_result(self, intent, timing):
        """None when the passenger list is ready; otherwise the pre-submit result."""
        timing.step("people_wait")
        ready = self.wait_people(intent)
        if ready is None or self.stop():
            return self._stopped_result(False)
        if isinstance(ready, OrderResult):
            return ready
        if ready:
            # The list probe and this handoff are separate browser commands;
            # a prompt may have appeared after the last poll's page check.
            return self._pre_submit_result(intent)
        return OrderResult("verification", "尚未提交订单：官方乘客列表未加载完成，请检查官方页面")

    @staticmethod
    def _stopped_result(submitted):
        if not submitted:
            return precheck_failure("已停止，尚未点击提交订单")
        return OrderResult("unknown", "已停止后续操作；已尝试提交，请在当前官方页面核对原订单，请勿重复提交")
