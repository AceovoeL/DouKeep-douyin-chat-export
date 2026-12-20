import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { JSDOM } from 'jsdom'
import { describe, expect, it } from 'vitest'

const PANEL_HTML = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)), '../../backend/panel/static/panel.html',
)

function bootPanel() {
  const html = readFileSync(PANEL_HTML, 'utf8')
  const scriptStart = html.lastIndexOf('<script>')
  const scriptEnd = html.lastIndexOf('</script>')
  const script = html.slice(scriptStart + '<script>'.length, scriptEnd)
  const dom = new JSDOM(html, {
    url: 'http://127.0.0.1:8000/panel',
    runScripts: 'outside-only',
    pretendToBeVisual: true,
  })
  dom.window.fetch = () => new Promise(() => {})
  dom.window.eval(script)
  return { dom, window: dom.window }
}

const READY = {
  update_ready: true,
  from_version: '2.2.0',
  to_version: '2.3.0',
  versions: [{ version: '2.3.0', body: '## 功能新增\n1. 伪造更新', date: '2026-12-20' }],
}

describe('管理面板的更新就绪弹窗', () => {
  it('显示新版本内容，支持稍后再说且同一版本不重复弹', () => {
    const { dom, window: win } = bootPanel()
    win.showUpdateReadyModal(READY)
    const modal = win.document.getElementById('updateReadyModal')
    expect(modal.hidden).toBe(false)
    expect(win.document.getElementById('updateReadyRange').textContent).toBe('v2.2.0 → v2.3.0')
    expect(win.document.getElementById('updateReadyRels').textContent).toContain('伪造更新')
    expect(win.document.getElementById('updateReadyLater').textContent).toBe('稍后再说')
    expect(win.document.getElementById('updateReadyRestart').textContent).toBe('重启服务')

    win.closeUpdateReadyModal()
    expect(modal.hidden).toBe(true)
    win.maybeShowUpdateReady(READY)
    expect(modal.hidden).toBe(true)
    dom.window.close()
  })

  it('确认重启会调用重启接口并进入等服务回来', async () => {
    const { dom, window: win } = bootPanel()
    let posted = null
    let waited = false
    win.startServerWait = () => { waited = true }
    win.fetch = async (url, opts) => {
      if (url === '/panel/api/update/restart') {
        posted = { url, opts }
        return { ok: true, json: async () => ({ ok: true, restarting: true, to_version: '2.3.0' }) }
      }
      return { ok: true, json: async () => ({}) }
    }
    win.showUpdateReadyModal(READY)
    await win.restartUpdateService()
    expect(posted && posted.url).toBe('/panel/api/update/restart')
    expect(posted.opts.method).toBe('POST')
    expect(win.document.getElementById('updateReadyModal').hidden).toBe(true)
    expect(waited).toBe(true)
    dom.window.close()
  })
})
