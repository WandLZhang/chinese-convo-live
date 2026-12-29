import { describe, it, expect, vi } from 'vitest'
import { createCardPrefetcher, type PrefetchDeps } from './prefetch'
import { buttonLabel } from './srs'
import type { ContextEntry } from './contextRepo'
import type { QuestionResponse } from './questions'
import type { VocabEntry } from '../types'

const VOCAB_1: VocabEntry = { id: 'v1', simplified: '栽培', mandarin: 'zāi péi', cantonese: 'zoi1 pui4' }
const VOCAB_2: VocabEntry = { id: 'v2', simplified: '顽固', mandarin: 'wán gù', cantonese: 'waan4 gu3' }
const VOCAB_3: VocabEntry = { id: 'v3', simplified: '停顿', mandarin: 'tíng dùn', cantonese: 'ting4 deon6' }

const CTX_2: ContextEntry = {
  id: 'c2',
  text: 'Alex talked about belt test',
  source: 'signal',
  quote: 'Belt test currently',
  sender: 'Alex',
}

function makeDeps(overrides: Partial<PrefetchDeps> = {}): PrefetchDeps {
  return {
    selectNextVocab: vi.fn(async () => ({ vocab: VOCAB_2 })),
    pickContext: vi.fn(async () => [CTX_2]),
    generateQuestion: vi.fn(async ({ word, language }) => ({
      question: `用「${word}」造句。`,
      requires_alternative: false,
      target_word: word,
      language,
    })),
    generateAudio: vi.fn(async () => ({ audio: 'BASE64_WAV' })),
    previewGrades: vi.fn(async () => ({
      options: {
        again: { seconds: 1800000060, nanoseconds: 0 },
        hard: { seconds: 1800000330, nanoseconds: 0 },
        good: { seconds: 1800000600, nanoseconds: 0 },
      },
      serverNow: { seconds: 1800000000, nanoseconds: 0 },
    })),
    today: () => '2026-12-13',
    ...overrides,
  }
}

describe('createCardPrefetcher', () => {
  it('prefetches the next card excluding the current vocab and context, and returns it once on matching take()', async () => {
    const deps = makeDeps()
    const prefetcher = createCardPrefetcher(deps)

    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    const hit = await prefetcher.take('mandarin', VOCAB_2.id)

    expect(hit).not.toBeNull()
    expect(hit!.vocab.id).toBe('v2')
    expect(hit!.question.question).toBe('用「顽固」造句。')
    expect(hit!.sourceContext?.id).toBe('c2')
    expect(hit!.contextEntryIds).toEqual(['c2'])
    expect(await hit!.audioPromise).toBe('BASE64_WAV')
    const preview = await hit!.gradesPromise
    expect(preview).toEqual({
      options: {
        again: new Date(1800000060 * 1000),
        hard: new Date(1800000330 * 1000),
        good: new Date(1800000600 * 1000),
      },
      asOf: new Date(1800000000 * 1000),
    })
    // Interval labels stay anchored to preview.asOf even if the card renders minutes after prefetching
    expect(buttonLabel(preview!.options.hard!, preview!.asOf)).toBe('<6m')
    expect(buttonLabel(preview!.options.good!, preview!.asOf)).toBe('<10m')

    // Excluded current vocab and current context when prefetching
    expect(deps.selectNextVocab).toHaveBeenCalledWith('mandarin', new Set(['v1']))
    expect(deps.pickContext).toHaveBeenCalledWith('mandarin', 1, new Set(['c1']))

    // Consumed once — second take returns null
    expect(await prefetcher.take('mandarin', VOCAB_2.id)).toBeNull()
  })

  it('returns the ready card synchronously via takeReady() once resolved', async () => {
    const deps = makeDeps()
    const prefetcher = createCardPrefetcher(deps)

    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    expect(prefetcher.takeReady('mandarin', VOCAB_2.id)).toBeNull()
    // Flush microtasks so the mock promises resolve
    await new Promise((r) => setTimeout(r, 0))
    const ready = prefetcher.takeReady('mandarin', VOCAB_2.id)
    expect(ready?.vocab.id).toBe('v2')
    expect(ready?.question.question).toBe('用「顽固」造句。')
    expect(prefetcher.takeReady('mandarin', VOCAB_2.id)).toBeNull()
  })

  it('returns null and discards cache when requested vocab or language does not match', async () => {
    const deps = makeDeps()
    const prefetcher = createCardPrefetcher(deps)

    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    expect(await prefetcher.take('cantonese', VOCAB_2.id)).toBeNull()

    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    expect(await prefetcher.take('mandarin', VOCAB_3.id)).toBeNull()
  })

  it('invalidates in-flight prefetch when clear() is called (e.g. language switch)', async () => {
    let resolveQ!: (v: QuestionResponse) => void
    const deps = makeDeps({
      generateQuestion: vi.fn(
        () =>
          new Promise<QuestionResponse>((resolve) => {
            resolveQ = resolve
          }),
      ),
    })
    const prefetcher = createCardPrefetcher(deps)
    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    // Let selectNextVocab + pickContext settle so generateQuestion is in flight
    await Promise.resolve()
    await Promise.resolve()

    prefetcher.clear()
    resolveQ({ question: '旧问题', requires_alternative: false, target_word: '顽固' })
    expect(await prefetcher.take('mandarin', VOCAB_2.id)).toBeNull()
  })

  it('returns null gracefully instead of throwing when background generation fails', async () => {
    const deps = makeDeps({
      generateQuestion: vi.fn(async () => {
        throw new Error('503 upstream')
      }),
    })
    const prefetcher = createCardPrefetcher(deps)
    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    expect(await prefetcher.take('mandarin', VOCAB_2.id)).toBeNull()
  })

  it('returns the question even when background audio prefetch fails', async () => {
    const deps = makeDeps({
      generateAudio: vi.fn(async () => {
        throw new Error('TTS 500')
      }),
    })
    const prefetcher = createCardPrefetcher(deps)
    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    const hit = await prefetcher.take('mandarin', VOCAB_2.id)

    expect(hit).not.toBeNull()
    expect(hit!.question.question).toBe('用「顽固」造句。')
    expect(await hit!.audioPromise).toBeNull()
  })

  it('passes saved original sentence from sourceMandarin to generateQuestion', async () => {
    const vocabWithSource: VocabEntry = {
      id: 'v4',
      simplified: '沉沦',
      mandarin: '我在沉沦的时候暴饮暴食',
      cantonese: '',
      sourceMandarin: {
        sentence: '我在沉沦的时候暴饮暴食',
        translation: 'I binged on food while sinking into despair.',
        url: 'https://www.youtube.com/watch?v=3alTg3i7sw0',
        title: 'The Idle Beauty',
      },
    }
    const deps = makeDeps({
      selectNextVocab: vi.fn(async () => ({ vocab: vocabWithSource })),
    })
    const prefetcher = createCardPrefetcher(deps)
    prefetcher.start('mandarin', VOCAB_1.id, 'c1')
    await prefetcher.take('mandarin', 'v4')

    expect(deps.generateQuestion).toHaveBeenCalledWith(
      expect.objectContaining({ exampleSentence: '我在沉沦的时候暴饮暴食' }),
    )
  })
})
