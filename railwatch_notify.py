"""Pluggable outbound notification channels for ticket hits and human-action alerts."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import ContextVar
from email.mime.text import MIMEText
from typing import Callable, Dict, Mapping, Optional

from railwatch_config_contract import (NOTIFICATION_CHANNELS, NOTIFICATION_CHANNEL_TABLE, NOTIFICATION_FIELDS,
                                       NOTIFICATION_REQUIRED_FIELDS, NOTIFICATION_SECRET_FIELDS,
                                       https_url, merge_notification_settings, ntfy_endpoint)

CHANNELS = NOTIFICATION_CHANNELS
CHANNEL_CAPACITY = 4  # One active send and at most three waiting, per channel.
# Events that must reach the phone even when it is silenced; the rest are ordinary updates.
URGENT_EVENTS = frozenset({"hit", "verification", "payment"})


_authorized = ContextVar("notification_authorized", default=lambda: True)


def _check_authorization():
  if not _authorized.get()():
    raise PermissionError("通知配置已变更。")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
  def redirect_request(self, *_args, **_kwargs):
    return None  # A push endpoint never redirects; do not carry a key or token elsewhere.


_PUSH_OPENER = urllib.request.build_opener(_RefuseRedirect)


def _open_push_request(request: urllib.request.Request):
  if not https_url(request.full_url):
    raise ValueError("通知接口必须使用 HTTPS。")
  try:
    _check_authorization()
    return _PUSH_OPENER.open(request, timeout=8)
  except urllib.error.HTTPError as exc:
    exc.close()
    raise


def _json_post_request(url: str, payload: dict, headers: Optional[Mapping[str, str]] = None) -> urllib.request.Request:
  return urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                headers={"Content-Type": "application/json", **(headers or {})}, method="POST")


def _post_json(url: str, payload: dict, headers: Optional[Mapping[str, str]] = None) -> dict:
  with _open_push_request(_json_post_request(url, payload, headers)) as response:
    body = json.loads(response.read().decode("utf-8", errors="ignore") or "{}")
  return body if isinstance(body, dict) else {}


def _post_json_status(url: str, payload: dict, headers: Optional[Mapping[str, str]] = None) -> int:
  # Custom receivers may return an empty body or any content type.
  with _open_push_request(_json_post_request(url, payload, headers)) as response:
    return response.status


class NotificationService:
  def __init__(
    self,
    settings: Optional[Mapping[str, object]] = None,
    log_callback: Optional[Callable[[str], None]] = None,
    *,
    credentials=None,
    claim=None,
  ):
    self.settings = merge_notification_settings(settings)
    self._log = log_callback or (lambda _message: None)
    self._credentials = credentials
    self._claim = claim
    self._generation = 0
    self._pauses = set()
    self._closed = False
    self._lock = threading.RLock()
    self._executors = {channel: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"notify-{channel}")
                       for channel in CHANNELS}
    self._capacity = {channel: threading.BoundedSemaphore(CHANNEL_CAPACITY) for channel in CHANNELS}
    self._seen = {}
    self._pending = {}
    self._status: dict[str, dict] = {}
    self._status_sequence = {channel: 0 for channel in CHANNELS}

  def log(self, message):
    if _authorized.get()():
      self._log(message)

  @property
  def generation(self):
    with self._lock:
      return self._generation

  def pause(self, reason="shutdown"):
    """Invalidate both queued jobs and late reads/replies, without waiting for I/O."""
    with self._lock:
      self._pauses.add(reason)
      self._generation += 1
      for future in list(self._pending.values()):
        future.cancel()
      for channel, result in self._status.items():
        if result["status"] == "queued":
          self._status[channel] = {"status": "cancelled", "sent_at": None}

  def resume(self, reason="shutdown"):
    with self._lock:
      self._pauses.discard(reason)

  def close(self) -> None:
    with self._lock:
      self._closed = True
      self.pause()
    for executor in self._executors.values():
      executor.shutdown(wait=False, cancel_futures=True)

  def update_settings(self, settings: Optional[Mapping[str, object]] = None) -> None:
    with self._lock:
      self.pause("update")
      self.settings = merge_notification_settings(settings)
      self._status = {}
      self.resume("update")

  def status(self) -> Dict[str, dict]:
    with self._lock:
      return {key: dict(value) for key, value in self._status.items()}

  def _channel_state(self, channel, event_type):
    settings = self.settings
    if not settings.get(f"{channel}_enabled") or (
        event_type is not None and channel not in settings["event_channels"].get(event_type, [])):
      return "disabled"
    required = NOTIFICATION_REQUIRED_FIELDS[channel]
    configured = all(settings.get(k) or (k in NOTIFICATION_SECRET_FIELDS and settings.get(k + "_configured"))
                     for k in required)
    return "ready" if configured else "not_configured"

  def _deliver(self, channel, title, message, event_type, event_key, generation, sequence, urgent):
    def authorized():
      with self._lock:
        return (generation == self._generation and not self._pauses and not self._closed
                and self._channel_state(channel, event_type) == "ready")

    cancelled = {"status": "cancelled", "sent_at": None}
    with self._lock:
      if not authorized():
        return cancelled
      # Never hand a sender credentials belonging to another destination.
      fields = NOTIFICATION_CHANNEL_TABLE["channels"][channel]["fields"]
      settings = {field: self.settings[field] for field in fields}
      needed = [k for k in fields if k in NOTIFICATION_SECRET_FIELDS and self.settings.get(k + "_configured")]
    token = _authorized.set(authorized)
    status, sent_at = "not_sent", None
    try:
      # A durable claim records the single authorized attempt, never a delivery receipt.
      # Even a crash before Main receives the alert must not prompt or resend on replay.
      if self._claim and event_type and not self._claim(channel, event_type, event_key):
        status = "duplicate"
      else:
        if needed and authorized():
          settings.update(self._credentials(needed, authorized))
        if not authorized():
          return cancelled
        if any(not settings.get(field) for field in needed):
          status = "not_configured"
        else:
          sent_at = time.time()
          ok = getattr(self, f"_send_{channel}")(title, message, settings, urgent)
          status = "unknown" if ok is None else "success" if ok else "failed"
    except Exception as exc:
      if sent_at is not None:
        status = "unknown"
      elif isinstance(exc, PermissionError):
        status = "denied"
      self.log(f"{channel} 通知未确认送达，请检查授权、渠道配置与网络。")
    finally:
      settings.clear()
      _authorized.reset(token)
    with self._lock:
      if not authorized():
        return cancelled
      result = {"status": status, "sent_at": sent_at}
      if self._status_sequence[channel] == sequence:
        self._status[channel] = result
      return result

  def _submit(self, channel, title, message, event_type, event_key, urgent):
    # Called under one lock across the fan-out, so all jobs belong to one configuration.
    state = self._channel_state(channel, event_type)
    key = (channel, event_type, hashlib.sha256(event_key.encode()).digest())
    if self._pauses or self._closed:
      return {"status": "cancelled", "sent_at": None}, None
    if state == "ready" and (key in self._seen or key in self._pending):
      return {"status": "duplicate", "sent_at": None}, None
    sequence = self._status_sequence[channel] + 1
    self._status_sequence[channel] = sequence
    future = None
    if state == "ready":
      if not self._capacity[channel].acquire(blocking=False):
        state = "queue_full"
      else:
        try:
          future = self._executors[channel].submit(self._deliver, channel, title, message, event_type,
                                                   event_key, self._generation, sequence, urgent)
        except RuntimeError:
          self._capacity[channel].release()
          state = "failed"
        else:
          state = "queued"
          self._pending[key] = future
          # A rejected admission is retryable. An accepted send may have reached the recipient.
          if event_type is not None or event_key:
            self._seen[key] = None
            # Order transitions also have durable claims. Bound the in-process cache
            # of hashed event IDs and test request IDs for long monitoring sessions.
            if len(self._seen) > 4096:
              self._seen.pop(next(iter(self._seen)))

          def completed(_future):
            with self._lock:
              self._pending.pop(key, None)
              self._capacity[channel].release()
          future.add_done_callback(completed)
    result = {"status": state, "sent_at": None}
    if state == "queue_full" and self._status.get(channel, {}).get("status") != "queue_full":
      self.log(f"{channel} 通知队列已满，本次未入队，可在容量恢复后重试。")
    self._status[channel] = result
    return result, future

  def enqueue(self, title: str, message: str, *, event_type: str, event_key: str) -> Dict[str, dict]:
    with self._lock:
      return {channel: self._submit(channel, title, message, event_type, event_key, event_type in URGENT_EVENTS)[0]
              for channel in CHANNELS}

  def test_notification(self, request_id="", *, generation=None) -> Dict[str, dict]:
    """Explicit tests use fixed content and their own IDs, independent of event filters."""
    with self._lock:
      if generation is not None and generation != self._generation:
        return {channel: {"status": "cancelled", "sent_at": None} for channel in CHANNELS}
      generation = self._generation
      jobs = {channel: self._submit(channel, "RailWatch 测试通知", "这是一条不包含行程或乘客信息的测试通知。",
                                    None, request_id, True) for channel in CHANNELS}
    wait([future for _, future in jobs.values() if future], timeout=12)
    with self._lock:
      if generation != self._generation:
        return {channel: {"status": "cancelled", "sent_at": None} for channel in CHANNELS}
      return {channel: future.result() if future and future.done() else result
              for channel, (result, future) in jobs.items()}

  def _send_server_chan(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    key = str(settings.get("server_chan_key") or "").strip()
    if not key:
      return False
    payload = urllib.parse.urlencode({"text": title, "desp": message}).encode("utf-8")
    url = f"https://sctapi.ftqq.com/{urllib.parse.quote(key, safe='')}.send"
    try:
      request = urllib.request.Request(url, data=payload, method="POST")
      with _open_push_request(request) as response:
        body = json.loads(response.read().decode("utf-8", errors="ignore") or "{}")
      ok = body.get("code") in (0, "0")
      if ok:
        self.log("Server酱通知已发送。")
      else:
        self.log("Server酱通知失败，请检查渠道配置。")
      return bool(ok)
    except (OSError, ValueError):
      self.log("Server酱通知异常，请检查网络或渠道配置。")
      return None

  def _send_wecom_webhook(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    url = https_url(settings.get("wecom_webhook_url"))
    if not url:
      return False
    payload = {
      "msgtype": "text",
      "text": {"content": f"{title}\n{message}"},
    }
    try:
      body = _post_json(url, payload)
      ok = body.get("errcode") == 0
      if ok:
        self.log("企业微信 webhook 通知已发送。")
      else:
        self.log("企业微信 webhook 通知失败，请检查渠道配置。")
      return bool(ok)
    except (OSError, ValueError):
      self.log("企业微信 webhook 通知异常，请检查网络或渠道配置。")
      return None

  def _send_email(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    host = str(settings.get("email_smtp_host", "")).strip()
    user = str(settings.get("email_user", "")).strip()
    password = str(settings.get("email_password", "")).strip()
    recipient = str(settings.get("email_to", "")).strip()
    port = int(settings.get("email_smtp_port") or 465)
    if not host or not user or not password or not recipient:
      return False
    mime = MIMEText(message, "plain", "utf-8")
    mime["Subject"] = title
    mime["From"] = user
    mime["To"] = recipient
    try:
      context = ssl.create_default_context()
      if port == 587:
        _check_authorization()
        connection = smtplib.SMTP(host, port, timeout=10)
      else:
        _check_authorization()
        connection = smtplib.SMTP_SSL(host, port, context=context, timeout=10)
      with connection as smtp:
        if port == 587:
          smtp.ehlo()
          smtp.starttls(context=context)
          smtp.ehlo()
        _check_authorization()
        smtp.login(user, password)
        _check_authorization()
        smtp.sendmail(user, [recipient], mime.as_string())
      self.log("邮件通知已发送。")
      return True
    except (smtplib.SMTPException, OSError):
      self.log("邮件通知异常，请检查 SMTP 配置与网络。")
      return None

  def _send_bark(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    key = str(settings.get("bark_key", "")).strip()
    server = https_url(settings.get("bark_server") or NOTIFICATION_FIELDS["bark_server"]["default"])
    if not key or not server:
      return False
    payload = {"device_key": key, "title": title, "body": message, "group": "RailWatch", "level": "active"}
    if urgent:
      # timeSensitive breaks through Focus; critical also rings on silent and needs the user's opt-in.
      payload["level"] = "critical" if settings.get("bark_critical") else "timeSensitive"
      if settings.get("bark_call"):
        payload["call"] = "1"
    try:
      ok = _post_json(f"{server.rstrip('/')}/push", payload).get("code") == 200
      self.log("Bark 通知已发送。" if ok else "Bark 通知失败，请检查渠道配置。")
      return ok
    except (urllib.error.URLError, OSError, ValueError):
      self.log("Bark 通知异常，请检查网络或渠道配置。")
      return None

  def _send_ntfy(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    endpoint = ntfy_endpoint(settings.get("ntfy_topic_url"))
    token = str(settings.get("ntfy_token", "")).strip()
    if endpoint is None:
      self.log("ntfy 主题地址格式无效，请检查渠道配置。")
      return False
    # JSON goes to the server root with the topic in the body.
    root, topic = endpoint
    payload = {"topic": topic, "title": title, "message": message, "priority": 5 if urgent else 3}
    try:
      body = _post_json(f"{root}/", payload, {"Authorization": f"Bearer {token}"} if token else None)
      ok = bool(body.get("id"))
      self.log("ntfy 通知已发送。" if ok else "ntfy 通知失败，请检查渠道配置。")
      return ok
    except (urllib.error.URLError, OSError, ValueError):
      self.log("ntfy 通知异常，请检查网络或渠道配置。")
      return None

  def _send_dingtalk(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    url = https_url(settings.get("dingtalk_webhook_url"))
    if not url:
      return False
    secret = str(settings.get("dingtalk_secret") or "").strip()
    if secret:
      timestamp = str(int(time.time() * 1000))
      signed = hmac.digest(secret.encode("utf-8"), f"{timestamp}\n{secret}".encode("utf-8"), "sha256")
      parts = urllib.parse.urlsplit(url)
      query = [(key, value) for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
               if key not in ("timestamp", "sign")]
      query.extend([("timestamp", timestamp), ("sign", base64.b64encode(signed).decode("ascii"))])
      url = parts._replace(query=urllib.parse.urlencode(query)).geturl()
    payload = {"msgtype": "text", "text": {"content": f"{title}\n{message}"}}
    try:
      ok = _post_json(url, payload).get("errcode") == 0
      self.log("钉钉通知已发送。" if ok else "钉钉通知失败，请检查渠道配置。")
      return ok
    except (OSError, ValueError):
      self.log("钉钉通知异常，请检查网络或渠道配置。")
      return None

  def _send_feishu(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    url = https_url(settings.get("feishu_webhook_url"))
    if not url:
      return False
    payload = {"msg_type": "text", "content": {"text": f"{title}\n{message}"}}
    secret = str(settings.get("feishu_secret") or "").strip()
    if secret:
      timestamp = str(int(time.time()))
      # Feishu uses the timestamp and secret as the HMAC key and an empty message.
      signed = hmac.digest(f"{timestamp}\n{secret}".encode("utf-8"), b"", "sha256")
      payload.update(timestamp=timestamp, sign=base64.b64encode(signed).decode("ascii"))
    try:
      body = _post_json(url, payload)
      ok = body.get("code", body.get("StatusCode")) == 0
      self.log("飞书通知已发送。" if ok else "飞书通知失败，请检查渠道配置。")
      return ok
    except (OSError, ValueError):
      self.log("飞书通知异常，请检查网络或渠道配置。")
      return None

  def _send_pushplus(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    token = str(settings.get("pushplus_token") or "").strip()
    if not token:
      return False
    channel = str(settings.get("pushplus_channel") or "").strip() or NOTIFICATION_FIELDS["pushplus_channel"]["default"]
    payload = {"token": token, "title": title, "content": message, "channel": channel, "template": "txt"}
    try:
      ok = _post_json("https://www.pushplus.plus/send", payload).get("code") == 200
      self.log("PushPlus 已受理通知。" if ok else "PushPlus 通知失败，请检查渠道配置。")
      return ok
    except (OSError, ValueError):
      self.log("PushPlus 通知异常，请检查网络或渠道配置。")
      return None

  def _send_custom_webhook(self, title: str, message: str, settings: dict, urgent: bool = False) -> Optional[bool]:
    url = https_url(settings.get("custom_webhook_url"))
    if not url:
      return False
    token = str(settings.get("custom_webhook_token") or "").strip()
    payload = {"source": "RailWatch", "title": title, "message": message, "urgent": urgent, "sent_at": time.time()}
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
      ok = 200 <= _post_json_status(url, payload, headers) < 300
      self.log("自定义 Webhook 通知已发送。" if ok else "自定义 Webhook 通知失败，请检查渠道配置。")
      return ok
    except (OSError, ValueError):
      self.log("自定义 Webhook 通知异常，请检查网络或渠道配置。")
      return None


# Every channel in the shared table needs exactly one ``_send_<channel>`` sender.
_SENDERS = {name[len("_send_"):] for name in vars(NotificationService) if name.startswith("_send_")}
if _SENDERS != set(CHANNELS):
  raise RuntimeError(f"通知渠道表与发送函数不一致：{sorted(_SENDERS ^ set(CHANNELS))}")
