"""Centralized 12306 page selectors for easier maintenance."""

from __future__ import annotations

import json

# Exact observed messages only. Query recovery and submitted-order recovery
# share wording, but retain their own page and transaction guards.
TRANSIENT_ERROR_PATTERN = (
    r"^(?:温馨提示|提示)?(?:系统忙[，,]?请稍后再试|网络超时[，,]?请(?:稍后)?(?:再试|重试))"
    r"[！!。.]?(?:确定|确认|关闭)?$"
)
TRANSIENT_ERROR_TEXT_JS = (
    "const rwTransientPattern = new RegExp(" + json.dumps(TRANSIENT_ERROR_PATTERN) + ");\n"
    r"const rwTransientError = text => rwTransientPattern.test(String(text || '').replace(/\s+/g, ''));"
)

BOOK_BUTTON_SELECTORS = (
    "a.btn72",
    "a[onclick*='getSelected']",
    ".//a[contains(text(),'预订')]",
)

ALTERNATE_BUTTON_SELECTORS = (
    "a.btn-houbu",
    "a[onclick*='houbu']",
    ".//a[contains(text(),'候补')]",
    "a.btn72.btn-houbu",
)

CONFIRM_ALTERNATE_SELECTORS = ()
SUBMIT_ALTERNATE_SELECTORS = ("#toPayBtn",)

CANDIDATE_PASSENGER_SELECTORS = (
    "#candidate_passenger_id label",
    ".candidate-list label",
    "input[name^='candidate_passenger']",
)

TABLE_HEADER_SELECTORS = (
    "#queryLeftTable thead th",
    "table thead th",
    ".t-list thead th",
    "thead th",
)

QUERY_BUTTON_ID = "query_ticket"
QUERY_TABLE_ID = "queryLeftTable"
QUERY_ROW_SELECTOR = "tr[id^='ticket_']"

PREFILL_ENTRY_ID = "preFilled1"
PREFILL_ENTRY_LINK_ID = "preFilled1href"
PREFILL_SAVE_BTN_ID = "saveBtn"
PREFILL_TRAIN_ITEM_SELECTOR = "#trainList > .ticket-result-item"
PREFILL_SEAT_ITEM_SELECTOR = ".ticket-item-buy-item-drop > .ticket-item-buy-item"
PREFILL_SELECT_BTN_SELECTOR = ".ticket-btn > a.btn.btn-hollow.btn-sm"
PREFILL_EDITOR_TABLE_SELECTOR = "table.ticket-fill-advance-table"
PREFILL_EDITOR_CONFIRM_SELECTOR = ".order-detail-ft > .btn-primary"
PREFILL_LINES_ITEM_SELECTOR = ".ticket-fill-advance-lines .lines-item"
PREFILL_DETAIL_CARD_SELECTOR = ".ticket-result-bd > .ticket-result-item"
PREFILL_BUY_BUTTON_SELECTOR = ".ticket-item-buy-item-drop > .ticket-item-buy-item a.buy-ticket-button"

# Read-only readiness shared by batch scans and final control lookup. A later
# native click and the order form readback remain authoritative.
ACTION_READY_JS = r"""
const rwActionReady = el => {
  if (!el || !el.isConnected || !el.getClientRects().length || el.matches(':disabled') ||
      el.getAttribute('aria-disabled') === 'true') return false;
  for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' ||
        Number(style.opacity) === 0) return false;
  }
  return true;
};
"""

