import { useRef, useState, type MouseEvent } from 'react'
import type { Language } from '../types'
import { isCjk, lookupAt, type Lookup } from '../services/dict'

/**
 * Renders text with every CJK character tappable -> dictionary pop-out (jyutping/pinyin + definition,
 * tone-colored). Optional `onWordTap(i)` gets the looked-up character's index, so the caller can decide
 * whether it counts (the struggle face only rises for a lookup of the target word).
 * Used for both the generated question and the graded suggested answer.
 *
 * A character is about 20 CSS px, roughly 3 mm on a phone, and a thumb tends to land a little right of where
 * you aim, so taps kept opening the next character. Three things answer that. The character comes from the
 * spot the finger touched (elementFromPoint at pointerdown), not the click target, which Chrome's tap
 * adjustment can move. The looked-up characters are highlighted, so a miss shows. And ‹ › in the pop-out step
 * to the neighboring character. The characters carry no :active style, because Chrome counts any element with
 * one as a tap-adjustment target (NodeRespondsToTapGesture in touch_adjustment.cc).
 */
export default function TappableText({
  text,
  language,
  onWordTap,
}: {
  text: string
  language: Language
  onWordTap?: (i: number) => void
}) {
  const [lookup, setLookup] = useState<Lookup | null>(null)
  const [loading, setLoading] = useState(false)
  const [picked, setPicked] = useState<{ at: number; len: number } | null>(null)
  const touch = useRef<{ x: number; y: number } | null>(null)
  const seq = useRef(0) // the newest lookup wins; a slow earlier one can't overwrite it

  const show = async (i: number) => {
    const n = ++seq.current
    onWordTap?.(i)
    setPicked({ at: i, len: 1 })
    setLookup(null)
    setLoading(true)
    try {
      const r = await lookupAt(text, i, language)
      if (n !== seq.current) return
      setLookup(r ?? { word: text[i], reading: [], def: '(no dictionary entry)' })
      setPicked({ at: i, len: r ? r.word.length : 1 })
    } catch (err) {
      if (n !== seq.current) return
      console.error('[dict] lookup failed:', err)
      setLookup({ word: text[i], reading: [], def: '(dictionary unavailable)' })
    } finally {
      if (n === seq.current) setLoading(false)
    }
  }

  // The character under the spot the finger touched. The click target is only the fallback (a mouse click).
  const indexAt = (e: MouseEvent): number | null => {
    const p = touch.current
    touch.current = null
    const under = p ? document.elementFromPoint(p.x, p.y)?.closest('[data-i]') : null
    const el = (under ?? (e.target as Element).closest('[data-i]')) as HTMLElement | null
    const i = el ? Number(el.dataset.i) : NaN
    return Number.isInteger(i) && i >= 0 && i < text.length && isCjk(text[i]) ? i : null
  }

  const step = (dir: -1 | 1) => {
    if (!picked) return
    let i = picked.at + dir
    while (i >= 0 && i < text.length && !isCjk(text[i])) i += dir
    if (i >= 0 && i < text.length) void show(i)
  }

  const dismiss = () => {
    seq.current++
    setLookup(null)
    setLoading(false)
    setPicked(null)
  }

  const open = lookup !== null || loading
  return (
    <>
      <span
        onPointerDown={(e) => {
          touch.current = { x: e.clientX, y: e.clientY }
        }}
        onClick={(e) => {
          const i = indexAt(e)
          if (i !== null) void show(i)
        }}
      >
        {text.split('').map((ch, i) =>
          isCjk(ch) ? (
            <span
              key={i}
              data-i={i}
              className={open && picked && i >= picked.at && i < picked.at + picked.len ? 'tap-char picked' : 'tap-char'}
            >
              {ch}
            </span>
          ) : (
            <span key={i}>{ch}</span>
          ),
        )}
      </span>
      {open && (
        <div className="dict-pop" onClick={dismiss} title="Tap to dismiss">
          <span className="dict-steps">
            <button
              type="button"
              className="dict-step"
              aria-label="Previous character"
              onClick={(e) => {
                e.stopPropagation()
                step(-1)
              }}
            >
              ‹
            </button>
            <button
              type="button"
              className="dict-step"
              aria-label="Next character"
              onClick={(e) => {
                e.stopPropagation()
                step(1)
              }}
            >
              ›
            </button>
          </span>
          {loading ? (
            <span className="dict-loading">looking up…</span>
          ) : (
            lookup && (
              <>
                <span className="dict-word chinese-text">{lookup.word}</span>
                {lookup.reading.length > 0 && (
                  <span className="dict-roman">
                    {lookup.reading.map((seg, k) => (
                      <span key={k} style={{ color: seg.color }}>
                        {k > 0 ? ' ' : ''}
                        {seg.text}
                      </span>
                    ))}
                  </span>
                )}
                <span className="dict-def">{lookup.def}</span>
              </>
            )
          )}
        </div>
      )}
    </>
  )
}
