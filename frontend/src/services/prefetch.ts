import { Timestamp } from 'firebase/firestore'
import { vocabSourceFor, type ContextQuote, type Language, type QuestionData, type VocabEntry } from '../types'
import { localDate, quoteFor, type ContextEntry } from './contextRepo'
import type { AudioResponse, GenerateQuestionParams, QuestionResponse } from './questions'
import type { FsTimestampData, Grade } from './scheduler'
import type { NextVocabResult } from './vocabRepo'

export interface PrefetchedCard {
  language: Language
  vocab: VocabEntry
  question: QuestionData
  sourceContext?: ContextEntry
  contextEntryIds: string[]
  audioPromise: Promise<string | null>
  gradesPromise: Promise<Partial<Record<Grade, Date>> | null>
}

export interface PrefetchDeps {
  selectNextVocab: (language: Language, excludeIds?: Set<string>) => Promise<NextVocabResult>
  pickContext: (language: Language, n?: number, excludeIds?: Set<string>) => Promise<ContextEntry[]>
  generateQuestion: (params: GenerateQuestionParams) => Promise<QuestionResponse>
  generateAudio: (sentence: string, language: Language) => Promise<AudioResponse>
  previewGrades: (docId: string, language: Language) => Promise<Partial<Record<Grade, FsTimestampData>>>
  today?: () => string
}

export interface CardPrefetcher {
  /** Begin prefetching the next card in the background while the user works on the current one. */
  start: (language: Language, excludeVocabId: string, excludeContextId?: string) => void
  /** Synchronously consume a matching card if already finished (zero shimmer flash). */
  takeReady: (language: Language, vocabId: string) => PrefetchedCard | null
  /** Consume a matching prefetched card (waiting if still in flight), or null on miss/failure. */
  take: (language: Language, vocabId: string) => Promise<PrefetchedCard | null>
  /** Invalidate any in-flight or cached prefetch (called on restart or language switch). */
  clear: () => void
}

interface PendingPrefetch {
  gen: number
  language: Language
  ready: PrefetchedCard | null
  promise: Promise<PrefetchedCard | null>
}

export function createCardPrefetcher(deps: PrefetchDeps): CardPrefetcher {
  let gen = 0
  let pending: PendingPrefetch | null = null
  const todayFn = deps.today ?? (() => localDate(new Date()))

  const clear = () => {
    gen += 1
    pending = null
  }

  const start = (language: Language, excludeVocabId: string, excludeContextId?: string) => {
    const myGen = ++gen
    const excludeVocab = new Set<string>([excludeVocabId])
    const excludeCtx = excludeContextId ? new Set<string>([excludeContextId]) : undefined
    console.log('[prefetch] start:', { language, excludeVocabId, excludeContextId })

    const promise: Promise<PrefetchedCard | null> = (async () => {
      try {
        const res = await deps.selectNextVocab(language, excludeVocab)
        if (myGen !== gen || !res.vocab) return null
        const vocab = res.vocab

        let personalContext = ''
        let contextQuote: ContextQuote | null = null
        let sourceContext: ContextEntry | undefined
        let contextEntryIds: string[] = []
        try {
          const entries = await deps.pickContext(language, 1, excludeCtx)
          if (myGen !== gen) return null
          if (entries.length) {
            sourceContext = entries[0]
            contextQuote = quoteFor(sourceContext)
            if (!contextQuote) personalContext = sourceContext.text
            contextEntryIds = entries.map((e) => e.id)
          }
        } catch (err) {
          console.warn('[prefetch] personal context unavailable:', err)
        }

        const alt =
          language === 'cantonese' && typeof vocab.alt === 'string' ? vocab.alt : null

        const gradesPromise: Promise<Partial<Record<Grade, Date>> | null> = deps
          .previewGrades(vocab.id, language)
          .then(
            (options) =>
              Object.fromEntries(
                Object.entries(options)
                  .filter((e): e is [string, FsTimestampData] => e[1] != null)
                  .map(([g, t]) => [g, new Timestamp(t.seconds, t.nanoseconds).toDate()]),
              ) as Partial<Record<Grade, Date>>,
          )
          .catch((err) => {
            console.warn('[prefetch] grade preview failed:', err)
            return null
          })

        const savedSource = vocabSourceFor(vocab, language)
        const qResp = await deps.generateQuestion({
          word: vocab.simplified,
          alt,
          language,
          conversationContext: '',
          personalContext,
          contextQuote,
          today: todayFn(),
          isOpener: false,
          ...(savedSource ? { exampleSentence: savedSource.sentence } : {}),
        })
        if (myGen !== gen) return null

        const question: QuestionData = {
          question: qResp.question,
          word: vocab.simplified,
          language,
          requires_alternative: language === 'cantonese' && !!alt,
          target_word: alt ?? vocab.simplified,
        }

        const audioPromise: Promise<string | null> = deps
          .generateAudio(qResp.question, language)
          .then((a) => a.audio)
          .catch((err) => {
            console.warn('[prefetch] audio pre-generation failed:', err)
            return null
          })

        const card: PrefetchedCard = {
          language,
          vocab,
          question,
          sourceContext,
          contextEntryIds,
          audioPromise,
          gradesPromise,
        }
        console.log('[prefetch] ready:', {
          language,
          vocabId: vocab.id,
          word: vocab.simplified,
          question: qResp.question,
          contextEntryIds,
        })
        if (pending && pending.gen === myGen) {
          pending.ready = card
        }
        return card
      } catch (err) {
        console.warn('[prefetch] failed (will generate live on demand):', err)
        return null
      }
    })()

    pending = { gen: myGen, language, ready: null, promise }
  }

  const takeReady = (language: Language, vocabId: string): PrefetchedCard | null => {
    const current = pending
    if (!current?.ready) return null
    if (current.language !== language || current.ready.vocab.id !== vocabId) return null
    pending = null
    return current.ready
  }

  const take = async (language: Language, vocabId: string): Promise<PrefetchedCard | null> => {
    const current = pending
    if (!current) return null
    pending = null
    if (current.language !== language) return null
    const card = current.ready ?? (await current.promise)
    if (!card || current.gen !== gen || card.language !== language || card.vocab.id !== vocabId) {
      return null
    }
    return card
  }

  return { start, takeReady, take, clear }
}
