// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import MessageList from './MessageList.vue'

let host
let app

function mount(messages) {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp({
    render: () => h(MessageList, {
      conversation: { conv_id: '0:1:aaa:bbb', name: '字段回填测试' },
      embeddedMessages: messages,
      selfUidOverride: 'aaa',
    }),
  })
  app.mount(host)
}

beforeEach(() => {
  global.fetch = vi.fn(async () => ({ ok: false, json: async () => ({}) }))
})

afterEach(() => {
  app?.unmount()
  host?.remove()
  delete global.fetch
})

function updatedMessage() {
  const previous = {
    content: '原有文本：明天下午三点见。',
    msg_type: 'text',
    content_json: '',
    ref_msg: null,
    modify: null,
  }
  return {
    msg_id: 'm-updated',
    msg_type: 1,
    content: '回填后文本：时间改成下午四点。',
    sender_uid: 'bbb',
    sender_name: '对方',
    timestamp: 1700000000,
    seq: 2,
    raw_data: JSON.stringify({
      content: '回填后文本：时间改成下午四点。',
      msg_type: 'text',
      modify: { kinds: ['edit'], edited: true },
      previous_capture: JSON.stringify(previous),
    }),
  }
}

describe('聊天查看器的字段回填对照按钮', () => {
  it('只有更新过的消息下方常驻按钮，默认显示原有消息，点击后切换', async () => {
    mount([
      {
        msg_id: 'm-normal', msg_type: 1, content: '普通消息没有按钮', sender_uid: 'bbb',
        sender_name: '对方', timestamp: 1700000001, seq: 1,
      },
      updatedMessage(),
    ])
    await nextTick()

    expect(host.querySelectorAll('.msg-backfill-toggle')).toHaveLength(1)
    const row = host.querySelector('.msg-item[data-msgid="m-updated"]')
    expect(row.querySelector('.msg-bubble-inner').textContent).toBe('原有文本：明天下午三点见。')
    const button = row.querySelector('.msg-backfill-toggle')
    expect(button.textContent).toBe('查看字段回填后的消息')
    expect(button.getAttribute('aria-pressed')).toBe('false')

    button.click()
    await nextTick()
    expect(row.querySelector('.msg-bubble-inner').textContent).toBe('回填后文本：时间改成下午四点。')
    expect(row.querySelector('.msg-backfill-toggle').textContent).toBe('查看原有消息')
    expect(row.querySelector('.msg-backfill-toggle').getAttribute('aria-pressed')).toBe('true')

    row.querySelector('.msg-backfill-toggle').click()
    await nextTick()
    expect(row.querySelector('.msg-bubble-inner').textContent).toBe('原有文本：明天下午三点见。')
    expect(row.querySelector('.msg-backfill-toggle').textContent).toBe('查看字段回填后的消息')
  })
})
