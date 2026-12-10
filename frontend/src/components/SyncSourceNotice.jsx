import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import styles from './SyncSourceNotice.module.css'

// Shown to accounts still syncing from Last.fm, which stopped sharing plays
// with apps on 1 Dec 2026 unless the API key's owner pays for Pro. Without
// this, people on devices they rarely open would just see stats stop.
export default function SyncSourceNotice({ lastFmUser, onConnect, onLater, onNever }) {
  const [name, setName] = useState('')
  const [error, setError] = useState('')
  const [connecting, setConnecting] = useState(false)

  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onLater() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onLater])

  const connect = async () => {
    const value = name.trim()
    if (!value || connecting) return
    setConnecting(true)
    setError('')
    const err = await onConnect(value)
    setConnecting(false)
    if (err) setError(err)
  }

  return createPortal(
    <div className={styles.overlay} onClick={onLater}>
      <div
        className={styles.modal}
        role="dialog"
        aria-modal="true"
        aria-labelledby="sync-source-title"
        onClick={e => e.stopPropagation()}
      >
        <div className={styles.header}>
          <h2 id="sync-source-title" className={styles.heading}>Last.fm sync has stopped</h2>
          <button className={styles.close} onClick={onLater} aria-label="Close">✕</button>
        </div>

        <p className={styles.text}>
          Since 1 December 2026, Last.fm only shares plays with apps like this one if you pay
          for Last.fm Pro, so new plays from <strong>@{lastFmUser}</strong> aren't coming in.
          Everything already here is safe.
        </p>

        <p className={styles.subheading}>Switch to ListenBrainz. It's free.</p>
        <ol className={styles.steps}>
          <li>
            Create an account at <a href="https://listenbrainz.org" target="_blank" rel="noreferrer">listenbrainz.org</a> and
            verify your email. Plays are refused until you do.
          </li>
          <li>
            In Pear Desktop, open Plugins → Scrobbler → ListenBrainz, tick Enabled, paste your token
            from <a href="https://listenbrainz.org/settings/" target="_blank" rel="noreferrer">listenbrainz.org/settings</a>,
            then restart Pear.
          </li>
          <li>Enter your ListenBrainz username:</li>
        </ol>

        <div className={styles.inputRow}>
          <input
            type="text"
            placeholder="ListenBrainz username"
            value={name}
            onChange={e => { setName(e.target.value); setError('') }}
            onKeyDown={e => { if (e.key === 'Enter') connect() }}
            autoFocus
          />
          <button onClick={connect} disabled={!name.trim() || connecting}>
            {connecting ? 'Checking…' : 'Connect'}
          </button>
        </div>
        {error && <div className={styles.error}>{error}</div>}
        <p className={styles.note}>Missed plays since 1 December? Upload a Google Takeout from Add Data to fill them in.</p>

        <div className={styles.footer}>
          <button className={styles.link} onClick={onLater}>Remind me later</button>
          <button className={styles.link} onClick={onNever}>Don't show this again</button>
        </div>
      </div>
    </div>,
    document.body
  )
}
