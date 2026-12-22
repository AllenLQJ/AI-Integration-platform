"""Muse adapter: talks to the Muse Gadget Link bridge HTTP API.

Uses official Muse Gadget Link SDK sessions managed by a single token-rotating
bridge (register_device=False; zero local shell exposure).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from .muse_wait import HumanWait, find_intervention
from ..models import HubError, redact


class Muse:
    capabilities = ['delegate', 'continue']
    remote_cancel = False
    cancel_scope = 'remote_session'
    supports_user_resume = True
    default_isolation = 'worktree'
    supported_isolation = ('worktree',)

    def __init__(self, bridge_url, token_file=None, token=None, session_id=None, poll_interval=1.0):
        if not isinstance(bridge_url, str) or not bridge_url.strip().startswith(('http://', 'https://')):
            raise HubError('INVALID_CONFIG', 'Muse bridge_url 必须为 http:// 或 https:// 地址')
        if token_file is not None and (not isinstance(token_file, str) or not token_file.strip()):
            raise HubError('INVALID_CONFIG', 'Muse token_file 必须为非空路径字符串')
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            raise HubError('INVALID_CONFIG', 'Muse 固定 session_id 需要非空字符串')
        if not token_file and not token:
            raise HubError('INVALID_CONFIG', 'Muse 需要配置 token_file 或 token')
        self.bridge_url = bridge_url.rstrip('/')
        self.token_file = token_file
        self._inline_token = token
        self.session_id = session_id
        self.poll_interval = max(0.05, float(poll_interval))
        # Bypass any ambient HTTP(S)_PROXY for direct loopback/private-network bridge calls.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _bearer_token(self):
        if self._inline_token:
            return self._inline_token.strip()
        path = Path(self.token_file).expanduser()
        try:
            value = path.read_text(encoding='utf-8').strip()
        except OSError as exc:
            raise HubError('AUTH_REQUIRED', '无法读取 Muse bridge token 文件') from exc
        if not value:
            raise HubError('AUTH_REQUIRED', 'Muse bridge token 文件为空')
        return value

    def _http_json(self, method, path, body=None, timeout=15.0, auth=True):
        url = self.bridge_url + path
        headers = {'Accept': 'application/json'}
        if auth:
            headers['Authorization'] = 'Bearer ' + self._bearer_token()
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=max(0.5, float(timeout))) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as err:
            raw = err.read().decode('utf-8', errors='replace') if err.fp else ''
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {'ok': False, 'error': redact(raw[:300])}
            return err.code, parsed
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise HubError('GATEWAY_ERROR', f'Muse bridge 请求失败: {type(exc).__name__}') from exc

    def permission_policy(self, mode):
        return {
            'enforced_by': 'muse_and_client_permissions',
            'enforced': False,
            'allows_file_read': True,
            'allows_write': True,
            'allows_commands': True,
            'os_sandbox': False,
            'network_isolated': False,
            'workspace': 'remote_and_connected_devices',
            'scope_note': 'Gadget Link 仅出站（register_device=False）；远端动作取决于 Muse 云 VM 及已授权设备权限，未做网络隔离',
        }

    def diagnose(self):
        token_ok = bool(self._inline_token) or bool(self.token_file and Path(self.token_file).expanduser().is_file())
        health = {}
        reachable = False
        if token_ok:
            try:
                status, payload = self._http_json('GET', '/health', timeout=2.0, auth=False)
                if status == 200 and isinstance(payload, dict):
                    health = payload
                    reachable = bool(payload.get('ok'))
            except HubError:
                reachable = False
        return {
            'available': token_ok and reachable,
            'capabilities': self.capabilities,
            'platform': os.name,
            'remote_cancel': self.remote_cancel,
            'cancel_scope': self.cancel_scope,
            'session_id': self.session_id,
            'bridge_url': self.bridge_url,
            'node_id': health.get('node_id'),
            'bridge_connected': health.get('connected'),
            'authentication': 'Muse Gadget SDK 长效设备配对（bridge 单点托管轮换）',
            'permissions': {'delegate': self.permission_policy('delegate')},
        }

    @staticmethod
    def find_reply(events, baseline, marker):
        if not isinstance(events, list):
            return None
        replies = [
            e for e in events
            if e.get('role') in {'assistant', 'message.assistant'}
            and e.get('raw', {}).get('payload', {}).get('display_text_ready', True)
            and e.get('raw', {}).get('payload', {}).get('status', 'completed') == 'completed'
            and (e.get('seq') or 0) > baseline
            and marker in e.get('text', '')
        ]
        return max(replies, key=lambda e: e['seq']) if replies else None

    @staticmethod
    def owned_visible_messages(events, baseline, seen):
        """Yield public assistant messages owned by this task after baseline.

        Does not cross sessions or expose non-display/thought payloads. Completion
        marker matching and human-wait rules remain in the caller.
        """
        if not isinstance(events, list):
            return
        for entry in events:
            if entry.get('role') not in {'assistant', 'message.assistant'}:
                continue
            payload = entry.get('raw', {}).get('payload', {}) if isinstance(entry.get('raw'), dict) else {}
            if payload.get('display_text_ready', True) is not True:
                continue
            if payload.get('status', 'completed') != 'completed':
                continue
            if payload.get('kind') in {'thought', 'reasoning', 'hidden'}:
                continue
            seq = entry.get('seq') or 0
            if type(seq) is not int or seq <= baseline or not isinstance(entry.get('text'), str) or not entry['text']:
                continue
            raw_revision = payload.get('revision')
            revision = raw_revision if type(raw_revision) is int else seq
            prior = seen.get(seq)
            if prior is not None and revision <= prior:
                continue
            seen[seq] = revision
            yield entry, revision

    @staticmethod
    def answer_with_links(events, reply):
        links = list(dict.fromkeys(
            url.rstrip('.,;:!?。，；：！？')
            for url in re.findall(r'https?://[^\s<>\[\]"\x27（）。，；！？)]+', reply['text'])
        ))
        appended = []
        for item in sorted(events, key=lambda e: e.get('seq') or 0):
            if (item.get('seq') or 0) <= reply['seq']:
                continue
            if item.get('role') in {'user', 'message.user'}:
                break
            payload = item.get('raw', {}).get('payload', {})
            if item.get('event_name') == 'delta.presentation' and payload.get('kind') == 'external_link':
                url = payload.get('data', {}).get('url', '')
                if isinstance(url, str) and url.startswith(('https://', 'http://')) and url not in links:
                    links.append(url)
                    appended.append(url)
        return reply['text'] + ('\n\n' + '\n'.join(appended) if appended else ''), links

    def _pause(self, seconds, cancel, deadline):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cancel.is_set():
                raise HubError('CANCELLED', '已停止本地等待（Gadget Link 不支持远端强取消，远端可能继续执行）',
                               {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
            remaining = deadline - time.time()
            if remaining <= 0:
                raise HubError('TIMED_OUT', '任务期限到达（远端可能继续执行）',
                               {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
            time.sleep(min(0.1, remaining, max(0.0, end - time.monotonic())))

    def _read_history(self, sid, stage, cancel, deadline, event):
        query = '/api/muse/history?' + urllib.parse.urlencode({'session_id': sid, 'limit': 50})
        for attempt in range(1, 4):
            if cancel.is_set():
                raise HubError('CANCELLED', '已停止本地等待（远端可能继续执行）',
                               {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
            remaining = deadline - time.time()
            if remaining <= 0:
                raise HubError('TIMED_OUT', '任务期限到达（远端可能继续执行）',
                               {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
            try:
                status, payload = self._http_json('GET', query, timeout=min(30.0, remaining))
                if status == 401:
                    raise HubError('AUTH_REQUIRED', 'Muse bridge 鉴权失败')
                if status == 200 and isinstance(payload, dict) and payload.get('ok') and isinstance(payload.get('events'), list):
                    return payload['events'], attempt > 1
                msg = redact(str(payload.get('error') if isinstance(payload, dict) else status))
                raise HubError('GATEWAY_ERROR', f'{stage}: HTTP {status}: {msg}')
            except HubError as error:
                if error.code in {'AUTH_REQUIRED', 'CANCELLED', 'TIMED_OUT'} or attempt == 3:
                    raise
                event('retry', {'stage': stage, 'session_id': sid, 'attempt': attempt, 'error_code': error.code})
                self._pause(min(float(attempt), self.poll_interval * 2), cancel, deadline)
        raise HubError('GATEWAY_ERROR', f'{stage}: 读取历史失败')

    def _send_once(self, sid, message, cancel, deadline):
        if cancel.is_set():
            raise HubError('CANCELLED', '已停止本地等待', {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
        remaining = deadline - time.time()
        if remaining <= 0:
            raise HubError('TIMED_OUT', '任务期限到达', {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
        # A missing/empty token fails before anything is sent: report AUTH_REQUIRED,
        # not DELIVERY_UNKNOWN, so the caller can fix auth and safely resend.
        self._bearer_token()
        try:
            status, payload = self._http_json(
                'POST', '/api/muse/send', {'session_id': sid, 'message': message}, timeout=min(30.0, remaining)
            )
        except HubError as exc:
            raise HubError('DELIVERY_UNKNOWN', '发送状态不确定，未重发: ' + exc.code,
                           {'stage': 'muse_send', 'upstream_code': exc.code}) from exc
        if status == 401:
            raise HubError('AUTH_REQUIRED', 'Muse bridge 鉴权失败')
        if status != 200 or not isinstance(payload, dict) or not payload.get('sent'):
            code = redact(str(payload.get('error_code') or f'HTTP_{status}')) if isinstance(payload, dict) else f'HTTP_{status}'
            raise HubError('DELIVERY_UNKNOWN', '未取得确定的发送确认，未重发: ' + code,
                           {'stage': 'muse_send', 'upstream_code': code})
        return payload

    def run(self, task, cancel, event):
        requested = task.get('context', {}).get('payload', {}).get('requested_output', {})
        if requested.get('media_type') in {'image', 'video'}:
            raise HubError('UNSUPPORTED_MEDIA_TYPE', 'Muse Gadget Link 暂不支持媒体成品拉取')

        deadline = task['deadline']
        sid = task.get('resume_session') or self.session_id
        if self.session_id and sid != self.session_id:
            raise HubError('SESSION_UNAVAILABLE', '固定 Muse 会话不能续接另一会话')
        is_fresh = not bool(sid)
        if not sid:
            sid = str(uuid.uuid4())
        event('session', {'session_id': sid})

        if is_fresh:
            baseline = 0
        else:
            history, _ = self._read_history(sid, 'baseline_history', cancel, deadline, event)
            baseline = max((e.get('seq', 0) for e in history), default=0)

        marker = '[HUB:' + task['id'] + ']'
        prompt = (
            task['prompt']
            + '\n完成本轮回答后，请在最终回答的最后一行逐字写出 ' + marker
            + '。不要在接收确认、进度消息或工具执行前写此标记。'
            + '\n遇到必须由用户处理的人机验证、登录或审批时，立即说明阻碍并在求助消息末尾写出 '
            + '[HUB_WAIT:' + task['id'] + ':human_verification]（登录改为 login，审批改为 approval）。'
            + '等待用户接管；不要自动完成人机验证。求助消息不能写最终完成标记。'
        )

        sent = self._send_once(sid, prompt, cancel, deadline)
        sid = sent.get('session_id') or sid
        event('accepted', {
            'session_id': sid,
            'baseline': baseline,
            'acknowledged': bool(sent.get('acknowledged', True)),
            'message_id': sent.get('message_id', ''),
        })

        human_wait = HumanWait(task, sid, event)
        previous_snapshot = None
        progress_seen = {}

        while time.time() < task['deadline']:
            if cancel.is_set():
                raise HubError('CANCELLED', '已停止本地等待（Gadget Link 不支持远端强取消，远端可能继续执行）',
                               {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
            try:
                history, retried = self._read_history(sid, 'reply_history', cancel, task['deadline'], event)
                if retried:
                    previous_snapshot = None
            except HubError as error:
                if error.code in {'CANCELLED', 'TIMED_OUT', 'AUTH_REQUIRED'}:
                    raise
                raise HubError('REMOTE_STATE_UNKNOWN', '已发送，但读取回复失败；远端可能继续执行: ' + error.code,
                               dict(error.details, stage='reply_history', upstream_code=error.code)) from error

            for entry, revision in self.owned_visible_messages(history, baseline, progress_seen):
                text = entry['text']
                event('message', {
                    'message': text[:1000],
                    'role': 'assistant',
                    'provider_message_id': str(entry.get('seq')),
                    'provider_revision': revision if type(revision) is int else 0,
                    'truncated': len(text) > 1000,
                })

            intervention = human_wait.observe(history, baseline)
            reply = self.find_reply(history, max(baseline, human_wait.reply_after), marker)
            if intervention and find_intervention(history, baseline, task['id']):
                reply = None
            if reply and human_wait.current:
                human_wait.resume()

            if human_wait.consume_confirmation():
                resume_prompt = (
                    '用户已确认人工处理完成，请在原任务范围内继续；若仍受阻请再次报告。'
                    '完成后最后一行写出 ' + marker
                )
                self._send_once(sid, resume_prompt, cancel, task['deadline'])

            if reply:
                answer, links = self.answer_with_links(history, reply)
                snapshot = (reply['seq'], answer, reply.get('reply_to_message_id', ''))
                if snapshot == previous_snapshot:
                    return {
                        'answer': answer,
                        'source_urls': links,
                        'session_id': sid,
                        'completion_evidence': {
                            'session_id': sid,
                            'baseline': baseline,
                            'reply_seq': reply['seq'],
                            'stable_polls': 2,
                            'reply_to_message_id': reply.get('reply_to_message_id', ''),
                            'method': 'Gadget Link 独立旁聊+序号+最终标记+两次稳定读取',
                        },
                    }
                previous_snapshot = snapshot
            else:
                previous_snapshot = None
            self._pause(self.poll_interval, cancel, task['deadline'])

        raise HubError('TIMED_OUT', 'Muse 等待超时；远端可能继续执行',
                       {'remote_cancelled': False, 'cancel_scope': self.cancel_scope})
