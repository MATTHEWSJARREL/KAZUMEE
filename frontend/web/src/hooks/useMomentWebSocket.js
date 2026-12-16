import { useEffect, useRef, useState } from 'react';
import { getAuthToken, wsBase } from '@/lib/apiClient';

/**
 * Real-time dashboard updates over an AUTHENTICATED WebSocket.
 *
 * The backend only sends events for the signed-in streamer:
 *   moment_update  – a hype moment fired
 *   clip_created   – a clip finished uploading (live refresh, no reload needed)
 *   quota_reached  – monthly clip allowance used up
 *
 * Callbacks are held in refs so re-renders never tear down the socket.
 */
export function useMomentWebSocket(onMomentDetected, onStatusUpdate, onEvent) {
  const wsRef = useRef(null);
  const [isConnected, setIsConnected] = useState(false);
  const reconnectTimeoutRef = useRef(null);
  const heartbeatIntervalRef = useRef(null);
  const reconnectAttemptsRef = useRef(0);
  const closedByUsRef = useRef(false);

  const momentRef = useRef(onMomentDetected);
  const statusRef = useRef(onStatusUpdate);
  const eventRef = useRef(onEvent);
  momentRef.current = onMomentDetected;
  statusRef.current = onStatusUpdate;
  eventRef.current = onEvent;

  useEffect(() => {
    closedByUsRef.current = false;

    const connect = () => {
      const token = getAuthToken();
      if (!token) return; // not signed in — nothing to connect to

      try {
        const url = `${wsBase}/api/moments/ws/updates?token=${encodeURIComponent(token)}`;
        const ws = new WebSocket(url);
        wsRef.current = ws;

        ws.onopen = () => {
          setIsConnected(true);
          reconnectAttemptsRef.current = 0;
          if (heartbeatIntervalRef.current) clearInterval(heartbeatIntervalRef.current);
          heartbeatIntervalRef.current = setInterval(() => {
            if (ws.readyState === WebSocket.OPEN) ws.send('ping');
          }, 25000);
        };

        ws.onmessage = (event) => {
          let message;
          try {
            message = JSON.parse(event.data);
          } catch {
            return;
          }
          switch (message.type) {
            case 'moment_update':
              momentRef.current?.(message.data);
              eventRef.current?.(message);
              break;
            case 'status_update':
              statusRef.current?.(message.data);
              break;
            case 'clip_created':
            case 'quota_reached':
              eventRef.current?.(message);
              break;
            default:
              break; // connection_established / heartbeat / pong
          }
        };

        ws.onerror = () => setIsConnected(false);

        ws.onclose = (evt) => {
          setIsConnected(false);
          if (heartbeatIntervalRef.current) clearInterval(heartbeatIntervalRef.current);
          if (closedByUsRef.current) return;
          // 1008 = auth rejected; retrying with the same token won't help.
          if (evt?.code === 1008) return;
          const attempt = reconnectAttemptsRef.current;
          const delay = Math.min(1000 * 2 ** attempt, 30000);
          reconnectAttemptsRef.current = attempt + 1;
          reconnectTimeoutRef.current = setTimeout(connect, delay);
        };
      } catch (err) {
        console.error('Failed to create WebSocket:', err);
        setIsConnected(false);
      }
    };

    connect();

    return () => {
      closedByUsRef.current = true;
      if (wsRef.current) wsRef.current.close();
      if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current);
      if (heartbeatIntervalRef.current) clearInterval(heartbeatIntervalRef.current);
    };
  }, []);

  return { isConnected, ws: wsRef.current };
}
