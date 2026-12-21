"""Before automated buying starts: does the account already hold this trip?

The journal only knows orders this tool submitted. A ticket bought in the 12306
App or on the website is invisible to it, and outside the Spring Festival period
the official waitlist still fulfils a ticket that conflicts with one already held.

Read-only: official orders are read in a temporary tab and nothing on them is
clicked. Incomplete reads block automation at the caller. Only an
identified, active order of a configured passenger on a task date counts, and
only for a target train or one of the task's exact station pairs.
"""
from __future__ import annotations

import re
import time

from selenium.common.exceptions import ElementClickInterceptedException

from railwatch_config_contract import parse_codes, parse_passenger_names
from railwatch_order_page import normalized_date, stations_in_order, train_token
from railwatch_task import (TaskCancelled, browser_tab_lifecycle, driver_call_section,
                            is_session_lost, restore_browser_tab)

ORDER_URL = "https://kyfw.12306.cn/otn/view/train_order.html"
UNFINISHED_TAB, UNTRAVELED_TAB = "未完成订单", "未出行订单"
# States seen on real cards (2026-11-10). An unknown state is not evidence of a held ticket.
ACTIVE_STATE = re.compile("已支付|待支付|等待支付")

# Read-only transport observer injected only into the temporary order tab before navigation.
# Records only sanitized boolean/count metadata; never stores response bodies or passenger PII.
ORDER_TRANSPORT_OBSERVER_JS = r"""
(() => {
  if (window.__railwatchOrderTransport?.installed) return;
  const UNPARSEABLE = Symbol('unparseable');
  const makeBucket = () => ({
    requests: 0, inFlight: 0, ok: false, empty: false, failed: false,
    count: null, total: null, cache: false, scoped: false, idHash: null,
  });
  const state = {
    installed: true,
    unfinished: makeBucket(),
    untraveled: makeBucket(),
  };
  const localDateStr = offset => {
    const d = new Date();
    d.setDate(d.getDate() + offset);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  };
  const isDate = v => /^\d{4}-\d{2}-\d{2}$/.test(v);
  const parseUrlMeta = rawUrl => {
    try {
      const parsed = new URL(String(rawUrl || ''), location.href);
      if (parsed.origin !== location.origin) return null;
      if (parsed.pathname === '/otn/queryOrder/queryMyOrderNoComplete') {
        return { endpoint: 'unfinished' };
      }
      if (parsed.pathname === '/otn/queryOrder/queryMyOrder') {
        const sp = parsed.searchParams;
        const minStart = localDateStr(-29);
        const minEnd = localDateStr(0);
        const urlWheres = sp.getAll('query_where').map(v => (v === 'H' || v === 'G' ? v : '?'));
        const filters = [...sp.getAll('sequeue_train_name'), ...sp.getAll('sequence_no')];
        const pageIdx = sp.getAll('pageIndex');
        const pageSize = sp.getAll('pageSize');
        const qType = sp.getAll('queryType');
        const starts = sp.getAll('queryStartDate');
        const ends = sp.getAll('queryEndDate');
        const urlBadScope = (
          filters.some(v => v.trim() !== '')
          || pageIdx.some(v => v !== '0')
          || pageSize.some(v => !/^\d+$/.test(v) || Number(v) < 8)
          || qType.some(v => v !== '1')
          || starts.some(v => !isDate(v) || v > minStart)
          || ends.some(v => !isDate(v) || v < minEnd)
        );
        return {
          endpoint: 'queryMyOrder',
          urlWheres,
          urlBadScope,
          urlPage0: pageIdx.length === 1 && pageIdx[0] === '0',
          urlPageSizeOk: pageSize.length === 1 && /^\d+$/.test(pageSize[0]) && Number(pageSize[0]) >= 8,
          urlType1: qType.length === 1 && qType[0] === '1',
          urlStartOk: starts.length === 1 && isDate(starts[0]) && starts[0] <= minStart,
          urlEndOk: ends.length === 1 && isDate(ends[0]) && ends[0] >= minEnd,
          urlHasFilterKey: sp.has('sequeue_train_name'),
        };
      }
    } catch {}
    return null;
  };
  const parseBodyParams = body => {
    if (body === UNPARSEABLE) return { valid: false, params: null };
    if (body === undefined || body === null || body === '') {
      return { valid: true, params: new URLSearchParams() };
    }
    if (typeof body === 'string') {
      return { valid: true, params: new URLSearchParams(body) };
    }
    if (typeof URLSearchParams !== 'undefined' && body instanceof URLSearchParams) {
      return { valid: true, params: new URLSearchParams(body.toString()) };
    }
    if (typeof FormData !== 'undefined' && body instanceof FormData) {
      const params = new URLSearchParams();
      for (const [k, v] of body.entries()) {
        if (typeof v !== 'string') return { valid: false, params: null };
        params.append(k, v);
      }
      return { valid: true, params };
    }
    return { valid: false, params: null };
  };
  const classifyMeta = (meta, body) => {
    if (!meta) return null;
    if (meta.endpoint === 'unfinished') {
      const bp = parseBodyParams(body);
      return { key: 'unfinished', validRequest: bp.valid, scoped: bp.valid && location.search === '' };
    }
    const bp = parseBodyParams(body);
    if (!bp.valid) {
      return { key: 'untraveled', validRequest: false, scoped: false };
    }
    const sp = bp.params;
    const wheres = [...meta.urlWheres, ...sp.getAll('query_where')];
    if (wheres.length > 0 && wheres.every(w => w === 'H')) return null;
    const minStart = localDateStr(-29);
    const minEnd = localDateStr(0);
    const filters = [...sp.getAll('sequeue_train_name'), ...sp.getAll('sequence_no')];
    const pageIdx = sp.getAll('pageIndex');
    const pageSize = sp.getAll('pageSize');
    const qType = sp.getAll('queryType');
    const starts = sp.getAll('queryStartDate');
    const ends = sp.getAll('queryEndDate');
    const validRequest = (
      wheres.length > 0 && wheres.every(w => w === 'G')
      && !meta.urlBadScope
      && !filters.some(v => v.trim() !== '')
      && !pageIdx.some(v => v !== '0')
      && !pageSize.some(v => !/^\d+$/.test(v) || Number(v) < 8)
      && !qType.some(v => v !== '1')
      && !starts.some(v => !isDate(v) || v > minStart)
      && !ends.some(v => !isDate(v) || v < minEnd)
    );
    const scoped = Boolean(
      validRequest
      && location.search === ''
      && (meta.urlPage0 || pageIdx.length === 1)
      && (meta.urlPageSizeOk || pageSize.length === 1)
      && (meta.urlType1 || qType.length === 1)
      && (meta.urlStartOk || starts.length === 1)
      && (meta.urlEndOk || ends.length === 1)
      && (meta.urlHasFilterKey || sp.has('sequeue_train_name'))
    );
    return { key: 'untraveled', validRequest, scoped };
  };
  const isEmptyMessages = msg => (
    msg === undefined || msg === null || msg === ''
    || (Array.isArray(msg) && msg.every(item => item === undefined || item === null || (typeof item === 'string' && !item.trim())))
  );
  const isEmptyValidateMessages = vm => (
    vm === undefined || vm === null || vm === ''
    || (Array.isArray(vm) && vm.length === 0)
    || (typeof vm === 'object' && !Array.isArray(vm) && Object.keys(vm).length === 0)
  );
  const fnv1a = items => {
    const joined = [...items].sort().join('\n');
    let h = 0x811c9dc5;
    for (let i = 0; i < joined.length; i++) {
      h ^= joined.charCodeAt(i);
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return h >>> 0;
  };
  const orderIdsHash = list => {
    const seen = new Set();
    for (const item of list) {
      if (!item || typeof item !== 'object' || Array.isArray(item)) return null;
      const id = typeof item.sequence_no === 'string' ? item.sequence_no.trim() : '';
      if (!/^[A-Za-z0-9]+$/.test(id) || seen.has(id)) return null;
      if (item.tickets !== undefined) {
        if (!Array.isArray(item.tickets) || item.tickets.length === 0) return null;
        for (const ticket of item.tickets) {
          const name = ticket?.passengerDTO?.passenger_name;
          if (typeof name !== 'string' || !name.trim()) return null;
        }
      }
      seen.add(id);
    }
    return fnv1a(seen);
  };
  const beginRequest = info => {
    const bucket = state[info.key];
    bucket.requests += 1;
    bucket.inFlight += 1;
    bucket.ok = false; bucket.empty = false;
    bucket.count = null; bucket.total = null; bucket.cache = false; bucket.idHash = null;
    if (!info.validRequest || bucket.requests > 1) {
      bucket.failed = true;
      bucket.scoped = false;
    } else if (!bucket.failed) {
      bucket.scoped = Boolean(info.scoped);
    }
    return bucket;
  };
  const recordResult = (bucket, httpStatus, rawText, preParsed, validRequest) => {
    bucket.inFlight = Math.max(0, bucket.inFlight - 1);
    const fail = () => {
      bucket.ok = false; bucket.empty = false; bucket.failed = true;
      bucket.count = null; bucket.total = null; bucket.cache = false;
      bucket.scoped = false; bucket.idHash = null;
    };
    if (!validRequest || bucket.failed || bucket.requests !== 1) return fail();
    if (!(httpStatus >= 200 && httpStatus < 300)) return fail();
    let parsed = preParsed;
    if (parsed === undefined) {
      try { parsed = JSON.parse(rawText); } catch { return fail(); }
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return fail();
    if (parsed.status !== true) return fail();
    if (parsed.httpstatus !== undefined && parsed.httpstatus !== 200) return fail();
    if (!isEmptyMessages(parsed.messages) || !isEmptyValidateMessages(parsed.validateMessages)) return fail();
    if (bucket === state.unfinished) {
      const data = parsed.data;
      if (data === null || data === undefined || data === '') {
        bucket.ok = true; bucket.empty = true; bucket.failed = false;
        bucket.count = 0; bucket.total = 0; bucket.cache = false; bucket.idHash = fnv1a([]);
        return;
      }
      if (typeof data === 'object' && !Array.isArray(data)) {
        if (data.existError === 'Y' || (typeof data.errorMsg === 'string' && data.errorMsg.trim())) return fail();
        if (data.to_page === 'db' && Array.isArray(data.orderDBList)) {
          const idHash = orderIdsHash(data.orderDBList);
          if (idHash === null) return fail();
          bucket.ok = true; bucket.empty = data.orderDBList.length === 0; bucket.failed = false;
          bucket.count = data.orderDBList.length; bucket.total = data.orderDBList.length;
          bucket.cache = false; bucket.idHash = idHash;
          return;
        }
        if (data.to_page === 'cache') {
          bucket.ok = true; bucket.empty = false; bucket.failed = false;
          bucket.count = null; bucket.total = null; bucket.cache = true; bucket.idHash = null;
          return;
        }
      }
      return fail();
    }
    const data = parsed.data;
    if (!data || typeof data !== 'object' || Array.isArray(data) || !Array.isArray(data.OrderDTODataList)) {
      return fail();
    }
    if (data.existError === 'Y' || (typeof data.errorMsg === 'string' && data.errorMsg.trim())) return fail();
    const idHash = orderIdsHash(data.OrderDTODataList);
    if (idHash === null) return fail();
    const count = data.OrderDTODataList.length;
    const rawTotal = data.order_total_number;
    let total = null;
    if (rawTotal !== undefined && rawTotal !== null && rawTotal !== '') {
      if (typeof rawTotal === 'number') {
        if (!Number.isSafeInteger(rawTotal) || rawTotal < 0) return fail();
        total = rawTotal;
      } else if (typeof rawTotal === 'string') {
        const trimmed = rawTotal.trim();
        if (!/^(?:0|[1-9]\d*)$/.test(trimmed)) return fail();
        const num = Number(trimmed);
        if (!Number.isSafeInteger(num)) return fail();
        total = num;
      } else {
        return fail();
      }
    }
    if (count > 0 && total === null) return fail();
    if (total !== null && total < count) return fail();
    if (count === 0 && total !== null && total !== 0) return fail();
    bucket.ok = true;
    bucket.failed = false;
    bucket.count = count;
    bucket.total = total;
    bucket.empty = count === 0 && (total === null || total === 0);
    bucket.cache = false;
    bucket.idHash = idHash;
  };
  const metas = new WeakMap();
  const open = XMLHttpRequest.prototype.open;
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url, ...rest) {
    metas.set(this, parseUrlMeta(url));
    return open.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function(body, ...rest) {
    const info = classifyMeta(metas.get(this), body);
    if (!info) return send.call(this, body, ...rest);
    const bucket = beginRequest(info);
    let settled = false;
    const onEnd = () => {
      if (settled) return;
      settled = true;
      try {
        if (this.responseType === 'json') {
          recordResult(bucket, this.status, '', this.response, info.validRequest);
        } else {
          recordResult(bucket, this.status, typeof this.responseText === 'string' ? this.responseText : '', undefined, info.validRequest);
        }
      } catch {
        recordResult(bucket, 0, '', undefined, false);
      }
    };
    this.addEventListener('loadend', onEnd, { once: true });
    try {
      return send.call(this, body, ...rest);
    } catch (err) {
      if (!settled) {
        settled = true;
        this.removeEventListener('loadend', onEnd);
        recordResult(bucket, 0, '', undefined, false);
      }
      throw err;
    }
  };
  if (typeof window.fetch === 'function') {
    const origFetch = window.fetch;
    const attachFetch = (promise, info) => {
      const bucket = beginRequest(info);
      promise.then(
        res => res.clone().text().then(
          txt => recordResult(bucket, res.status, txt, undefined, info.validRequest),
          () => recordResult(bucket, 0, '', undefined, false)
        ),
        () => recordResult(bucket, 0, '', undefined, false)
      );
    };
    window.fetch = function(input, init) {
      const url = typeof input === 'string' || input instanceof URL ? input : input?.url;
      const meta = parseUrlMeta(url);
      if (meta && init?.body === undefined && typeof Request !== 'undefined' && input instanceof Request) {
        let bodyPromise;
        try {
          bodyPromise = input.clone().text();
        } catch {
          bodyPromise = Promise.resolve(UNPARSEABLE);
        }
        const promise = origFetch.call(this, input, init);
        bodyPromise.then(
          raw => {
            const info = classifyMeta(meta, raw);
            if (info) attachFetch(promise, info);
          },
          () => {
            const info = classifyMeta(meta, UNPARSEABLE);
            if (info) attachFetch(promise, info);
          }
        );
        return promise;
      }
      const info = classifyMeta(meta, init?.body);
      const promise = origFetch.call(this, input, init);
      if (info) attachFetch(promise, info);
      return promise;
    };
  }
  window.__railwatchOrderTransport = state;
})();
"""

