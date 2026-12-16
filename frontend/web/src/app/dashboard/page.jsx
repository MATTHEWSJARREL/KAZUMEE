'use client';

import { useEffect, useState, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { Home, Video, TrendingUp, Settings, LogOut, Bell, Search, MoreVertical } from 'lucide-react';
import { useMomentWebSocket } from '@/hooks/useMomentWebSocket';
import { useAgentStatus } from '@/hooks/useAgentStatus';
import { apiFetch, getAuthToken } from '@/lib/apiClient';
import styles from './dashboard.module.css';

function humanizeSeconds(totalSeconds) {
  const secs = Math.max(0, Math.floor(totalSeconds || 0));
  if (secs < 60) return `${secs}s`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h`;
  return `${Math.floor(secs / 86400)}d`;
}

export default function Dashboard() {
  const navigate = useNavigate();
  const [clips, setClips] = useState([]);
  const [momentStatus, setMomentStatus] = useState(null);
  const [loading, setLoading] = useState(true);
  const [streamerName, setStreamerName] = useState('');
  const [streamerEmail, setStreamerEmail] = useState('');
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [currentDate, setCurrentDate] = useState('');
  const [wsConnected, setWsConnected] = useState(false);
  const [clipping, setClipping] = useState(false);
  const [youtube, setYoutube] = useState(null);   // { connected, is_live, needs_reauth, channel_title }
  const [notice, setNotice] = useState(null);     // { kind: 'clip'|'quota'|'error'|'info', text }
  const [usage, setUsage] = useState(null);       // this month's clip usage vs plan
  const { agentStatus } = useAgentStatus();

  const showNotice = useCallback((kind, text, ms = 6000) => {
    setNotice({ kind, text });
    if (ms) setTimeout(() => setNotice((n) => (n && n.text === text ? null : n)), ms);
  }, []);

  // Manually trigger a clip capture on the streamer's PC
  const handleClipNow = async () => {
    setClipping(true);
    try {
      const res = await apiFetch('/api/moments/capture', { method: 'POST' });
      const data = await res.json().catch(() => ({}));

      if (res.status === 402) {
        showNotice('quota', data?.detail?.message || "You've used all your clips this month. Upgrade to keep clipping.", 0);
      } else if (data.status === 'success') {
        showNotice('info', 'Clip command sent — your agent is capturing. It will appear below in a few seconds.');
      } else if (data.status === 'agent_offline') {
        showNotice('error', 'Your Kazumee Agent is offline. Open KazumeeAgent on your streaming PC, then try again.');
      } else {
        showNotice('error', data.message || data.detail || 'Clip capture failed');
      }
    } catch (err) {
      console.error('Clip capture error:', err);
      showNotice('error', 'Failed to send clip command. Check your connection.');
    } finally {
      setClipping(false);
    }
  };

  // Handle real-time moment detection via WebSocket
  const handleMomentDetected = useCallback((momentData) => {
    // Refresh clips and status when moment is detected
    fetchClipsAndStatus();
  }, []);

  const handleStatusUpdate = useCallback((statusData) => {
    // Update moment status in real-time
    setMomentStatus(prev => ({
      ...prev,
      ...statusData
    }));
  }, []);

  // Live refresh: new clips / quota notices arrive over the authenticated socket
  const handleLiveEvent = useCallback((message) => {
    if (message.type === 'clip_created') {
      fetchClipsAndStatus();
      showNotice('clip', message.data?.source === 'manual' ? 'New clip captured 🎬' : 'Kazumee caught a moment — new clip added 🎬');
    } else if (message.type === 'quota_reached') {
      showNotice('quota', "You've hit this month's clip limit, so Kazumee paused auto-clipping. Upgrade to keep clipping.", 0);
    }
  }, [showNotice]);

  const { isConnected } = useMomentWebSocket(handleMomentDetected, handleStatusUpdate, handleLiveEvent);

  useEffect(() => {
    setWsConnected(isConnected);
  }, [isConnected]);

  // Fetch clips and status (used both on init and when moments detected)
  const fetchClipsAndStatus = useCallback(async () => {
    try {
      // Fetch status
      const statusRes = await apiFetch('/api/moments/status');
      if (statusRes.ok) {
        const statusData = await statusRes.json();
        setMomentStatus(statusData.detector);
      }

      try {
        const platRes = await apiFetch('/api/platforms');
        if (platRes.ok) {
          const plat = await platRes.json();
          const yt = (plat.connections || []).find((c) => c.platform === 'youtube');
          setYoutube(yt ? { ...yt, connected: true } : { connected: false });
        }
      } catch (err) {
        console.warn('Failed to fetch platform status:', err);
      }

      try {
        const billRes = await apiFetch('/api/billing');
        if (billRes.ok) setUsage((await billRes.json()).usage);
      } catch (err) {
        console.warn('Failed to fetch usage:', err);
      }

      const clipsToShow = [];

      // Fetch all clips from /api/clips/ endpoint with error handling
      try {
        const allClipsRes = await apiFetch('/api/clips/?limit=50');

        // Handle 403 Forbidden - viewer trying to access streamer features
        if (allClipsRes.status === 403) {
          const errorData = await allClipsRes.json();
          if (errorData.detail?.includes('streamer')) {
            // This is expected - show friendly message to viewers
            setClips([]);
            setLoading(false);
            return;
          }
        }

        if (allClipsRes.ok) {
          const allClipsData = await allClipsRes.json();
          console.log('✅ All clips fetched:', allClipsData.clips?.length || 0);

          // Transform and show all clips
          if (allClipsData.clips && Array.isArray(allClipsData.clips)) {
            clipsToShow.push(...allClipsData.clips.map(clip => ({
              id: clip.id,
              title: clip.title || 'Untitled Clip',
              description: clip.description || 'Auto-generated clip',
              views: 0,
              timestamp: new Date(clip.created_at).toLocaleString(),
              duration: clip.duration_seconds ? `${Math.round(clip.duration_seconds)}s` : '—',
              durationSeconds: clip.duration_seconds || 0,
              createdAt: clip.created_at,
              requestedBy: clip.requested_by_type,
              status: clip.status || 'pending'
            })));
          }
        } else {
          console.warn('All clips fetch returned:', allClipsRes.status);
        }
      } catch (err) {
        console.warn('Failed to fetch clips:', err);
      }

      setClips(clipsToShow);
    } catch (error) {
      console.error('Failed to fetch data:', error);
    }
  }, []);

  useEffect(() => {
    const token = getAuthToken();
    const role = localStorage.getItem('userRole');

    console.log('Dashboard auth check:', { token, role });

    if (!token || role !== 'streamer') {
      console.log('❌ Auth failed, redirecting to /auth');
      navigate('/auth', { replace: true });
      return;
    }

    console.log('✓ Auth valid, loading dashboard');
    setIsAuthenticated(true);

    // Set real date
    const now = new Date();
    const options = { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' };
    setCurrentDate(now.toLocaleDateString('en-US', options));

    const name = localStorage.getItem('streamerName') || 'Streamer';
    const email = localStorage.getItem('streamerEmail') || 'streamer@email.com';
    setStreamerName(name);
    setStreamerEmail(email);

    // Initial fetch
    fetchClipsAndStatus().finally(() => setLoading(false));
  }, [fetchClipsAndStatus, navigate]);

  if (!isAuthenticated || loading) {
    return <div className={styles.loadingContainer}>Loading...</div>;
  }

  const initials = streamerName?.split(' ').map(n => n[0]).join('').toUpperCase() || 'ST';

  const timedClips = clips.filter((c) => c.durationSeconds > 0);
  const avgClipLength = timedClips.length
    ? `${(timedClips.reduce((sum, c) => sum + c.durationSeconds, 0) / timedClips.length).toFixed(1)}s`
    : '—';

  const activity = [
    ...(youtube?.is_live ? [{ key: 'live', label: 'Live on YouTube — watching chat', when: 'Now' }] : []),
    ...clips
      .filter((c) => c.createdAt)
      .slice(0, youtube?.is_live ? 2 : 3)
      .map((c) => ({
        key: `clip-${c.id}`,
        label: c.requestedBy === 'ai' ? 'Moment auto-clipped' : 'Clip captured',
        when: `${humanizeSeconds((Date.now() - new Date(c.createdAt).getTime()) / 1000)} ago`,
      })),
  ];

  return (
    <div className={styles.dashboard}>
      <div className={styles.stars}></div>

      {/* Sidebar - Left */}
      <aside className={styles.sidebar}>
        <div className={styles.logoContainer}>
          <img src="/logo.png" alt="Kazumee" className={styles.logo} />
        </div>

        <nav className={styles.navMenu}>
          <a href="/dashboard" className={`${styles.navItem} ${styles.active}`}>
            <Home size={20} />
            <span>Dashboard</span>
          </a>
          <a href="/clips" className={styles.navItem}>
            <Video size={20} />
            <span>Clips</span>
          </a>
          <a href="/analytics" className={styles.navItem}>
            <TrendingUp size={20} />
            <span>Analytics</span>
          </a>
        </nav>

        <div className={styles.sidebarBottom}>
          <a href="/settings" className={styles.navItem}>
            <Settings size={20} />
            <span>Settings</span>
          </a>
          <button
            className={styles.logoutBtn}
            onClick={() => {
              localStorage.clear();
              navigate('/', { replace: true });
            }}
          >
            <LogOut size={20} />
            <span>Logout</span>
          </button>
        </div>
      </aside>

      {/* Main Area */}
      <div className={styles.mainArea}>
        {/* Top Bar - Redesigned */}
        <header className={styles.topBar}>
          <div className={styles.topBarLeft}>
            <div className={styles.dateDisplay}>{currentDate}</div>
            <div className={styles.tagline}>Stream better with Kazumee</div>
          </div>

          <div className={styles.topBarRight}>
            <div className={styles.searchCard}>
              <Search size={18} />
              <input type="text" placeholder="Search clips..." />
            </div>
            {/* WebSocket connection indicator */}
            <div title={wsConnected ? 'Live connection active' : 'Connecting...'} style={{
              width: '12px',
              height: '12px',
              borderRadius: '50%',
              backgroundColor: wsConnected ? '#10b981' : '#f59e0b',
              animation: wsConnected ? 'none' : 'pulse 2s infinite',
              cursor: 'help'
            }}>
            </div>
            <button className={styles.notifBtn}>
              <Bell size={20} />
            </button>
            <div className={styles.userNav}>
              <div className={styles.avatarBg}>{initials}</div>
              <div className={styles.userInfo}>
                <div>{streamerName}</div>
              </div>
            </div>
          </div>
        </header>

        {/* Content Area - Creates the "U" shape */}
        <div className={styles.contentWrapper}>
          {/* Main Content */}
          <div className={styles.mainContent}>
            {/* Heading */}
            <div className={styles.heading}>
              <div>
                <h1>Dashboard</h1>
              </div>
              <div style={{ display: 'flex', gap: '12px', alignItems: 'center' }}>
                {agentStatus && (
                  <span style={{
                    fontSize: '13px',
                    fontWeight: '500',
                    color: agentStatus === 'online' ? '#10b981' : '#f59e0b'
                  }}>
                    {agentStatus === 'online' ? '✓ Agent Online' : '⚠️ Agent Offline'}
                  </span>
                )}
                <button
                  className={styles.newBtn}
                  onClick={handleClipNow}
                  disabled={clipping}
                  style={{
                    opacity: clipping ? 0.6 : 1,
                    backgroundColor: '#9333ea',
                    fontWeight: '600'
                  }}
                  title="Manually trigger a clip capture on your stream"
                >
                  {clipping ? '🎬 Capturing...' : '🎬 Clip Now'}
                </button>
              </div>
            </div>

            {notice && (
              <div
                role="status"
                style={{
                  display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px',
                  margin: '0 0 16px', padding: '12px 16px', borderRadius: '10px', fontSize: '14px',
                  background: notice.kind === 'error' ? 'rgba(239,68,68,0.12)' : notice.kind === 'quota' ? 'rgba(245,158,11,0.12)' : 'rgba(16,185,129,0.12)',
                  border: `1px solid ${notice.kind === 'error' ? 'rgba(239,68,68,0.4)' : notice.kind === 'quota' ? 'rgba(245,158,11,0.4)' : 'rgba(16,185,129,0.4)'}`,
                  color: '#e2e8f0',
                }}
              >
                <span>{notice.text}</span>
                <span style={{ display: 'flex', gap: '10px', alignItems: 'center' }}>
                  {notice.kind === 'quota' && (
                    <a href="/settings?tab=billing" style={{ color: '#fbbf24', fontWeight: 600, whiteSpace: 'nowrap' }}>See plans →</a>
                  )}
                  <button
                    onClick={() => setNotice(null)}
                    aria-label="Dismiss"
                    style={{ background: 'none', border: 'none', color: '#94a3b8', cursor: 'pointer', fontSize: '16px' }}
                  >×</button>
                </span>
              </div>
            )}

            {/* Stats Grid - Creates width for U shape */}
            <div className={styles.statsGrid}>
              <div className={styles.statCard}>
                <div className={styles.statLabel}>STATUS</div>
                <div className={styles.statValue}>
                  {youtube?.connected && youtube?.is_live ? (
                    <><span className={styles.liveDot}></span>LIVE</>
                  ) : youtube?.connected && youtube?.needs_reauth ? (
                    <a href="/settings?tab=connections" style={{ color: '#f59e0b', fontSize: '15px' }}>Reconnect YouTube</a>
                  ) : youtube?.connected ? (
                    <span style={{ color: '#94a3b8' }}>Offline</span>
                  ) : (
                    <a href="/settings?tab=connections" style={{ color: '#00d4ff', fontSize: '15px' }}>Connect YouTube</a>
                  )}
                </div>
              </div>
              <div className={styles.statCard}>
                <div className={styles.statLabel}>VIEWERS</div>
                <div className={styles.statValue}>{momentStatus?.active_viewers !== undefined ? momentStatus.active_viewers : '—'}</div>
              </div>
              <div className={styles.statCard}>
                <div className={styles.statLabel}>MOMENTS</div>
                <div className={styles.statValue}>{clips.filter(c => c.requestedBy === 'ai').length}</div>
              </div>
              <div className={styles.statCard}>
                <div className={styles.statLabel}>CLIPS GENERATED</div>
                <div className={styles.statValue}>{clips.length}</div>
              </div>
            </div>

            {/* Clips Section */}
            <section className={styles.section}>
              <div className={styles.sectionHeader}>
                <h2>Auto-Generated Clips</h2>
                <div className={styles.filterTabs}>
                  <button className={`${styles.filterBtn} ${styles.active}`}>All</button>
                  <button className={styles.filterBtn}>Published</button>
                  <button className={styles.filterBtn}>Processing</button>
                </div>
              </div>

              <div className={styles.clipsList}>
                {clips.length === 0 ? (
                  <div className={styles.empty}>
                    <Video size={48} />
                    <p>No clips generated yet</p>
                    <span>Clips appear here as moments are detected during your stream</span>
                  </div>
                ) : (
                  clips.map((clip) => (
                    <div key={clip.id} className={styles.clipCard}>
                      <div className={styles.clipLeft}>
                        <div className={styles.clipIcon}>
                          <Video size={24} />
                        </div>
                        <div className={styles.clipInfo}>
                          <h3>{clip.title}</h3>
                          <p>{clip.description}</p>
                          <div className={styles.clipMeta}>
                            <span>{clip.duration}</span>
                            <span>👁️ {clip.views}</span>
                            <span>{clip.timestamp}</span>
                          </div>
                        </div>
                      </div>
                      <div className={styles.clipRight}>
                        {clip.status === 'published' && (
                          <span className={styles.publishedBadge}>✓ Published</span>
                        )}
                        {clip.status === 'processing' && (
                          <div className={styles.processingBadge}>Processing...</div>
                        )}
                        <button className={styles.moreBtn}>
                          <MoreVertical size={18} />
                        </button>
                      </div>
                    </div>
                  ))
                )}
              </div>
            </section>
          </div>

          {/* Right Panel - Completes the U shape */}
          <aside className={styles.rightPanel}>
            {momentStatus && (
              <div className={styles.card}>
                <h3>Moment Detection</h3>
                <div className={styles.stat}>
                  <span>Chat Velocity</span>
                  <strong>{(momentStatus.chat_velocity || 0).toFixed(1)} msg/s</strong>
                </div>
                <div className={styles.stat}>
                  <span>Audio Peak</span>
                  <strong>{(momentStatus.audio_peak || 0).toFixed(2)}</strong>
                </div>
                <div className={styles.stat}>
                  <span>Last Moment</span>
                  <strong>{momentStatus.time_since_last_moment == null ? 'None yet' : `${humanizeSeconds(momentStatus.time_since_last_moment)} ago`}</strong>
                </div>
              </div>
            )}

            <div className={styles.card}>
              <h3>Quick Stats</h3>
              <div className={styles.stat}>
                <span>Avg Clip Length</span>
                <strong>{avgClipLength}</strong>
              </div>
              <div className={styles.stat}>
                <span>Clips This Month</span>
                <strong>
                  {usage ? (usage.plan.unlimited ? `${usage.clips_used}` : `${usage.clips_used} / ${usage.plan.monthly_clips}`) : '—'}
                </strong>
              </div>
              <div className={styles.stat}>
                <span>Plan</span>
                <strong>
                  <a href="/settings?tab=billing" style={{ color: 'inherit' }}>{usage ? usage.plan.name : '—'}</a>
                </strong>
              </div>
            </div>

            <div className={styles.card}>
              <h3>Activity</h3>
              {activity.length === 0 ? (
                <div className={styles.activity}>
                  <span className={styles.dot}></span>
                  <div>
                    <p>No activity yet</p>
                    <small>Go live with the agent running</small>
                  </div>
                </div>
              ) : activity.map((item) => (
                <div className={styles.activity} key={item.key}>
                  <span className={styles.dot}></span>
                  <div>
                    <p>{item.label}</p>
                    <small>{item.when}</small>
                  </div>
                </div>
              ))}
            </div>
          </aside>
        </div>
      </div>
    </div>
  );
}
