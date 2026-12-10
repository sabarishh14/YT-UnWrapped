import { useState, useEffect, useRef, startTransition } from 'react' // <--- Add startTransition
import UploadPage from './pages/UploadPage.jsx'
import DashboardPage from './pages/DashboardPage.jsx'
import Navbar from './components/Navbar.jsx'
import SyncPill from './components/SyncPill.jsx'
import { auth, loginWithGoogle, logout } from './firebase.js'
import { onAuthStateChanged } from 'firebase/auth'
import SharedPage from './pages/SharedPage.jsx' // <--- Add this!

import SyncSourceNotice from './components/SyncSourceNotice.jsx'

import { apiFetch, subscribeServerStatus, wakeServer } from './api.js'

const NOTICE_HIDDEN_UNTIL = 'yt_lastfm_notice_hidden_until'
const REMIND_LATER_MS = 3 * 24 * 60 * 60 * 1000

export default function App() {
  const [analysisData, setAnalysisData] = useState(null)
  const [fileName, setFileName] = useState('')
  const [user, setUser] = useState(null) 
  const [lastFmUser, setLastFmUser] = useState(null)
  // Where new plays come from now that Last.fm wants Pro to share them.
  const [listenBrainzUser, setListenBrainzUser] = useState(() => localStorage.getItem('yt_listenbrainz') || '')
  // Set when a sync comes back saying Last.fm refused to share plays, so the
  // notice only shows when the account's sync has actually stopped.
  const [lastFmRefused, setLastFmRefused] = useState("") // the refused Last.fm username
  const [noticeDismissed, setNoticeDismissed] = useState(() => Date.now() < Number(localStorage.getItem(NOTICE_HIDDEN_UNTIL) || 0))
  const [isInitializing, setIsInitializing] = useState(true)
  const [isFetchingCloud, setIsFetchingCloud] = useState(false)
  const [progressMsg, setProgressMsg] = useState('') // The one we just added
  const [isSyncing, setIsSyncing] = useState(false)
  const [syncResult, setSyncResult] = useState('')
  // Guards against firing a second /api/analyze while one is still in
  // flight (e.g. the background silent sync and a manual "Sync Now" click
  // overlapping during a slow cold start) - a ref because it needs to be
  // read synchronously inside fetchCloudData, not just trigger a re-render.
  const syncInFlight = useRef(false)
  const syncAgain = useRef(false)
  const [serverStatus, setServerStatus] = useState('unknown')

  // Start waking the server as soon as the page opens, even on the login
  // screen, so it's already up by the time someone has signed in.
  useEffect(() => {
    const unsubscribe = subscribeServerStatus(setServerStatus)
    wakeServer()
    return unsubscribe
  }, [])

  // ── THE MISSING HASH STATE (Make sure this is here!) ──
  const [hash, setHash] = useState(window.location.hash);

  useEffect(() => {
    const handleHashChange = () => setHash(window.location.hash);
    window.addEventListener('hashchange', handleHashChange);
    return () => window.removeEventListener('hashchange', handleHashChange);
  }, []);
  // ──────────────────────────────────────────────────────

  // --- NEW: Global Progress Polling Effect ---
  // Polls for every sync (not just the full-screen one), so background
  // syncs show live progress in the SyncPill too. Waits until the server is
  // awake, since it has no progress to report before then.
  useEffect(() => {
    let pollId;
    if (isSyncing && user && serverStatus === 'ready') {
      const startTime = Date.now();
      pollId = setInterval(async () => {
        try {
          const res = await apiFetch('/api/progress');
          const data = await res.json();
          if (data.total > 0 && data.processed > 0) {
            const elapsedSec = (Date.now() - startTime) / 1000;
            const tracksPerSec = data.processed / elapsedSec;
            const remainingTracks = data.total - data.processed;
            const remainingSec = Math.round(remainingTracks / tracksPerSec);

            let etaStr = '';
            if (remainingSec > 60) {
              etaStr = `~${Math.floor(remainingSec / 60)}m ${remainingSec % 60}s remaining`;
            } else if (remainingSec > 0) {
              etaStr = `~${remainingSec}s remaining`;
            } else {
              etaStr = 'Almost done...';
            }
            setProgressMsg(`${data.message}\n(${data.processed} / ${data.total} tracks)\n${etaStr}`);
          } else if (data.total > 0) {
            setProgressMsg(`${data.message}\n(0 / ${data.total} tracks)\nCalculating time...`);
          } else if (data.message && data.message !== 'Idle') {
            setProgressMsg(data.message);
          }
        } catch (err) {}
      }, 1000);
    } else {
      setProgressMsg('');
    }
    return () => clearInterval(pollId);
  }, [isSyncing, user, serverStatus]);

  const syncResultTimer = useRef(null)
  const showSyncResult = (text) => {
    setSyncResult(text)
    clearTimeout(syncResultTimer.current)
    syncResultTimer.current = setTimeout(() => setSyncResult(''), 5000)
  }

  const saveLastFmToServer = (name) => {
    apiFetch('/api/settings', {
      method: 'POST',
      body: JSON.stringify({ lastfm_username: name })
    }).catch(err => console.error('Failed to save Last.fm username:', err))
  }

  // The Silent Refresh Engine
  const fetchCloudData = (lfm, silent = false) => {
    if (syncInFlight.current) {
      // A sync is already running (background or manual) - don't fire a
      // second overlapping /api/analyze. The backend also guards against
      // this now, but avoiding it here means no wasted request either.
      // Run once more afterwards, though: the caller just changed something
      // (fixed or hid a song) that the running sync started too early to see.
      syncAgain.current = true;
      return;
    }
    syncInFlight.current = true;
    setIsSyncing(true);

    if (!silent) {
      setIsFetchingCloud(true);
    } else {
      // NEW: Instant visual feedback so you know it's working!
      setFileName("Syncing changes...");
    }

    apiFetch('/api/analyze', {
      method: 'POST',
      body: JSON.stringify({
        entries: [],
        lastfm_username: lfm || "",
        quick_refresh: silent,
        tz: Intl.DateTimeFormat().resolvedOptions().timeZone
      })
    })
      .then(res => res.json())
      .then(data => {
        if (!data.error && data.months_available?.length > 0) {
          // NEW: startTransition tells React to paint the new heavy dashboard
          // in the background WITHOUT freezing the user's screen!
          startTransition(() => {
            setAnalysisData(data);
            const timeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
            const info = data.sync_info || {};
            if (!info.skipped) setLastFmRefused(info.lastfm_needs_pro ? (info.account || "") : "");
            let detail = '';
            if (info.skipped) detail = ' - another sync was already running';
            else if (info.error) detail = ` - ${info.error}`;
            else if (info.source) detail = ` - ${info.fetched} new from ${info.source}`;
            setFileName(`Synced ${timeStr}${detail}`);
            showSyncResult(`Synced${detail.replace(' - ', ' · ')}`);
          });
        } else if (data.error && silent) {
          // A silent background sync failed - don't blow away the dashboard
          // the user is already looking at, but don't pretend it worked either.
          console.error('Background sync failed:', data.error);
          setFileName(`Sync failed - showing last known data`);
          showSyncResult('Sync failed · showing last known data');
        }
      })
      .catch(err => {
        console.error('Sync request failed:', err);
        if (silent) {
          setFileName(`Sync failed - showing last known data`);
          showSyncResult('Sync failed · showing last known data');
        }
      })
      .finally(() => {
        setIsInitializing(false);
        if (!silent) setIsFetchingCloud(false);
        syncInFlight.current = false;
        setIsSyncing(false);
        if (syncAgain.current) {
          syncAgain.current = false;
          fetchCloudData(lfm, true);
        }
      })
  }

  useEffect(() => {
    const storedLastFm = localStorage.getItem('yt_lastfm')
    if (storedLastFm !== null) setLastFmUser(storedLastFm)

    const unsubscribe = onAuthStateChanged(auth, async (currentUser) => {
      setUser(currentUser);
      
      if (currentUser) {
        setIsFetchingCloud(true); // Show loading briefly while checking cache

        const awake = await wakeServer();
        if (!awake) {
          // Don't fall through to the upload screen, which would look like
          // this account has no data. The "can't reach server" screen shows.
          setIsFetchingCloud(false);
          setIsInitializing(false);
          return;
        }

        // The Last.fm username is saved per account on the server, so it
        // follows you across browsers/devices. Pull it down to keep the UI
        // accurate; if only this browser knows it, push it up so it's saved.
        apiFetch('/api/settings')
          .then(res => res.ok ? res.json() : null)
          .then(settings => {
            if (settings) {
              const lb = settings.listenbrainz_username || ''
              localStorage.setItem('yt_listenbrainz', lb)
              setListenBrainzUser(lb)
            }
            if (settings?.lastfm_username) {
              localStorage.setItem('yt_lastfm', settings.lastfm_username)
              setLastFmUser(settings.lastfm_username)
            } else if (storedLastFm) {
              saveLastFmToServer(storedLastFm)
            }
          })
          .catch(() => {})

        // 1. Try to load the instant mathematical cache first!
        apiFetch('/api/get_cache')
          .then(res => res.ok ? res.json() : Promise.reject('No cache'))
          .then(data => {
            if (!data.error && data.months_available) {
              // Saved stats are ready, so show them now and let the sync run
              // behind them. These update together so the upload screen can't
              // flash up between the loader leaving and the dashboard arriving.
              startTransition(() => {
                setAnalysisData(data);
                setFileName(`Offline Cache (Syncing new tracks...)`);
                setIsFetchingCloud(false);
                setIsInitializing(false);
              });

              // 2. Silently sync Last.fm in the background!
              fetchCloudData(storedLastFm, true);
            } else {
              throw new Error("Invalid cache");
            }
          })
          .catch(() => {
            // 3. If no cache exists (first time login), do a normal, loud boot
            fetchCloudData(storedLastFm, false);
          });

      } else {
        // User is logged out
        setLastFmRefused("");
        setAnalysisData(null);
        setFileName('');
        setIsInitializing(false);
      }
    });

    return () => unsubscribe();
  }, [])

  const handleAnalysisComplete = (data, name) => {
    setAnalysisData(data)
    setFileName(name)
  }

  // Resolves to an error message, or null once saved. The server checks the
  // account exists, so a typo is caught here rather than as a failed sync.
  const handleSaveListenBrainz = async (name) => {
    try {
      const res = await apiFetch('/api/settings', {
        method: 'POST',
        body: JSON.stringify({ listenbrainz_username: name })
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) return data.error || "Couldn't save that. Try again."
    } catch {
      return "Couldn't reach the server. Try again."
    }
    localStorage.setItem('yt_listenbrainz', name)
    setListenBrainzUser(name)
    return null
  }

  const showLastFmNotice = Boolean(user && lastFmRefused && !listenBrainzUser && !noticeDismissed)

  const hideLastFmNotice = (ms) => {
    localStorage.setItem(NOTICE_HIDDEN_UNTIL, String(Date.now() + ms))
    setNoticeDismissed(true)
  }

  // Connecting from the notice also pulls in the new plays straight away.
  const connectFromNotice = async (name) => {
    const err = await handleSaveListenBrainz(name)
    if (!err) fetchCloudData(lastFmUser, true)
    return err
  }

  const handleGoBack = () => setAnalysisData(null)

  const handleClearData = async () => {
    if (!user) return
    const confirmed = window.confirm("Are you sure you want to permanently delete all your saved listening history from the cloud?")
    if (!confirmed) return

    try {
      await apiFetch('/api/clear', { method: 'POST' })
      // Clear local state so they drop back to the upload screen
      setAnalysisData(null)
      setFileName('')
    } catch (err) {
      console.error("Failed to clear data:", err)
      alert("Something went wrong while clearing your data.")
    }
  }

  const handleLogout = async () => {
    await logout()
    setAnalysisData(null)
    setFileName('')
  }

  // ── HIJACK RENDER: IF IT'S A SHARED LINK, BYPASS EVERYTHING! ──
  if (hash.startsWith('#/share/')) {
    const token = hash.replace('#/share/', '').split('?')[0];
    return <SharedPage token={token} waking={serverStatus === 'waking'} />;
  }

  if (isInitializing || isFetchingCloud) {
    const waking = serverStatus === 'waking';
    const msgParts = waking ? [] : progressMsg.split('\n');
    const mainText = waking
      ? "Waking up the server"
      : msgParts[0] || (isFetchingCloud && serverStatus === 'ready' ? "Loading your stats..." : "Starting up...");
    const progressText = msgParts[1] || '';
    const etaText = msgParts[2] || '';

    return (
      <div style={{ position: 'fixed', inset: 0, zIndex: 9999, display: 'flex', alignItems: 'center', justifyContent: 'center', background: '#030303', backdropFilter: 'blur(20px)', overflow: 'hidden' }}>
        {/* Ambient Orb */}
        <div style={{ position: 'absolute', width: '70vw', height: '70vh', background: 'radial-gradient(circle, rgba(255, 0, 0, 0.2) 0%, transparent 65%)', filter: 'blur(90px)', pointerEvents: 'none', animation: 'pulseOrbApp 4s ease-in-out infinite alternate' }} />
        
        {/* Content */}
        <div style={{ position: 'relative', zIndex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', textAlign: 'center', gap: '36px' }}>
          <div style={{ animation: 'floatApp 3s ease-in-out infinite', filter: 'drop-shadow(0 0 30px rgba(255, 0, 0, 0.3))' }}>
            <svg width="80" height="80" viewBox="0 0 56 56" fill="none">
              <circle cx="28" cy="28" r="28" fill="#FF0000" opacity="0.12"/>
              <circle cx="28" cy="28" r="20" fill="#FF0000" opacity="0.18"/>
              <circle cx="28" cy="28" r="13" fill="#FF0000"/>
              <circle cx="28" cy="28" r="5.5" fill="white"/>
              <circle cx="28" cy="28" r="2.5" fill="#FF0000"/>
            </svg>
          </div>
          <h2 style={{ fontSize: 'clamp(32px, 6vw, 48px)', fontWeight: 800, letterSpacing: '-1.5px', background: 'linear-gradient(90deg, #ffffff 20%, #ffb3b3 40%, #ff3333 60%, #ffffff 80%)', backgroundSize: '200% auto', color: 'white', WebkitBackgroundClip: 'text', WebkitTextFillColor: 'transparent', animation: 'shineApp 3s linear infinite', padding: '0 10px' }}>
            {mainText}
          </h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
            {progressText && <p style={{ fontFamily: 'monospace', fontSize: '16px', color: '#aaa', letterSpacing: '1.5px' }}>{progressText}</p>}
            {etaText && <p style={{ fontSize: '20px', fontWeight: 600, color: '#ff3333', letterSpacing: '-0.5px', textShadow: '0 0 20px rgba(255, 0, 0, 0.4)' }}>{etaText}</p>}
            {waking && (
              <p style={{ fontSize: '15px', color: '#aaa', maxWidth: '340px', lineHeight: '1.5', padding: '0 16px' }}>
                The free server sleeps when no one's using it. It usually wakes within a minute.
              </p>
            )}
          </div>
        </div>
        <style>{`
          @keyframes pulseOrbApp { 0% { transform: scale(0.8) translateY(5%); opacity: 0.6; } 100% { transform: scale(1.2) translateY(-5%); opacity: 1; } }
          @keyframes floatApp { 0%, 100% { transform: translateY(0) scale(1); filter: drop-shadow(0 0 30px rgba(255, 0, 0, 0.3)); } 50% { transform: translateY(-12px) scale(1.05); filter: drop-shadow(0 0 50px rgba(255, 0, 0, 0.6)); } }
          @keyframes shineApp { to { background-position: 200% center; } }
        `}</style>
      </div>
    )
  }

  // ── Show Login Screen if not authenticated ──
  if (!user) {
    return (
      <div style={{
        minHeight: '100vh',
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        justifyContent: 'center',
        position: 'relative',
        overflow: 'hidden',
        padding: '20px'
      }}>
        {/* Ambient glowing orb matching your global background */}
        <div style={{
          position: 'absolute',
          width: '60vw',
          height: '60vh',
          background: 'radial-gradient(circle, rgba(255, 0, 0, 0.12) 0%, transparent 60%)',
          filter: 'blur(80px)',
          pointerEvents: 'none',
          zIndex: 0
        }} />

        {/* Glassmorphic Login Card */}
        <div style={{
          zIndex: 1,
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          gap: '32px',
          textAlign: 'center',
          padding: '48px 40px',
          background: 'rgba(255, 255, 255, 0.02)',
          border: '1px solid rgba(255, 255, 255, 0.05)',
          backdropFilter: 'blur(20px)',
          WebkitBackdropFilter: 'blur(20px)',
          borderRadius: '32px',
          boxShadow: '0 16px 40px rgba(0, 0, 0, 0.4)',
          maxWidth: '420px',
          width: '100%'
        }}>
          {/* Animated Logo Ring */}
          <div style={{ filter: 'drop-shadow(0 0 24px rgba(255,0,0,0.3))' }}>
            <svg width="64" height="64" viewBox="0 0 56 56" fill="none">
              <circle cx="28" cy="28" r="28" fill="#FF0000" opacity="0.12"/>
              <circle cx="28" cy="28" r="20" fill="#FF0000" opacity="0.18"/>
              <circle cx="28" cy="28" r="13" fill="#FF0000"/>
              <circle cx="28" cy="28" r="5.5" fill="white"/>
              <circle cx="28" cy="28" r="2.5" fill="#FF0000"/>
            </svg>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
            <h1 style={{
              fontSize: 'clamp(28px, 6vw, 36px)',
              fontWeight: 800,
              letterSpacing: '-1px',
              margin: 0,
              background: 'linear-gradient(90deg, #ffffff, #ffb3b3)',
              WebkitBackgroundClip: 'text',
              WebkitTextFillColor: 'transparent',
              lineHeight: 1.1
            }}>
              YT Music Unwrapped
            </h1>
            <p style={{ 
              color: 'var(--text-secondary)', 
              fontSize: '15px', 
              margin: '0 auto', 
              maxWidth: '280px', 
              lineHeight: '1.5' 
            }}>
              Sign in to analyze your history and sync your data securely.
            </p>
          </div>

          <button
            onClick={loginWithGoogle}
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              gap: '12px',
              width: '100%',
              padding: '14px 28px',
              fontSize: '15px',
              fontWeight: 600,
              color: 'var(--text-primary)',
              background: 'rgba(255, 255, 255, 0.04)',
              border: '1px solid rgba(255, 255, 255, 0.1)',
              borderRadius: '100px',
              cursor: 'pointer',
              transition: 'all 0.2s ease',
              boxShadow: '0 4px 12px rgba(0,0,0,0.2)'
            }}
            onMouseEnter={(e) => {
              e.currentTarget.style.background = 'rgba(255, 255, 255, 0.08)';
              e.currentTarget.style.borderColor = 'rgba(255, 255, 255, 0.2)';
              e.currentTarget.style.transform = 'translateY(-2px)';
            }}
            onMouseLeave={(e) => {
              e.currentTarget.style.background = 'rgba(255, 255, 255, 0.04)';
              e.currentTarget.style.borderColor = 'rgba(255, 255, 255, 0.1)';
              e.currentTarget.style.transform = 'translateY(0)';
            }}
          >
            {/* Google "G" Logo SVG */}
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
              <path d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z" fill="#4285F4"/>
              <path d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z" fill="#34A853"/>
              <path d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z" fill="#FBBC05"/>
              <path d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z" fill="#EA4335"/>
            </svg>
            Continue with Google
          </button>
        </div>
      </div>
    )
  }

  if (serverStatus === 'down' && !analysisData) {
    return (
      <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: '16px', padding: '24px', textAlign: 'center' }}>
        <h2 style={{ fontSize: 'clamp(26px, 5vw, 36px)', fontWeight: 800, letterSpacing: '-1px', color: 'white' }}>Can't reach the server</h2>
        <p style={{ color: 'var(--text-secondary)', fontSize: '15px', maxWidth: '340px', lineHeight: '1.5' }}>
          Your data is safe. The server didn't respond in time, so give it a minute and try again.
        </p>
        <button
          onClick={() => window.location.reload()}
          style={{ marginTop: '8px', padding: '12px 28px', borderRadius: '100px', border: 'none', background: 'var(--yt-red)', color: 'white', fontSize: '15px', fontWeight: 700, cursor: 'pointer' }}
        >
          Try again
        </button>
      </div>
    )
  }

  return (
    <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column' }}>
      
      <Navbar
        onGoBack={analysisData ? handleGoBack : null}
        onClear={user ? handleClearData : null}
        onLogout={user ? handleLogout : null}
        fileName={fileName}
        onRefresh={() => user && fetchCloudData(lastFmUser, false)}
        isSyncing={isSyncing}
        lastFmUser={lastFmUser}
        listenBrainzUser={listenBrainzUser}
      />
      
      <main style={{ flex: 1 }}>
        {!analysisData
          ? <UploadPage 
              onAnalysisComplete={handleAnalysisComplete}
              serverWaking={serverStatus === 'waking'}
              lastFmUser={lastFmUser}
              listenBrainzUser={listenBrainzUser}
              onSaveListenBrainz={handleSaveListenBrainz}
            />
          : <DashboardPage 
              data={analysisData} 
              onRefresh={() => user && fetchCloudData(lastFmUser, true)}
            />
        }
      </main>

      <SyncPill waking={serverStatus === 'waking'} syncing={isSyncing} progressMsg={progressMsg} result={syncResult} />

      {showLastFmNotice && (
        <SyncSourceNotice
          lastFmUser={lastFmRefused}
          onConnect={connectFromNotice}
          onLater={() => hideLastFmNotice(REMIND_LATER_MS)}
          onNever={() => hideLastFmNotice(100 * 365 * 24 * 60 * 60 * 1000)}
        />
      )}

    </div>
  )
}