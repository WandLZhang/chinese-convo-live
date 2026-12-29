import { useCallback, useEffect, useRef, useState } from 'react'
import { Timestamp } from 'firebase/firestore'
import { vocabSourceFor, type ContextQuote, type Language, type QuestionData, type VocabEntry } from '../types'
import { selectNextVocab, selectRandomVocab } from '../services/vocabRepo'
import { generateQuestion, generateAudio } from '../services/questions'
import { createCardPrefetcher } from '../services/prefetch'
import {
  pickContext,
  markContextUsed,
  quoteFor,
  localDate,
  type ContextEntry,
} from '../services/contextRepo'
import {
  evaluateAnswer,
  gradeWord,
  markWordMastered,
  previewGrades,
  toGradePreview,
  updateReviewTime,
  GRADE_NAMES,
  type AnswerEvaluation,
  type Grade,
  type GradePreview,
} from '../services/scheduler'
import { relativeDue } from '../services/srs'

export interface AssistantTurn {
  id: string
  role: 'assistant'
  vocab: VocabEntry
  question: QuestionData | null // null while generating (renders a shimmer)
  isOpener: boolean
  sourceContext?: ContextEntry // the message or fact this sentence was built from (paperclip reveal)
  grades?: GradePreview // when each Anki button would bring the word back, anchored to the preview clock
}
export interface UserTurn {
  id: string
  role: 'user'
  vocabId: string
  text: string
  grading: boolean
  evaluation?: AnswerEvaluation
  nextReview?: Timestamp
}
export interface SystemTurn {
  id: string
  role: 'system'
  text: string
}
export type Turn = AssistantTurn | UserTurn | SystemTurn

function uid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `${Date.now()}-${Math.floor(Math.random() * 1e9)}`
}

interface UseConversationArgs {
  language: Language
}