TAB_STATE_JS = r"""
const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility === 'visible');
const text = e => (e?.innerText || '').replace(/\s+/g, ' ').trim();
const isLoading = e => visible(e) && (e.matches('.loading,.loading-box,#J-loading') || !!e.querySelector('img[alt="loading"],img[src*="loading"]'));
const isOrderAlert = e => visible(e) && (!!e.closest('.subway-order,.panel-tab,#J-order-payment,#not_complete,#not_travel') || /失败|异常|错误|繁忙|超时|冲突|无法|未登录/.test(text(e)));
const activePanels = [...document.querySelectorAll('.panel-tab .tab-bd > .tab-item')].filter(visible);
const hasTabBody = Boolean(document.querySelector('.panel-tab .tab-bd'));
const failure = Boolean(
  [...document.querySelectorAll('#chupiao_error,.panel-error,#paiduierror,.error-box,.order-error')].some(visible)
  || [...document.querySelectorAll('[role="alert"]')].some(isOrderAlert)
  || activePanels.some(panel => /哎呀[，,]出票失败了|排队失败|查询失败|加载失败/.test(text(panel)))
);
const isEmptyPlaceholder = root => {
  const emptyNodes = [...root.querySelectorAll(':scope > .order-empty')].filter(visible);
  return emptyNodes.length === 1
    && [...root.children].filter(visible).length === 1
    && !root.querySelector('.order-item-hd,.order-item-bd,.order-item-ft,table,button,input,select,[data-sequence],[data-sequenceno],.pay_order');
};
const isSeatAdjustNotice = root => !root.querySelector('.order-item-hd,.order-item-bd,.order-item-ft')
  && !!root.querySelector('.icon-plaint-fill')
  && /^因列车运行组织调整[，,]您的车次座位进行了如下调整[。.]不便之处[，,]请您谅解[！!]?$/.test(text(root));
const visibleCards = [...document.querySelectorAll('.order-item')].filter(root =>
  visible(root) && !isEmptyPlaceholder(root) && !(root.id === 'not_complete' && !root.children.length && !text(root)) && !isSeatAdjustNotice(root)
);
const pendingRoots = [...document.querySelectorAll('#not_complete')];
const pendingRoot = pendingRoots.length === 1 && visible(pendingRoots[0]) && (!hasTabBody || (activePanels.length === 1 && activePanels[0].contains(pendingRoots[0]))) ? pendingRoots[0] : null;
const travelRoots = [...document.querySelectorAll('#not_travel')];
const travelRoot = travelRoots.length === 1 && visible(travelRoots[0]) && (!hasTabBody || (activePanels.length === 1 && activePanels[0].contains(travelRoots[0]))) ? travelRoots[0] : null;
const unfinishedScoped = Boolean(pendingRoot) && visibleCards.every(card => card === pendingRoot || pendingRoot.contains(card));
const untraveledFiltered = Boolean(document.querySelector('#noTripName')?.value?.trim())
  || [...document.querySelectorAll('.order-filter a.active')].some(e => visible(e) && text(e) !== '全部');
const untraveledScoped = Boolean(travelRoot) && !untraveledFiltered && visibleCards.every(card => card !== travelRoot && travelRoot.contains(card));
const emptyPattern = /^(?:您没有(?:对应的订单内容|未出行订单)|(?:暂无|没有)未出行订单)(?:哦)?[～~。！]?(?:\s+您可以通过车票预订功能[，,]来制定出行计划[。！]?)?$/;
const empty = Boolean(
  !failure && travelRoot && untraveledScoped && visibleCards.length === 0
  && emptyPattern.test(text(travelRoot))
  && [...travelRoot.querySelectorAll('.no-data,.no-result,.order-empty,.tips-txt')].some(visible)
);
const pager = document.querySelector('#J-Trip');
const pagerVisible = visible(pager);
const totalPagesText = pagerVisible ? text(pager.querySelector('.page-all strong')) : '';
const totalPages = /^(?:0|[1-9]\d*)$/.test(totalPagesText) ? Number(totalPagesText) : null;
const activePageNodes = pagerVisible ? [...pager.querySelectorAll('.page-num .active')].filter(visible) : [];
const currentPageOk = activePageNodes.length <= 1 && (activePageNodes.length === 0 || text(activePageNodes[0]) === '1');
const pagerInvalid = pagerVisible && (totalPages === null || totalPages < 1 || !currentPageOk);
const hasNext = pagerVisible && [...pager.querySelectorAll('a.next')].some(e => visible(e) && !e.classList.contains('disabled') && e.getAttribute('aria-disabled') !== 'true');
const morePages = Boolean(
  pagerInvalid
  || hasNext
  || (totalPages !== null && totalPages > 1)
  || (pagerVisible && [...pager.querySelectorAll('a[data-page]')].some(e => visible(e) && Number(e.getAttribute('data-page')) > 1))
);
const transport = window.__railwatchOrderTransport?.installed ? {
  installed: true,
  unfinished: { ...window.__railwatchOrderTransport.unfinished },
  untraveled: { ...window.__railwatchOrderTransport.untraveled },
} : null;
return {
  empty,
  failure,
  morePages,
  unfinishedScoped,
  untraveledScoped,
  transport,
  active: [...document.querySelectorAll('.panel-tab .tab-hd-list li.active')].map(text),
  loading: [...document.querySelectorAll('.loading,.loading-box,#J-loading,.mask')].filter(isLoading).length,
};
"""


