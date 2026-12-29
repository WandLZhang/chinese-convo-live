import { Timestamp } from 'firebase/firestore'
import type { Language } from '../types'
import { functionBase } from './firebase'

const EVALUATE_URL = `${functionBase}/convo_live_evaluate_answer`
const UPDATE_TIME_URL = `${functionBase}/convo_live_update_review_time`
const MARK_MASTERED_URL = `${functionBase}/convo_live_mark_word_mastered`

/** Anki's four answer buttons. */
export type Grade = 'again' | 'hard' | 'good' | 'easy'
export const GRADES: Grade[] = ['again', 'hard', 'good', 'easy']
export const GRADE_NAMES: Record<Grade, string> = { again: 'Again', hard: 'Hard', good: 'Good', easy: 'Easy' }

export interface AnswerEvaluation {
  fluent: boolean
  meaningful_usage: boolean
  improved_answer?: string
  feedback: string
}

export interface FsTimestampData {
  seconds: number
  nanoseconds: number
}

export interface EvaluationResult {
  success?: boolean
  evaluation: AnswerEvaluation
  grade?: Grade // the Anki button the reply mapped to
  nextReview: FsTimestampData
}

export interface EvaluateAnswerParams {
  docId: string
  language: Language
  answer: string
  hadDifficulty?: boolean
  generatedQuestion?: string
  requiresAlternative?: boolean
  targetWord?: string
}

export async function evaluateAnswer(
  params: EvaluateAnswerParams,
): Promise<EvaluationResult> {
  const body = {
    docId: params.docId,
    language: params.language,
    answer: params.answer,
    hadDifficulty: params.hadDifficulty ?? false,
    generatedQuestion: params.generatedQuestion,
    requiresAlternative: params.requiresAlternative,
    targetWord: params.targetWord,
  }
  console.log('[evaluateAnswer] request payload:', body)

  const response = await fetch(EVALUATE_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const err = await response.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(`Failed to evaluate answer: ${err.error || response.statusText}`)
  }
  const data = (await response.json()) as EvaluationResult
  console.log('[evaluateAnswer] response:', data)
  return data
}

export interface PreviewGradesResponse {
  options: Partial<Record<Grade, FsTimestampData>>
  serverNow?: FsTimestampData
}

export interface GradePreview {
  options: Partial<Record<Grade, Date>>
  asOf: Date
}

export function toGradePreview(res: PreviewGradesResponse, fallbackNow: Date = new Date()): GradePreview {
  const options = Object.fromEntries(
    Object.entries(res.options)
      .filter((e): e is [string, FsTimestampData] => e[1] != null)
      .map(([g, t]) => [g, new Timestamp(t.seconds, t.nanoseconds).toDate()]),
  ) as Partial<Record<Grade, Date>>
  const asOf = res.serverNow
    ? new Timestamp(res.serverNow.seconds, res.serverNow.nanoseconds).toDate()
    : fallbackNow
  return { options, asOf }
}

/** The due time each Anki button would give the word now, for the labels under the sentence. Writes nothing. */
export async function previewGrades(
  docId: string,
  language: Language,
): Promise<PreviewGradesResponse> {
  const body = { docId, language, preview: true }
  console.log('[previewGrades] request payload:', body)
  const response = await fetch(EVALUATE_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const err = await response.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(`Failed to preview grades: ${err.error || response.statusText}`)
  }
  const data = (await response.json()) as PreviewGradesResponse
  console.log('[previewGrades] response:', data)
  return data
}

/** Grade the word with one Anki button: scheduled the way Anki would, with no reply to grade. */
export async function gradeWord(
  docId: string,
  language: Language,
  grade: Grade,
): Promise<{ grade: Grade; nextReview: FsTimestampData; serverNow?: FsTimestampData }> {
  const body = { docId, language, grade }
  console.log('[gradeWord] request payload:', body)
  const response = await fetch(EVALUATE_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const err = await response.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(`Failed to grade the word: ${err.error || response.statusText}`)
  }
  const data = (await response.json()) as { grade: Grade; nextReview: FsTimestampData; serverNow?: FsTimestampData }
  console.log('[gradeWord] response:', data)
  return data
}

export async function markWordMastered(
  docId: string,
  language: Language,
  mastered = true,
): Promise<{ success: boolean }> {
  const body = { docId, language, mastered }
  console.log('[markWordMastered] request payload:', body)
  const response = await fetch(MARK_MASTERED_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const err = await response.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(`Failed to mark mastered: ${err.error || response.statusText}`)
  }
  return response.json()
}

/**
 * Set a word's due time. `learning: true` also puts it into Anki learning step 0, so it goes to the
 * front of the queue when it falls due (drawer "Schedule", "Unmark"). Without it only the due time
 * changes, like Anki's "Set due date" (the critique panel's date picker).
 */
export async function updateReviewTime(
  docId: string,
  language: Language,
  newReviewTime: string,
  learning = false,
): Promise<{ nextReview: FsTimestampData }> {
  const body = { docId, language, newReviewTime, learning }
  console.log('[updateReviewTime] request payload:', body)
  const response = await fetch(UPDATE_TIME_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!response.ok) {
    const err = await response.json().catch(() => ({ error: 'Unknown error' }))
    throw new Error(`Failed to update review time: ${err.error || response.statusText}`)
  }
  return response.json()
}