export function useConversation({ language }: UseConversationArgs) {
  const [turns, setTurns] = useState<Turn[]>([])
  const [busy, setBusy] = useState(false)
  const currentVocabRef = useRef<VocabEntry | null>(null)
  const currentQuestionRef = useRef<QuestionData | null>(null)
  const lastExchangeRef = useRef<{ question: string; answer: string } | null>(null)
  const prefetcherRef = useRef(
    createCardPrefetcher({
      selectNextVocab,
      pickContext,
      generateQuestion,
      generateAudio,
      previewGrades,
    }),
  )

  useEffect(() => {
    prefetcherRef.current.clear()
  }, [language])

  const patchTurn = useCallback((id: string, patch: Partial<Turn>) => {
    setTurns((prev) => prev.map((t) => (t.id === id ? ({ ...t, ...patch } as Turn) : t)))
  }, [])

  const attachQuestion = useCallback(
    async (turnId: string, vocab: VocabEntry, isOpener: boolean) => {
      try {
        // Every turn (unified): ONE personal fact + the recent exchange. One fact keeps the
        // sentence about a single thing — several facts made the model list them all + revert
        // to using the word as a vocative ("股東, you just..."). The model weaves the SRS word in.
        // A quoted Signal message goes to the generator as written, with who sent it and when; an
        // older summary-only entry goes as its one line.
        let personalContext = ''
        let contextQuote: ContextQuote | null = null
        let contextEntryIds: string[] = []
        try {
          const entries = await pickContext(language, 1)
          if (entries.length) {
            const entry = entries[0]
            contextQuote = quoteFor(entry)
            if (!contextQuote) personalContext = entry.text
            contextEntryIds = entries.map((e) => e.id)
            patchTurn(turnId, { sourceContext: entry } as Partial<AssistantTurn>)
          }
        } catch (err) {
          console.warn('[conversation] personal context unavailable:', err)
        }
        const conversationContext = lastExchangeRef.current
          ? `你：${lastExchangeRef.current.question}\n我：${lastExchangeRef.current.answer}`
          : ''
        // Precomputed colloquial alternative (Cantonese only); null = use the word directly.
        const alt =
          language === 'cantonese' && typeof vocab.alt === 'string' ? vocab.alt : null
        // Base shell; the streamed question text fills `.question` live via onDelta (typewriter).
        const base: QuestionData = {
          question: '',
          word: vocab.simplified,
          language,
          requires_alternative: language === 'cantonese' && !!alt,
          target_word: alt ?? vocab.simplified,
        }
        const savedSource = vocabSourceFor(vocab, language)
        const resp = await generateQuestion({
          word: vocab.simplified,
          alt,
          language,
          conversationContext,
          personalContext,
          contextQuote,
          today: localDate(new Date()),
          isOpener,
          ...(savedSource ? { exampleSentence: savedSource.sentence } : {}),
          onDelta: (_chunk, full) => {
            const streaming = { ...base, question: full, audioLoading: true }
            currentQuestionRef.current = streaming
            patchTurn(turnId, { question: streaming } as Partial<AssistantTurn>)
          },
        })
        const question: QuestionData = { ...base, question: resp.question, audioLoading: true }
        currentQuestionRef.current = question
        patchTurn(turnId, { question } as Partial<AssistantTurn>)

        // Mark the drawn context entry used so it doesn't resurface for this language.
        for (const id of contextEntryIds) {
          markContextUsed(id, language).catch((err) =>
            console.warn('[conversation] mark context used failed:', err),
          )
        }

        // Prefetch the next due card while the user reads/answers this one (0s wait on Next/Grade).
        prefetcherRef.current.start(language, vocab.id, contextEntryIds[0])

        // Pre-generate audio in the background (old app's pattern).
        generateAudio(resp.question, language)
          .then((a) => {
            const withAudio = { ...question, audio: a.audio, audioLoading: false }
            currentQuestionRef.current = withAudio
            patchTurn(turnId, { question: withAudio } as Partial<AssistantTurn>)
          })
          .catch((err) => {
            console.error('[conversation] audio pre-generation failed:', err)
            const noAudio = { ...question, audioLoading: false }
            currentQuestionRef.current = noAudio
            patchTurn(turnId, { question: noAudio } as Partial<AssistantTurn>)
          })
      } catch (err) {
        console.error('[conversation] question generation failed:', err)
        patchTurn(turnId, {
          question: {
            question: '⚠️ Could not generate a question. Tap Next to retry.',
            word: vocab.simplified,
            language,
            requires_alternative: false,
            target_word: vocab.simplified,
          },
        } as Partial<AssistantTurn>)
      }
    },
    [language, patchTurn],
  )

  const pushTurnForVocab = useCallback(
    async (vocab: VocabEntry, isOpener: boolean) => {
      setBusy(true)
      currentQuestionRef.current = null
      currentVocabRef.current = vocab
      const turnId = uid()

      const applyPrefetched = (prefetched: Awaited<ReturnType<typeof prefetcherRef.current.take>>, alreadyInTurns: boolean) => {
        if (!prefetched) return
        const question: QuestionData = { ...prefetched.question, audioLoading: true }
        currentQuestionRef.current = question
        if (alreadyInTurns) {
          patchTurn(turnId, { question, sourceContext: prefetched.sourceContext } as Partial<AssistantTurn>)
        } else {
          setTurns((prev) => [
            ...prev,
            {
              id: turnId,
              role: 'assistant',
              vocab,
              question,
              isOpener,
              sourceContext: prefetched.sourceContext,
            },
          ])
        }
        for (const id of prefetched.contextEntryIds) {
          markContextUsed(id, language).catch((err) =>
            console.warn('[conversation] mark context used failed:', err),
          )
        }
        prefetched.gradesPromise
          .then((grades) => {
            if (grades) patchTurn(turnId, { grades } as Partial<AssistantTurn>)
          })
          .catch((err) => console.warn('[conversation] grade preview failed:', err))
        prefetched.audioPromise
          .then((audio) => {
            const settled = audio
              ? { ...question, audio, audioLoading: false }
              : { ...question, audioLoading: false }
            if (currentQuestionRef.current?.word === question.word) {
              currentQuestionRef.current = settled
            }
            patchTurn(turnId, { question: settled } as Partial<AssistantTurn>)
          })
          .catch((err) => {
            console.error('[conversation] audio pre-generation failed:', err)
            const noAudio = { ...question, audioLoading: false }
            patchTurn(turnId, { question: noAudio } as Partial<AssistantTurn>)
          })
        prefetcherRef.current.start(language, vocab.id, prefetched.contextEntryIds[0])
      }

      // Fast path: already finished in background — render immediately with zero shimmer flash.
      const ready = isOpener ? null : prefetcherRef.current.takeReady(language, vocab.id)
      if (ready) {
        applyPrefetched(ready, false)
        setBusy(false)
        return
      }

      // Otherwise show shimmer immediately while either awaiting an in-flight prefetch or streaming live.
      setTurns((prev) => [
        ...prev,
        { id: turnId, role: 'assistant', vocab, question: null, isOpener },
      ])
      if (!isOpener) {
        const inFlight = await prefetcherRef.current.take(language, vocab.id)
        if (inFlight) {
          applyPrefetched(inFlight, true)
          setBusy(false)
          return
        }
      }

      // The Anki buttons' interval labels load while the sentence streams.
      previewGrades(vocab.id, language)
        .then((res) => {
          patchTurn(turnId, { grades: toGradePreview(res, new Date()) } as Partial<AssistantTurn>)
        })
        .catch((err) => console.warn('[conversation] grade preview failed:', err))
      try {
        await attachQuestion(turnId, vocab, isOpener)
      } finally {
        setBusy(false)
      }
    },
    [attachQuestion, language, patchTurn],
  )

  const pushNextVocab = useCallback(
    async (isOpener: boolean) => {
      setBusy(true)
      currentQuestionRef.current = null
      let vocab: VocabEntry | null = null
      let message: string | undefined
      try {
        const res = await selectNextVocab(language)
        vocab = res.vocab
        message = res.message
      } catch (err) {
        console.error('[conversation] selectNextVocab failed:', err)
      }
      if (!vocab) {
        currentVocabRef.current = null
        setTurns((prev) => [
          ...prev,
          { id: uid(), role: 'system', text: message ?? 'No vocabulary available' },
        ])
        setBusy(false)
        return
      }
      await pushTurnForVocab(vocab, isOpener)
    },
    [language, pushTurnForVocab],
  )

  /** Begin a fresh conversation (used on load and on language change). */
  const start = useCallback(async () => {
    prefetcherRef.current.clear()
    setTurns([])
    currentVocabRef.current = null
    currentQuestionRef.current = null
    await pushNextVocab(true)
  }, [pushNextVocab])

  const submitAnswer = useCallback(
    async (answer: string, hadDifficulty: boolean) => {
      const vocab = currentVocabRef.current
      const question = currentQuestionRef.current
      if (!vocab || !question) return

      const userTurnId = uid()
      setTurns((prev) => [
        ...prev,
        { id: userTurnId, role: 'user', vocabId: vocab.id, text: answer, grading: true },
      ])
      try {
        const result = await evaluateAnswer({
          docId: vocab.id,
          language,
          answer,
          hadDifficulty,
          generatedQuestion: question.question,
          requiresAlternative: question.requires_alternative,
          targetWord: question.target_word,
        })
        const nextReview = new Timestamp(
          result.nextReview.seconds,
          result.nextReview.nanoseconds,
        )
        patchTurn(userTurnId, {
          grading: false,
          evaluation: result.evaluation,
          nextReview,
        } as Partial<UserTurn>)
      } catch (err) {
        console.error('[conversation] grading failed:', err)
        patchTurn(userTurnId, {
          grading: false,
          evaluation: {
            fluent: false,
            meaningful_usage: false,
            feedback: '⚠️ Grading failed. Please try again.',
          },
        } as Partial<UserTurn>)
      }
    },
    [language, patchTurn],
  )

  const next = useCallback(async () => {
    await pushNextVocab(false)
  }, [pushNextVocab])

  const masterCurrent = useCallback(async () => {
    const vocab = currentVocabRef.current
    if (vocab) {
      try {
        await markWordMastered(vocab.id, language)
      } catch (err) {
        console.error('[conversation] mark mastered failed:', err)
      }
    }
    await pushNextVocab(false)
  }, [language, pushNextVocab])

  /** Grade the current word with one Anki button, note when it comes back, and move on, as Anki does. */
  const gradeCurrent = useCallback(
    async (grade: Grade) => {
      const vocab = currentVocabRef.current
      if (!vocab) return
      setBusy(true)
      try {
        const res = await gradeWord(vocab.id, language, grade)
        const due = new Timestamp(res.nextReview.seconds, res.nextReview.nanoseconds).toDate()
        const asOf = res.serverNow
          ? new Timestamp(res.serverNow.seconds, res.serverNow.nanoseconds).toDate()
          : new Date()
        setTurns((prev) => [
          ...prev,
          { id: uid(), role: 'system', text: `${GRADE_NAMES[grade]} · next review ${relativeDue(due, asOf)}` },
        ])
      } catch (err) {
        console.error('[conversation] grade failed:', err)
        setTurns((prev) => [
          ...prev,
          { id: uid(), role: 'system', text: '⚠️ Grading failed. Tap the button again.' },
        ])
        setBusy(false)
        return
      }
      await pushNextVocab(false)
    },
    [language, pushNextVocab],
  )

  /** Load a random word from the whole collection (the old app's shuffle). */
  const shuffle = useCallback(async () => {
    setBusy(true)
    currentQuestionRef.current = null
    let vocab: VocabEntry | null = null
    try {
      vocab = await selectRandomVocab()
    } catch (err) {
      console.error('[conversation] selectRandomVocab failed:', err)
    }
    if (!vocab) {
      setTurns((prev) => [
        ...prev,
        { id: uid(), role: 'system', text: 'No vocabulary available' },
      ])
      setBusy(false)
      return
    }
    await pushTurnForVocab(vocab, false)
  }, [pushTurnForVocab])

  /** Practice a specific word chosen from the word list. */
  const practiceWord = useCallback(
    async (vocab: VocabEntry) => {
      await pushTurnForVocab(vocab, false)
    },
    [pushTurnForVocab],
  )

  const updateReviewTimeForTurn = useCallback(
    async (userTurnId: string, vocabId: string, iso: string) => {
      try {
        const result = await updateReviewTime(vocabId, language, iso)
        const nextReview = new Timestamp(
          result.nextReview.seconds,
          result.nextReview.nanoseconds,
        )
        patchTurn(userTurnId, { nextReview } as Partial<UserTurn>)
      } catch (err) {
        console.error('[conversation] update review time failed:', err)
      }
    },
    [language, patchTurn],
  )

  return {
    turns,
    busy,
    start,
    submitAnswer,
    next,
    masterCurrent,
    gradeCurrent,
    shuffle,
    practiceWord,
    updateReviewTimeForTurn,
  }
}
