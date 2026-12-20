import { describe, expect, it } from 'vitest'
import { hasBackfillPrevious, toBackfillOriginal } from './douyinMessage'

function updatedMsg(previous, extra = {}) {
  return {
    msg_id: 'm1',
    msg_type: 1,
    content: '回填后文本',
    sender_uid: 'u1',
    sender_name: '当前昵称',
    timestamp: 123,
    seq: 1,
    media_local_path: 'images/a.jpg',
    raw_data: JSON.stringify({
      content: '回填后文本',
      msg_type: 'text',
      modify: { kinds: ['edit'], edited: true },
      previous_capture: typeof previous === 'string' ? previous : JSON.stringify(previous),
    }),
    ...extra,
  }
}

describe('字段回填前后对照', () => {
  it('普通消息没有旧快照', () => {
    expect(hasBackfillPrevious({ msg_id: 'n1', raw_data: JSON.stringify({ content: '普通' }) })).toBe(false)
    expect(toBackfillOriginal({ msg_id: 'n1', content: '普通' })).toBeNull()
  })

  it('旧快照还原正文、类型和载荷，同时保留当前身份和本地媒体', () => {
    const msg = updatedMsg({
      content: '原有文本',
      msg_type: 'text',
      media_url: null,
      ref_msg: null,
      content_json: '',
      modify: null,
    })
    expect(hasBackfillPrevious(msg)).toBe(true)
    const old = toBackfillOriginal(msg)
    expect(old.content).toBe('原有文本')
    expect(old.msg_type).toBe(1)
    expect(JSON.parse(old.raw_data).previous_capture).toBeUndefined()
    expect(old.sender_name).toBe('当前昵称')
    expect(old.media_local_path).toBe('images/a.jpg')
    expect(old._backfillHasPrevious).toBe(true)
    expect(hasBackfillPrevious(old)).toBe(true)
  })

  it('旧快照本身是对象也能读取，并去掉嵌套 previous_capture', () => {
    const msg = updatedMsg({
      content: '原有对象文本',
      msg_type: 'image',
      image_src: 'images/old.jpg',
      content_json: '',
      previous_capture: 'nested',
    })
    const old = toBackfillOriginal(msg)
    expect(old.content).toBe('原有对象文本')
    expect(old.msg_type).toBe(3)
    expect(old.media_url).toBe('images/old.jpg')
    expect(JSON.parse(old.raw_data).previous_capture).toBeUndefined()
  })
})