# Shared confirmation dialog discovery for both regular (#qr_submit_id) and
# M1-verified official pre-fill (.modal + a.btn.btn-primary.ok "提交订单").
CONFIRM_DIALOG_HELPER_JS = ACTION_READY_JS + r"""
const rwDialogSelector = '.dhtmlx_window_active,.layui-layer,.modal,[role="dialog"],[role="alertdialog"],.up-box';
const rwConfirmBtnSelector = 'a.btn.btn-primary.ok,.modal-ft a.ok,.modal-ft a.btn-primary,a.ok,a.btn-primary,button';
const rwTxt = e => (e?.innerText || '').replace(/\s+/g, ' ').trim();
const rwVisible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility === 'visible');
const rwInnerDialogs = () => {
  const raw = [...document.querySelectorAll(rwDialogSelector)].filter(rwVisible);
  return raw.filter(node => !raw.some(other => other !== node && node.contains(other)));
};
const rwPrefillSubmitReady = el => (
  rwActionReady(el) && !el.classList.contains('btn-disabled') &&
  !el.hasAttribute('disabled') && rwTxt(el) === '提交订单'
);
const rwPrefillConfirmModal = () => {
  if (!/(?:^|\/)prefill_order\.html$|(?:^|\/)prefill-order\.html$/.test(location.pathname)) return null;
  const matches = [];
  for (const dialog of rwInnerDialogs()) {
    if (!/购票信息确认/.test(rwTxt(dialog)) || !dialog.querySelector('table')) continue;
    const submits = [...dialog.querySelectorAll(rwConfirmBtnSelector)].filter(rwPrefillSubmitReady);
    if (submits.length === 1) matches.push({root: dialog, button: submits[0]});
  }
  return matches.length === 1 ? matches[0] : null;
};
const rwQrConfirm = () => {
  const btn = document.querySelector('#qr_submit_id');
  if (!rwVisible(btn)) return null;
  const ready = rwActionReady(btn) && btn.classList.contains('btn92s') && !btn.classList.contains('btn92');
  return {root: btn.closest(rwDialogSelector), button: ready ? btn : null, visible: true};
};
"""

