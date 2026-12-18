import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '@/lib/apiClient';
import styles from './launchPanels.module.css';

const YT_ERRORS = {
  expired: 'The connection link expired. Please try again.',
  missing_code: 'Google didn’t send back an authorization code. Please try again.',
  unknown_streamer: 'We couldn’t find your Kazumee account. Sign out and back in, then retry.',
  scope_denied: 'Kazumee needs permission to read your live chat. Please allow it on the Google screen.',
  no_channel: 'That Google account doesn’t have a YouTube channel. Pick the account that owns your channel.',
  exchange_failed: 'Google rejected the connection. Please try again in a minute.',
};

function YouTubeLogo() {
  return (
    <svg width="22" height="16" viewBox="0 0 22 16" aria-hidden="true">
      <path fill="#fff" d="M9 11.5V4.5L15 8l-6 3.5z" />
    </svg>
  );
}

function timeAgo(iso) {
  if (!iso) return null;
  const secs = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  return `${Math.floor(secs / 3600)}h ago`;
}

/**
 * "Connect YouTube" — OAuth once, then Kazumee finds every live stream's chat automatically.
 * Reads ?youtube=connected|cancelled|error&reason=... set by the backend callback.
 */
export default function PlatformConnections({ initialResult }) {
  const [loading, setLoading] = useState(true);
  const [youtube, setYoutube] = useState(null);
  const [available, setAvailable] = useState(true);
  const [busy, setBusy] = useState(false);
  const [banner, setBanner] = useState(() => {
    if (!initialResult?.youtube) return null;
    if (initialResult.youtube === 'connected') return { kind: 'ok', text: 'YouTube connected! Go live and Kazumee will start watching your chat within a minute.' };
    if (initialResult.youtube === 'cancelled') return { kind: 'warn', text: 'Connection cancelled — no changes made.' };
    return { kind: 'err', text: YT_ERRORS[initialResult.reason] || 'Something went wrong connecting YouTube. Please try again.' };
  });

  const load = useCallback(async () => {
    try {
      const res = await apiFetch('/api/platforms');
      if (!res.ok) throw new Error(`status ${res.status}`);
      const data = await res.json();
      setAvailable(data.youtube_available !== false);
      setYoutube((data.connections || []).find((c) => c.platform === 'youtube') || null);
    } catch (err) {
      console.error('Failed to load connections', err);
      setBanner({ kind: 'err', text: 'Couldn’t load your connections. Refresh to try again.' });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const id = setInterval(load, 20000); // keep LIVE badge fresh while the page is open
    return () => clearInterval(id);
  }, [load]);

  const connect = async () => {
    setBusy(true);
    try {
      const res = await apiFetch('/api/platforms/youtube/connect');
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.url) throw new Error(data.detail || 'Could not start YouTube connection');
      window.location.assign(data.url);
    } catch (err) {
      setBanner({ kind: 'err', text: err.message });
      setBusy(false);
    }
  };

  const disconnect = async () => {
    if (!window.confirm('Disconnect YouTube? Kazumee will stop auto-clipping from your chat until you reconnect.')) return;
    setBusy(true);
    try {
      const res = await apiFetch('/api/platforms/youtube', { method: 'DELETE' });
      if (!res.ok) throw new Error('Disconnect failed');
      setYoutube(null);
      setBanner({ kind: 'warn', text: 'YouTube disconnected.' });
    } catch (err) {
      setBanner({ kind: 'err', text: err.message });
    } finally {
      setBusy(false);
    }
  };

  let statusPill = null;
  if (youtube) {
    if (youtube.needs_reauth) {
      statusPill = <span className={`${styles.pill} ${styles.pillWarn}`}>Reconnect needed</span>;
    } else if (youtube.is_live) {
      statusPill = <span className={`${styles.pill} ${styles.pillLive}`}><span className={`${styles.dot} ${styles.dotPulse}`} />LIVE · watching chat</span>;
    } else {
      statusPill = <span className={`${styles.pill} ${styles.pillOk}`}><span className={styles.dot} />Connected · waiting for stream</span>;
    }
  }

  return (
    <div className={styles.panel}>
      <h2>Connections</h2>
      <p className={styles.lead}>
        Connect your channel once. Every time you go live, Kazumee finds your stream, reads chat, and clips the hype — no setup per stream.
      </p>

      {banner && (
        <div className={`${styles.banner} ${banner.kind === 'ok' ? styles.bannerOk : banner.kind === 'warn' ? styles.bannerWarn : styles.bannerErr}`}>
          {banner.text}
        </div>
      )}

      <div className={styles.card}>
        <div className={styles.row}>
          <div className={styles.identity}>
            {youtube?.channel_thumbnail ? (
              <img src={youtube.channel_thumbnail} alt="" className={styles.avatar} referrerPolicy="no-referrer" />
            ) : (
              <div className={styles.platformIcon}><YouTubeLogo /></div>
            )}
            <div style={{ minWidth: 0 }}>
              <p className={styles.title}>{youtube ? youtube.channel_title || 'YouTube channel' : 'YouTube'}</p>
              <p className={styles.sub}>
                {loading
                  ? 'Checking…'
                  : youtube
                    ? youtube.is_live && youtube.broadcast_title
                      ? `Streaming: ${youtube.broadcast_title}`
                      : youtube.needs_reauth
                        ? 'Google access expired or was revoked'
                        : 'Kazumee checks for a live stream every minute'
                    : 'Not connected'}
              </p>
            </div>
          </div>

          <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
            {statusPill}
            {!loading && (!youtube || youtube.needs_reauth) && (
              <button className={`${styles.btn} ${styles.btnYoutube}`} onClick={connect} disabled={busy || !available}>
                <YouTubeLogo /> {busy ? 'Opening Google…' : youtube ? 'Reconnect YouTube' : 'Connect YouTube'}
              </button>
            )}
            {!loading && youtube && (
              <button className={`${styles.btn} ${styles.btnGhost}`} onClick={disconnect} disabled={busy}>
                Disconnect
              </button>
            )}
          </div>
        </div>

        {!available && (
          <p className={styles.muted}>YouTube connection isn’t switched on for this server yet.</p>
        )}
        {youtube?.last_error === 'quotaExceeded' && (
          <div className={`${styles.banner} ${styles.bannerWarn}`}>
            YouTube’s API limit was hit, so chat reading is paused for a few minutes. Clips will resume automatically.
          </div>
        )}
        {youtube?.is_live && youtube.last_polled_at && (
          <p className={styles.muted}>Last chat check {timeAgo(youtube.last_polled_at)}</p>
        )}
      </div>

      <div className={styles.card}>
        <p className={styles.title}>How auto-clipping works</p>
        <ol className={styles.steps}>
          <li>Connect YouTube above (one time).</li>
          <li>Keep the Kazumee Agent running on your streaming PC with OBS open (see the Agent Token tab).</li>
          <li>Go live. When chat explodes, Kazumee tells your agent to save the last moments from OBS.</li>
          <li>The clip lands on your dashboard automatically — no refresh needed.</li>
        </ol>
      </div>
    </div>
  );
}
