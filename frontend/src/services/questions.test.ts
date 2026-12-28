import { describe, it, expect, vi, afterEach } from 'vitest'
import { generateQuestion } from './questions'
import { RETRY_MARK } from './streamText'

function streamResponse(text: string): Response {
  const bytes = new TextEncoder().encode(text)
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      if (bytes.length) controller.enqueue(bytes)
      controller.close()
    },
  })
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/plain; charset=utf-8' } })
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('generateQuestion', () => {
  it('throws when the generator stream ends empty so the UI shows retry instead of a blank bubble', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(streamResponse(''))
    await expect(generateQuestion({ word: '栽培', language: 'mandarin' })).rejects.toThrow(/empty/i)
  })

  it('throws when a rewrite marker is followed by empty text', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(streamResponse(`${RETRY_MARK}   `))
    await expect(generateQuestion({ word: '栽培', language: 'mandarin' })).rejects.toThrow(/empty/i)
  })

  it('returns the assembled sentence when non-empty', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(streamResponse('你平时怎么栽培孩子？'))
    const res = await generateQuestion({ word: '栽培', language: 'mandarin' })
    expect(res.question).toBe('你平时怎么栽培孩子？')
    expect(res.target_word).toBe('栽培')
  })

  it('forwards exampleSentence to the generator when provided', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(streamResponse('你有没有沉沦过？'))
    await generateQuestion({
      word: '沉沦',
      language: 'mandarin',
      exampleSentence: '我在沉沦的时候暴饮暴食',
    })
    const body = JSON.parse(String(spy.mock.calls[0]?.[1]?.body))
    expect(body.exampleSentence).toBe('我在沉沦的时候暴饮暴食')
  })
})
