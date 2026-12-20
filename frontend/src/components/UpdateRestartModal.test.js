// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import UpdateRestartModal from './UpdateRestartModal.vue'

const mounted = []

function mount(data) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const events = []
  const app = createApp(UpdateRestartModal, {
    data,
    onLater: () => events.push('later'),
  })
  app.mount(host)
  mounted.push(app)
  return { host, events }
}

async function flush(times = 4) {
  for (let i = 0; i < times; i++) {
    await nextTick()
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
}

const DATA = {
  update_ready: true,
  from_version: '2.2.0',
  to_version: '2.3.0',
  versions: [{
    version: '2.3.0',
    date: '2026-12-20',
    url: 'https://example.test/releases/2.3.0',
    body: '## 功能新增\n1. 新功能',
  }],
}

afterEach(() => {
  while (mounted.length) mounted.pop().unmount()
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

describe('查看器的更新重启弹窗', () => {
  it('显示与管理面板一致的版本、说明、按钮', async () => {
    const { host } = mount(DATA)
    await flush(1)
    expect(host.querySelector('.confirm-modal')).not.toBeNull()
    expect(host.querySelector('.confirm-dialog.ab-dialog')).not.toBeNull()
    expect(host.querySelector('.confirm-title').textContent).toBe('新版本已就绪')
    expect(host.querySelector('.ab-version-range').textContent).toBe('v2.2.0 → v2.3.0')
    expect(host.querySelector('.ab-rel-v').textContent).toBe('v2.3.0')
    expect(host.querySelector('.ab-md').textContent).toContain('新功能')
    expect(host.querySelector('.btn-outline').textContent).toBe('稍后再说')
    expect(host.querySelector('.btn-primary').textContent).toBe('重启服务')
  })

  it('点「稍后再说」只关闭弹窗，不发重启请求', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const { host, events } = mount(DATA)
    await flush(1)
    host.querySelector('.btn-outline').click()
    await flush(1)
    expect(events).toEqual(['later'])
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('重启失败时把原因显示出来并恢复按钮', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: false,
      status: 409,
      json: async () => ({ ok: false, code: 'import_failed', error: 'SyntaxError: bad' }),
    })))
    const { host } = mount(DATA)
    await flush(1)
    host.querySelector('.btn-primary').click()
    await flush(3)
    const btn = host.querySelector('.btn-primary')
    expect(btn.disabled).toBe(false)
    expect(btn.textContent).toBe('重启服务')
    expect(host.querySelector('.update-ready-error').textContent).toContain('重启失败')
    expect(host.querySelector('.update-ready-error').textContent).toContain('SyntaxError')
  })
})