# login/conf is the same read used by the official header. Return only a
# digest to WebDriver. No name, username, cookie or response is persisted.
ACCOUNT_CONF_JS = r"""
const [pageCheck, allowFixture] = arguments;
const done = arguments[arguments.length - 1];
const prior = arguments.length === 4 ? arguments[2] : null;
const abort = new AbortController();
let finished = false;
const finish = value => {
  if (!finished) { finished = true; clearTimeout(timer); done(value); }
};
const timer = setTimeout(() => { abort.abort(); finish(null); }, 2800);
const identity = async raw => {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  const bytes = new TextEncoder().encode(raw.trim());
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
};
(async () => {
  if (allowFixture && location.protocol === 'file:') {
    const tags = document.querySelectorAll('[data-railwatch-fixture-user]');
    return tags.length === 1 ? identity(tags[0].dataset.railwatchFixtureUser) : null;
  }
  if (location.origin !== 'https://kyfw.12306.cn') return null;
  const current = window.getUserName;
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible';
  const headers = [...document.querySelectorAll('#J-header-logout a.txt-primary,#login_user')].filter(visible);
  if (headers.length > 1 || window.isLogin === 'N' || window.ajaxLogin_flag === false) return null;
  const header = headers[0];
  const readHeaderLabel = node => {
    const text = node?.innerText.trim();
    return node?.id === 'login_user' ? text.replace(/^您好[，,\s]*/, '').trim() : text;
  };
  const label = readHeaderLabel(header);
  if (headers.length && (!label || /^(?:请)?登录$/.test(label) ||
        (window.nameShow && String(window.nameShow).trim() !== label))) return null;
  // The modern header publishes both fields from the same successful conf
  // response. A display name alone (including the old header) is never an ID.
  if (pageCheck && headers.length === 1 && window.isLogin === 'Y' &&
      typeof current === 'string' && current.trim()) return identity(current);
  // Classic pages have no stable ID in the header. A recent verified
  // response may be reused only for this document, URL and visible #login_user header.
  const href = location.href;
  const stamp = pageCheck && prior !== null && label && !current && header?.id === 'login_user'
    ? await identity(JSON.stringify([performance.timeOrigin, href, header.id, label])) : null;
  const unchanged = () => href === location.href && (!header || (visible(header) && readHeaderLabel(header) === label)) &&
    window.getUserName === current && window.isLogin !== 'N' && window.ajaxLogin_flag !== false;
  if (stamp && stamp === prior && unchanged()) return {reuse:true};
  const response = await fetch('/otn/login/conf', {
    method:'POST', mode:'same-origin', credentials:'same-origin', redirect:'error',
    cache:'no-store', signal:abort.signal
  });
  if (!response.ok) return null;
  const {data} = await response.json();
  const officialName = typeof data?.name === 'string' ? data.name.trim() : '';
  if (data?.is_login !== 'Y' || typeof data.user_name !== 'string') return null;
  if ((current && current !== data.user_name) || (label && label !== officialName)) return null;
  const digest = await identity(data.user_name);
  const postConsistent = () => {
    if (href !== location.href || window.isLogin === 'N' || window.ajaxLogin_flag === false) return false;
    if (current && window.getUserName !== current) return false;
    if (window.getUserName && window.getUserName !== data.user_name) return false;
    if (window.nameShow && String(window.nameShow).trim() !== officialName) return false;
    if (header && (!visible(header) || readHeaderLabel(header) !== label)) return false;
    const nowHeaders = [...document.querySelectorAll('#J-header-logout a.txt-primary,#login_user')].filter(visible);
    if (nowHeaders.length > 1) return false;
    if (nowHeaders.length === 1 && readHeaderLabel(nowHeaders[0]) !== officialName) return false;
    return true;
  };
  if (!postConsistent()) return null;
  return stamp && unchanged() && !window.getUserName ? {digest, stamp} : digest;
})().then(finish, () => finish(null));
"""