# Only the travel heading is returned. Identity document cells are validated
# locally and never copied into a result, log or order event.
REGULAR_PROMPT_JS = CONFIRM_DIALOG_HELPER_JS + r"""
const [button, passengers, seat] = arguments;
const all = (parent, selector) => [...parent.querySelectorAll(selector)].filter(rwVisible);
const dialogs = rwInnerDialogs();
if (dialogs.length !== 1 || !rwActionReady(button)) return null;
const root = dialogs[0], normal = rwQrConfirm()?.button === button;
if (!root.contains(button)) return null;
if (normal) {
  if (!root.matches('.up-box') || !(root.matches('#content_checkticketinfo_id') ||
      root.closest('#checkticketinfo_id'))) return null;
} else if (!root.matches('.dzp-confirm > .modal') || rwPrefillConfirmModal()?.button !== button) return null;
// dhtmlx wraps the up-box. Count one dialog, but still inspect everything
// visible in its shell so a sibling warning or control cannot disappear.
let shell = root;
for (let p = root.parentElement; p; p = p.parentElement)
  if ((p.matches(rwDialogSelector) || normal && p.id === 'checkticketinfo_id') && rwVisible(p)) shell = p;
const known = new Set(), permitted = new Set();
const one = selector => {
  const matches = all(root, selector);
  return matches.length === 1 ? matches[0] : null;
};
const control = (selector, ...texts) => {
  const el = one(selector);
  if (!rwActionReady(el) || !texts.includes(rwTxt(el))) return null;
  known.add(el);
  permitted.add(el);
  return el;
};
const title = one(normal ? '.up-box-hd' : '.modal-hd .modal-tit');
if (!title) return null;
if (normal) {
  const close = control('.up-box-hd a#close_checkticketdialog_id,.up-box-hd a.up-close,' +
                        '.up-box-hd a.close,.up-box-hd a.close-btn', '', '关闭');
  if (!close || !title.contains(close) || !control('a#back_edit_id','返回修改') ||
      !control('a#qr_submit_id','确认','确定')) return null;
  const parts = document.createTreeWalker(title,NodeFilter.SHOW_TEXT);
  let heading = '';
  while (parts.nextNode()) {
    const node = parts.currentNode;
    if (!close.contains(node) && rwVisible(node.parentElement)) heading += node.textContent;
  }
  if (!['请核对以下信息','确认车票信息','已查到车票，请核对以下信息'].includes(heading.trim())) return null;
} else {
  if (rwTxt(title) !== '购票信息确认' || !control(':scope > a.modal-close, .modal-hd > a.modal-close','') ||
      !control('.modal-ft a.btn.cancel','取消') || !control('.modal-ft a.btn.btn-primary.ok','提交订单')) return null;
}
known.add(title);
if (!permitted.has(button)) return null;
const head = one(normal ? '#ticketInfo_id,.confirm-trip,.up-box-bd .ticket-info' :
                          '.modal-bd > div:first-child');
if (!head || !rwTxt(head)) return null;
known.add(head);

const table = one('table');
if (!table) return null;
const rows = all(table, 'tr');
if (rows.length !== passengers.length + 1) return null;
const columns = all(rows[0], 'th');
const names = columns.map(rwTxt);
const layout = names.join('|');
const m1 = '序号|姓名|票种|席别|证件类型|证件号码';
if (layout !== m1 && !(normal && layout === '序号|席别|票种|姓名|证件类型|证件号码')) return null;
columns.forEach(el => known.add(el));
const docs = new Set(['中国居民身份证','居民身份证','港澳居民居住证','台湾居民居住证',
  '港澳居民来往内地通行证','台湾居民来往大陆通行证','外国护照','中国护照','护照',
  '外国人永久居留身份证','港澳居民来往内地通行证(含非中国籍)','外国人居留证','一代身份证','临时证']);
for (let i=0; i<passengers.length; i++) {
  const cells = all(rows[i+1], 'td');
  if (cells.length !== names.length || cells.some(el => el.colSpan !== 1 || el.rowSpan !== 1)) return null;
  const fields = Object.fromEntries(cells.map((el,j) => [names[j],rwTxt(el)]));
  if (fields.序号 !== String(i+1) || fields.姓名 !== passengers[i] || fields.票种 !== '成人票' ||
      fields.席别 !== seat || !docs.has(fields.证件类型)) return null;
  const mainland = ['居民身份证','中国居民身份证'].includes(fields.证件类型);
  if (!(mainland ? /^\d{4}\*{11}\d{2}[\dXx]$/ : /^[A-Za-z0-9]{1,4}\*{3,14}[A-Za-z0-9]{1,4}$/)
       .test(fields.证件号码)) return null;
  cells.forEach(el => known.add(el));
}
const seatArea = '#id-seat-sel,#seat_select,#erdeng1,#yideng1,#tedeng1';
if (normal) {
  const selects = all(root,'#seat_select select');
  if (selects.length && selects.length !== passengers.length) return null;
  for (const [i,el] of selects.entries()) {
    if (!(el.id === 'seat_preference_'+i || selects.length === 1 && el.id === 'seat_preference') ||
        JSON.stringify([...el.options].map(o=>o.text)) !== '["B","A","C","F"]') return null;
    known.add(el);
    permitted.add(el);
  }
  const cabins = {erdeng1:'二等座', yideng1:'一等座', tedeng1:'特等座'};
  if (all(root,'#erdeng1,#yideng1,#tedeng1').some(el=>cabins[el.id] !== seat)) return null;
  const seats = all(root, 'a,button,[role=button]').filter(el => el.closest(seatArea));
  if (seats.length && (selects.length || !Object.values(cabins).includes(seat))) return null;
  for (const el of seats) {
    const label = rwTxt(el);
    if (el.matches('input,select,textarea,[role=checkbox],[contenteditable=true]') ||
        !/^[ABCDF]$/.test(label) || (el.hasAttribute('data-seat') && el.dataset.seat !== label)) return null;
    known.add(el);
    permitted.add(el);
  }
} else {
  const links = all(root,'.modal-bd a');
  // The train record controls visibility, including on domestic segments.
  const base = 'https://mobile.12306.cn/otsmobile/h5/otsbussiness/';
  const rules = [
    ['zl-a', '《中老铁路跨境旅客联运组织规则》', 'zhonglao/international-organizationRules/international-organizationRules.html'],
    ['', '《国铁集团铁路旅客运输规程》', 'info/transportationRules.html'],
    ['gsg-a', '《广深港高速铁路跨境旅客运输组织规则》', 'info/crossBorderPassenger.html'],
    ['', '《服务条款》', 'info/serviceAnnouncement.html'],
  ].filter(([cls]) => !cls || links.some(el => el.classList.contains(cls)));
  if (links.length !== rules.length) return null;
  for (const [i,link] of links.entries()) {
    const [cls, text, path] = rules[i];
    if (link.parentElement !== links[0].parentElement || !link.matches('a.txt-primary') ||
        link.classList.contains('gsg-a') !== (cls === 'gsg-a') ||
        link.classList.contains('zl-a') !== (cls === 'zl-a') ||
        rwTxt(link) !== text || link.href !== base + path) return null;
    known.add(link);
    permitted.add(link);
  }
}
const controls = all(shell,'a,button,input,select,textarea,[role=button],[role=checkbox],[contenteditable=true]');
if (controls.length !== permitted.size || controls.some(el => !permitted.has(el))) return null;
const walker = document.createTreeWalker(shell,NodeFilter.SHOW_TEXT);
const remaining = [], seatLabels = [], inventoryText = [];
while (walker.nextNode()) {
  const node = walker.currentNode, text = node.textContent.trim();
  if (!text || !rwVisible(node.parentElement)) continue;
  let parent = node.parentElement;
  while (parent && parent !== shell && !known.has(parent)) parent = parent.parentElement;
  if (parent !== shell) continue;
  if (!root.contains(node)) return null;
  if (normal && node.parentElement.closest('#sy_ticket_num_id')) inventoryText.push(text);
  else if (normal && node.parentElement.closest(seatArea) && !/^[*本尊]/.test(text)) seatLabels.push(text);
  else remaining.push(text);
}
const randomSeat = '*系统将随机为您申请席位，暂不支持自选席位。';
if (!normal) {
  if (remaining.length !== 2 || remaining[0] !== randomSeat || remaining[1] !== '提交订单表示已阅读并同意') return null;
} else {
  const labels = seatLabels.join('').replace(/\s+/g,'');
  const count = labels.match(/已选座[：:]?(\d+)(?:\/(\d+))?(?:个)?/);
  if (count && (+count[1] > passengers.length || (count[2] && +count[2] !== passengers.length))) return null;
  if (labels.replace(count?.[0] || '', '').replace(/选座喽[！!]?|选座服务/,'').replace(/窗|过道/g,'')) return null;
  // Match whole notices only. Inventory and assignment can be separate
  // paragraphs, or one sentence split across styled spans.
  const text = inventoryText.join('') + remaining.join('');
  const inventory = /^(?:本次余票充足|尊敬的旅客，本次列车您选择的席别尚有余票)(?:，(?:您可以使用选座服务|系统将随机为您申请席位|系统将(?:自动为您|为您随机)分配席位))?[。！!]?/;
  const notice = text.match(inventory)?.[0] || '';
  const assignment = text.slice(notice.length);
  if (!text || (assignment && assignment !== randomSeat &&
      assignment !== '*如果本次列车剩余席位无法满足您的选座需求，系统将自动为您分配席位。')) return null;
}
return rwTxt(head);
"""

# The live query page also makes the seat cell itself the waitlist control.
# Read only its structural markers; hbdata contains opaque official data.
ALTERNATE_ACTION_JS = ACTION_READY_JS + r"""
const rwAlternateAction = cell => {
  if (!cell || !rwActionReady(cell)) return null;
  const controls = [...cell.querySelectorAll('a,button,div')]
    .filter(el => el.innerText.trim() === '候补');
  if (controls.length) return controls.find(rwActionReady) || null;
  if (cell.innerText.trim() === '候补' &&
      cell.matches('td[role="button"][onclick][hbdata][hbid]') &&
      cell.getAttribute('onclick')?.trim() && cell.getAttribute('hbdata')?.trim() &&
      cell.getAttribute('hbid')?.trim()) return cell;
  return null;
};
"""
