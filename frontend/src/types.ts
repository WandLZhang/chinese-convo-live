export type Language = 'mandarin' | 'cantonese'

/** A Firestore Timestamp-like value. */
export interface FsTimestamp {
  toDate(): Date
  seconds?: number
  nanoseconds?: number
}

/** A word's Anki SM-2 card for one language, written by the grading function (srs.py). */
export interface SrsCard {
  state: 'new' | 'learning' | 'review' | 'relearning'
  step: number
  ivl: number // days
  ease: number
  reps: number
  lapses: number
  last?: FsTimestamp
}

/** Original subtitle or webpage sentence captured from the browser extension. */
export interface VocabSource {
  sentence: string
  translation?: string
  url?: string
  title?: string
  savedAt?: FsTimestamp
}

export interface VocabEntry {
  id: string
  simplified: string // the vocab word (simplified Chinese)
  mandarin: string // example sentence, simplified Mandarin
  cantonese: string // example sentence, colloquial Cantonese (traditional)
  /** Precomputed colloquial word to use instead of `simplified` (Cantonese). Set by the
   *  audit only where Words.hk attests an alternative (~2% of vocab); absent = use the word. */
  alt?: string
  sourceMandarin?: VocabSource
  sourceCantonese?: VocabSource
  timestamp?: FsTimestamp
  nextReviewMandarin?: FsTimestamp | null
  nextReviewCantonese?: FsTimestamp | null
  mastered_mandarin?: boolean
  mastered_cantonese?: boolean
  /** Absent on words the old fixed-interval scheduler handled; those count as review cards. */
  srsMandarin?: SrsCard
  srsCantonese?: SrsCard
  // Per-language fields are also read dynamically (e.g. `nextReview${Lang}`).
  [key: string]: unknown
}

export function vocabSourceFor(vocab: VocabEntry, language: Language): VocabSource | undefined {
  const src = language === 'cantonese' ? vocab.sourceCantonese : vocab.sourceMandarin
  return src && typeof src.sentence === 'string' && src.sentence.trim() ? src : undefined
}

/** A Signal message as the generator gets it: who sent it, where, when, and the words as written. */
export interface ContextQuote {
  source: string // the app: signal, whatsapp, messenger, messages, google_chat or email
  preview: boolean // true = only a chat-list preview, possibly cut off
  sender: string // "me" = the learner, for a message they sent
  to: string | null // who got a direct message the learner sent
  chat: string | null // the group's name or "Note to Self"; null = a direct message
  text: string
  sentDate: string | null // local calendar date, YYYY-MM-DD
  replyTo: { author: string; text: string } | null // author "me" = the learner
  link: { url: string; title: string | null } | null
  // A topic (entries since 2026-11-29): one conversation's messages about one subject.
  partner?: string | null // the one person in a direct conversation
  title?: string | null
  messages?: { sender: string; to: string | null; text: string; sentDate: string | null }[] | null
}

export interface QuestionData {
  question: string
  word: string
  language: Language
  requires_alternative: boolean
  target_word: string
  audio?: string // base64 WAV, generated separately via generate_audio_live
  audioLoading?: boolean
}

export interface Evaluation {
  fluent: boolean
  meaningful_usage: boolean
  improved_answer?: string
  feedback: string
}