def account_identity(driver, *, page_check=False, allow_fixture=False, cache=None):
    """Only dispatch checks can reuse a short-lived, task-local document proof."""
    try:
        args = [page_check, allow_fixture]
        if page_check and cache is not None:
            previous = cache.copy()
            cache.clear()
            if time.monotonic() >= previous.get("expires", 0):
                previous.clear()
            args.append(previous.get("stamp", ""))
        value = driver.execute_async_script(ACCOUNT_CONF_JS, *args)
        if page_check and cache is not None and isinstance(value, dict):
            if value.get("reuse") is True:
                if not previous:
                    return None
                cache.update(previous)  # Never slide the expiry on a cache hit.
                return previous["digest"]
            stamp, value = value.get("stamp"), value.get("digest")
            if not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) for item in (stamp, value)):
                return None
            cache.update(stamp=stamp, digest=value, expires=time.monotonic() + 2.0)
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None
    except Exception as exc:
        if is_session_lost(exc):
            raise
        return None


def trip_conflicts(orders, config, dates, known_routes=()):
    """Trips among ``orders`` that the task would buy again, without passenger or order identity.

    ``orders`` are OrderPage snapshot records; ``dates`` the task's travel dates;
    ``known_routes`` maps (query origin, destination, date) to observed station pairs.
    """
    passengers = set(parse_passenger_names(config.get("passengers", "")))
    trains = parse_codes(config.get("train_code", ""), upper=True)
    configured = (str(config.get("from_station_cn", "")).strip(), str(config.get("to_station_cn", "")).strip())
    dates = set(dates)
    # Legacy station pairs alone cannot establish which query produced them.
    scoped = known_routes if isinstance(known_routes, dict) else {}
    found = []
    for record in orders or []:
        if not isinstance(record, dict) or not record.get("order_id") or record.get("kind") != "regular":
            continue
        # Tickets of one order in different states cannot be told apart per passenger.
        if record.get("state_conflict") or not (record.get("payment") or ACTIVE_STATE.search(str(record.get("state", "")))):
            continue
        if not passengers & set(record.get("passengers", [])):
            continue
        text = str(record.get("text", ""))
        # The booking date sits in the card header, which the snapshot keeps out of the text.
        travel = {normalized_date(match[0]) for match in re.finditer(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}", text)}
        if len(travel) != 1 or not travel <= dates:
            continue
        day = next(iter(travel))
        pairs = scoped.get((*configured, day), ())
        routes = [pair for pair in (configured, *pairs) if len(pair) == 2 and all(pair)]
        codes = {str(code).upper() for code in record.get("train_codes", [])}
        # A bare number in the card body may be a fare or a year.
        numbered = re.findall(r"(?<![0-9A-Za-z])(\d{4,5})\s*次", text)
        train = next((code for code in trains if code in codes or
                      (code in numbered if code.isdigit() else train_token(text, code))), "")
        route = next((route for route in routes if stations_in_order(text, *route)), None)
        if not train and route is None:
            continue
        trip = {"train": train or (next(iter(codes)) if len(codes) == 1 else ""), "date": day,
                "from_station": route[0] if route else "", "to_station": route[1] if route else ""}
        if trip not in found:
            found.append(trip)
    return found


def describe_trip(trip):
    route = f"{trip['from_station']} → {trip['to_station']}" if trip.get("from_station") else ""
    return " ".join(part for part in (trip.get("train", ""), trip.get("date", ""), route) if part)


def read_existing_orders(page, *, url=ORDER_URL, budget=10.0, settle=3.0, timing=None):
    """Return all identified records seen, or None if nothing could be read.

    Sample the unfinished tab on arrival, then spend the remaining budget on
    the untraveled list. Preserve positive evidence from either tab even when
    the other is unreadable. timing records an incomplete check and its cause.
    """
    driver = page.driver
    timing = {} if timing is None else timing
    started = time.monotonic()
    deadline = started + budget

    def spent(since):
        return round((time.monotonic() - since) * 1000)

    def unreadable(reason):
        timing["reason"] = reason
        return None

    def is_record_partial(item):
        passengers = item.get("passengers")
        return bool(
            not item.get("order_id")
            or item.get("state_conflict")
            or not isinstance(passengers, list) or not passengers
            or any(not isinstance(name, str) or not name.strip() for name in passengers)
            or not item.get("text") or not item.get("state")
            or item.get("kind") != "regular"
            or not (item.get("payment") or ACTIVE_STATE.search(item["state"])
                    or re.search("已取消|已退票|已过期|支付超时", item["state"]))
            or len(set(re.findall(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}", item["text"]))) != 1
        )

    def ids_fnv1a(order_ids):
        joined = "\n".join(sorted(order_ids))
        h = 0x811C9DC5
        for ch in joined:
            h ^= ord(ch)
            h = (h * 0x01000193) & 0xFFFFFFFF
        return h

    def identified(snap):
        records = snap.get("orders", [])
        identified_records = [record for record in records if record.get("order_id")]
        unique_ids = {record["order_id"] for record in identified_records}
        unidentified = len(identified_records) != len(records) or len(unique_ids) != len(identified_records)
        partial = bool(
            unidentified
            or any(is_record_partial(item) for item in records)
            or snap.get("verification") or snap.get("dialogs") or snap.get("processing")
        )
        return identified_records, partial, unidentified

    formal_check = hasattr(page, "expected_account")
    retained_unfinished = []
    unfinished_by_id = {}
    unfinished_inconsistent = False
    unfinished_saw_partial = False
    retained_untraveled = []
    transport_required = False

    def record_signature(order):
        return (
            order.get("order_id"),
            order.get("kind"),
            tuple(sorted(str(p) for p in (order.get("passengers") or ()))),
            tuple(sorted(str(c) for c in (order.get("train_codes") or ()))),
            bool(order.get("payment")),
            order.get("state"),
            order.get("text"),
        )

    def retain_into(target_list, by_id, records):
        changed = False
        for order in records:
            oid = order["order_id"]
            sig = record_signature(order)
            sigs = by_id.get(oid)
            if sigs is None:
                by_id[oid] = {sig}
                target_list.append(order)
            elif sig not in sigs:
                changed = True
                sigs.add(sig)
                target_list.append(order)
        return changed

    def retain_unfinished(records):
        nonlocal unfinished_inconsistent
        if retain_into(retained_unfinished, unfinished_by_id, records):
            unfinished_inconsistent = True

    def transport_bucket(state, key):
        transport = state.get("transport") if isinstance(state, dict) else None
        if not isinstance(transport, dict) or transport.get("installed") is not True:
            return {"missing": True} if transport_required else None
        bucket = transport.get(key)
        return bucket if isinstance(bucket, dict) else {"missing": True}

    def bucket_matches_records(tr, records, *, require_scoped=False):
        if tr is None:
            return True
        if tr.get("missing") or tr.get("ok") is not True or tr.get("failed") or tr.get("inFlight", 0) > 0:
            return False
        if isinstance(tr.get("requests"), int) and tr.get("requests") != 1:
            return False
        if require_scoped and tr.get("scoped") is False:
            return False
        unique_ids = {record["order_id"] for record in records}
        if len(unique_ids) != len(records):
            return False
        count = tr.get("count")
        if isinstance(count, int) and len(records) != count:
            return False
        expected_hash = tr.get("idHash")
        if isinstance(expected_hash, int) and ids_fnv1a(unique_ids) != expected_hash:
            return False
        return True

    def open_untraveled():
        """The untraveled tab control, waiting briefly for the unfinished tab to settle."""
        nonlocal unfinished_saw_partial
        until = min(deadline, time.monotonic() + settle)
        # Keep room for untraveled's full settle window plus account check and tab click.
        reserve = 0.5 if budget >= settle + 1.0 else 0.0
        budget_cap = deadline - settle - reserve
        unfinished_until = min(until, budget_cap)
        unfinished_fade_until = min(unfinished_until + 1.5, budget_cap)
        while not page.stop():
            snap = page.snapshot()
            if not snap:
                return unreadable("not_official_page")  # Login redirect or error page.
            state = driver.execute_script(TAB_STATE_JS)
            active = isinstance(state, dict) and state.get("active") == [UNFINISHED_TAB]
            loading = isinstance(state, dict) and bool(state.get("loading"))
            scoped_dom = not formal_check or (isinstance(state, dict) and state.get("unfinishedScoped") is not False)
            tr = transport_bucket(state, "unfinished")
            tr_missing = bool(tr and tr.get("missing"))
            tr_in_flight = bool(tr and tr.get("inFlight", 0) > 0)
            tr_failed = bool(tr and (tr.get("failed") or (isinstance(tr.get("requests"), int) and tr.get("requests") > 1)) and not tr_in_flight)
            tr_cache = bool(tr and tr.get("cache") and not tr_in_flight)
            records, partial, unidentified = identified(snap) if active else ([], False, False)
            if active:
                if unidentified or any(is_record_partial(item) for item in snap.get("orders", [])):
                    unfinished_saw_partial = True
                retain_unfinished(records)
            tab = page._recovery_tab(UNTRAVELED_TAB, url)
            if tab is not None:
                has_failure = bool(
                    snap.get("queueFailed") or snap.get("processing") or snap.get("dialogs")
                    or snap.get("verification") or (isinstance(state, dict) and state.get("failure"))
                )
                current_ids = {record["order_id"] for record in records}
                cross_poll_mismatch = unfinished_inconsistent or unfinished_saw_partial or current_ids != set(unfinished_by_id)
                tr_ok = bucket_matches_records(tr, records)
                tr_empty_ok = tr is None or (bucket_matches_records(tr, []) and tr.get("empty") is True)
                settled_records = (
                    active and scoped_dom and not loading and not tr_in_flight and not has_failure
                    and not partial and not cross_poll_mismatch and bool(records) and tr_ok
                )
                settled_empty = (
                    active and scoped_dom and not loading and not tr_in_flight and not has_failure
                    and not partial and not cross_poll_mismatch and not retained_unfinished
                    and not snap.get("orders") and bool(snap.get("pendingEmpty")) and tr_empty_ok
                )
                settled_failure = active and not loading and not tr_in_flight and (
                    has_failure or tr_failed or tr_missing or tr_cache or not scoped_dom
                    or unfinished_inconsistent or unfinished_saw_partial
                    or (bool(records) and current_ids != set(unfinished_by_id))
                    or (partial and bool(snap.get("orders")))
                )
                if settled_failure:
                    is_partial = (unfinished_inconsistent or current_ids != set(unfinished_by_id)) and not has_failure and not tr_failed and not tr_missing and scoped_dom
                    timing["reason"] = "partial" if is_partial else "unfinished_unreadable"
                    return tab
                if settled_records or settled_empty:
                    return tab
                now = time.monotonic()
                if now >= unfinished_until and now < unfinished_fade_until and active and (
                    (loading and (bool(records) or bool(snap.get("pendingEmpty")) or (tr is not None and tr.get("ok") is True)))
                    or (tr is not None and tr.get("ok") is True and not tr_in_flight)
                ):
                    unfinished_until = unfinished_fade_until
                if now >= unfinished_until:
                    timing["reason"] = "unfinished_unreadable"
                    return tab
                left = unfinished_until - now
            else:
                left = until - time.monotonic()
                if left <= 0:
                    return unreadable("budget" if until >= deadline else "tab_control_missing")
            page.wait(min(page.poll_interval, left))
        raise TaskCancelled()

    def untraveled_records():
        base_until = time.monotonic() + settle
        # A wait cut short by the overall budget has not shown the list to be empty.
        full = base_until <= deadline
        until = min(base_until, deadline)
        fade_grace_until = min(deadline, base_until + 1.5)
        grace_active = False
        confirm_extended = False
        seen = None
        retained_by_id = {}
        inconsistent = False
        saw_partial = False

        def retain(records):
            nonlocal inconsistent
            if retain_into(retained_untraveled, retained_by_id, records):
                inconsistent = True

        while not page.stop():
            snap = page.snapshot()
            if not snap:
                return unreadable("not_official_page")
            state = driver.execute_script(TAB_STATE_JS)
            active = isinstance(state, dict) and state.get("active") == [UNTRAVELED_TAB]
            loading = isinstance(state, dict) and bool(state.get("loading"))
            scoped_dom = not formal_check or (isinstance(state, dict) and state.get("untraveledScoped") is not False)
            tr = transport_bucket(state, "untraveled")
            tr_missing = bool(tr and tr.get("missing"))
            tr_in_flight = bool(tr and tr.get("inFlight", 0) > 0)
            tr_failed = bool(tr and (tr.get("failed") or (isinstance(tr.get("requests"), int) and tr.get("requests") > 1) or tr.get("scoped") is False) and not tr_in_flight)
            records, partial, unidentified = identified(snap) if active else ([], False, False)
            if active:
                if unidentified or any(is_record_partial(item) for item in snap.get("orders", [])):
                    saw_partial = True
                retain(records)
            has_failure = bool(
                snap.get("queueFailed") or snap.get("processing") or snap.get("dialogs")
                or snap.get("verification") or (isinstance(state, dict) and state.get("failure"))
            )
            current_ids = {record["order_id"] for record in records}
            cross_poll_mismatch = inconsistent or saw_partial or current_ids != set(retained_by_id)
            tr_ok = bucket_matches_records(tr, records, require_scoped=True)
            tr_total = tr.get("total") if (tr and not tr_missing and isinstance(tr.get("total"), int)) else None
            more_pages = bool(
                (isinstance(state, dict) and state.get("morePages") is True)
                or (bool(records) and tr is not None and not tr_missing and tr.get("ok") is True and tr_total is None)
                or (tr_total is not None and tr_total > len(current_ids))
            )
            clean_records = (
                active and scoped_dom and not loading and not tr_in_flight and not partial
                and not has_failure and not cross_poll_mismatch and bool(records)
                and tr_ok and not tr_failed and not tr_missing and not more_pages
            )
            # Cards may be added one after another: accept a list once two clean reads agree.
            if clean_records and seen == records:
                return retained_untraveled
            prev_seen = seen
            seen = records if clean_records else None
            now = time.monotonic()
            if now >= base_until and (grace_active or (now < fade_grace_until and active and (
                (loading and (bool(records) or bool(isinstance(state, dict) and state.get("empty"))
                              or (tr is not None and tr.get("requests", 0) > 0)))
                or tr_in_flight
            ))):
                if now < fade_grace_until and active and (loading or tr_in_flight):
                    grace_active = True
                    until = fade_grace_until
                else:
                    until = now
            if clean_records and prev_seen is None and not confirm_extended and now >= until and now < fade_grace_until:
                confirm_extended = True
                until = min(fade_grace_until, now + page.poll_interval)
            left = until - now
            if left <= 0:
                if retained_untraveled:
                    if not timing.get("reason"):
                        if tr_failed or tr_missing or not tr_ok or not scoped_dom:
                            timing["reason"] = "untraveled_unreadable" if (tr_failed or tr_missing or not scoped_dom or (tr is not None and tr.get("ok") is not True)) else "partial"
                        elif more_pages:
                            timing["reason"] = "pagination_unreadable"
                        else:
                            timing["reason"] = "partial"
                    return retained_untraveled
                if not active:
                    return unreadable("tab_not_active")
                if loading or tr_in_flight:
                    return unreadable("loading")
                if not full:
                    return unreadable("budget")
                if tr_failed or tr_missing or not scoped_dom:
                    return unreadable("untraveled_unreadable")
                if has_failure or partial or cross_poll_mismatch or snap.get("orders"):
                    timing["reason"] = "partial"
                    return []
                if more_pages:
                    return unreadable("pagination_unreadable")
                tr_empty_ok = tr is None or (bucket_matches_records(tr, [], require_scoped=True) and tr.get("empty") is True)
                if not tr_empty_ok:
                    return unreadable("untraveled_unreadable")
                if formal_check and not (isinstance(state, dict) and state.get("empty") is True):
                    return unreadable("untraveled_unreadable")
                return []
            page.wait(min(page.poll_interval, left))
        raise TaskCancelled()

    with driver_call_section(driver):
        if page.stop():
            raise TaskCancelled()
        original = driver.current_window_handle
        page_timeout = driver.timeouts.page_load
        temporary = None
        observer_id = None
        timeout_changed = False
        primary_error = None
        try:
            # Capture our handle before cancellation can unwind the operation.
            with browser_tab_lifecycle(driver):
                temporary = driver.execute("newWindow", {"type": "tab"})["value"]["handle"]
                driver.execute("switchToWindow", {"handle": temporary})
            if page.stop():
                raise TaskCancelled()
            if formal_check and url.startswith(("http://", "https://")):
                exempt_transport = (
                    getattr(page, "_allow_unverified_transport", False) is True
                    or getattr(driver, "_allow_unverified_transport", False) is True
                )
                try:
                    cdp = getattr(driver, "execute_cdp_cmd", None)
                    res = cdp(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": ORDER_TRANSPORT_OBSERVER_JS},
                    ) if callable(cdp) else None
                    if isinstance(res, dict) and isinstance(res.get("identifier"), str) and res["identifier"]:
                        observer_id = res["identifier"]
                        transport_required = True
                    elif not exempt_transport:
                        return unreadable("transport_unavailable")
                except Exception as exc:
                    if is_session_lost(exc):
                        raise
                    if not exempt_transport:
                        return unreadable("transport_unavailable")
            # The command may change the timeout before its reply is interrupted.
            timeout_changed = True
            driver.set_page_load_timeout(budget)
            try:
                driver.get(url)
            finally:
                timing["navigation_ms"] = spent(started)
            opened = time.monotonic()
            try:
                tab = open_untraveled()
                timing["tabs_ms"] = spent(opened)
                if tab is None:
                    return retained_unfinished or None
                if formal_check and account_identity(driver, page_check=True) != page.expected_account:
                    return unreadable("account_changed")
                try:
                    tab.click()
                except ElementClickInterceptedException:
                    timing["reason"] = "loading"
                    return retained_unfinished or None
                clicked = time.monotonic()
                untraveled = untraveled_records()
                timing["untraveled_ms"] = spent(clicked)
            except TaskCancelled:
                raise
            except Exception as exc:
                collected = retained_unfinished + retained_untraveled
                if not collected or is_session_lost(exc):
                    raise
                timing["reason"] = type(exc).__name__
                return collected
            if untraveled is None:
                return (retained_unfinished + retained_untraveled) or None
            if formal_check:
                if time.monotonic() > deadline:
                    if not timing.get("reason"):
                        timing["reason"] = "budget"
                elif account_identity(driver, page_check=True) != page.expected_account:
                    timing["reason"] = "account_changed"
                elif time.monotonic() > deadline:
                    if not timing.get("reason"):
                        timing["reason"] = "budget"
                if not timing.get("reason"):
                    timing["complete"] = True
            return retained_unfinished + untraveled
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            try:
                if observer_id is not None and temporary is not None and temporary != original:
                    with browser_tab_lifecycle(driver):
                        if temporary in driver.window_handles:
                            driver.execute("switchToWindow", {"handle": temporary})
                            driver.execute_cdp_cmd(
                                "Page.removeScriptToEvaluateOnNewDocument",
                                {"identifier": observer_id},
                            )
            except Exception:
                pass
            finally:
                restore_browser_tab(driver, original, temporary,
                                    page_load_timeout=page_timeout if timeout_changed else None,
                                    primary_error=primary_error)
