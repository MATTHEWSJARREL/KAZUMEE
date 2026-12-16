import { useCallback, useEffect, useState } from 'react';
import { apiFetch } from '@/lib/apiClient';
import styles from './launchPanels.module.css';

function formatDate(iso) {
  if (!iso) return null;
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

/**
 * Plan & Billing — Free / Creator $9 / Pro $19 via Lemon Squeezy hosted checkout.
 * Reads ?billing=success after returning from checkout.
 */
export default function BillingPanel({ initialResult }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [busyTier, setBusyTier] = useState(null);
  const [justPaid, setJustPaid] = useState(initialResult?.billing === 'success');

  const load = useCallback(async () => {
    try {
      const res = await apiFetch('/api/billing');
      if (!res.ok) throw new Error(`status ${res.status}`);
      setData(await res.json());
      setError(null);
    } catch (err) {
      console.error('Failed to load billing', err);
      setError('Couldn’t load your plan. Refresh to try again.');
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // After checkout, the webhook can land a few seconds after the redirect — poll briefly.
  useEffect(() => {
    if (!justPaid) return undefined;
    let tries = 0;
    const id = setInterval(async () => {
      tries += 1;
      await load();
      if (tries >= 10) clearInterval(id);
    }, 3000);
    return () => clearInterval(id);
  }, [justPaid, load]);

  useEffect(() => {
    if (justPaid && data && data.current_tier !== 'free') setJustPaid('confirmed');
  }, [justPaid, data]);

  const choose = async (tier) => {
    setBusyTier(tier);
    try {
      const res = await apiFetch('/api/billing/checkout', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tier }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok || !body.url) throw new Error(body.detail || 'Couldn’t start checkout');
      window.location.assign(body.url);
    } catch (err) {
      setError(err.message);
      setBusyTier(null);
    }
  };

  if (!data) {
    return (
      <div className={styles.panel}>
        <h2>Plan &amp; Billing</h2>
        {error ? <div className={`${styles.banner} ${styles.bannerErr}`}>{error}</div> : <p className={styles.lead}>Loading your plan…</p>}
      </div>
    );
  }

  const { usage, subscription, plans, current_tier: currentTier, configured } = data;
  const limit = usage.plan.monthly_clips;
  const pct = usage.plan.unlimited ? 0 : Math.min(100, Math.round((usage.clips_used / Math.max(limit, 1)) * 100));
  const isPaid = currentTier !== 'free';

  return (
    <div className={styles.panel}>
      <h2>Plan &amp; Billing</h2>
      <p className={styles.lead}>Every plan clips autonomously. Paid plans raise your monthly clip allowance.</p>

      {justPaid === 'confirmed' && (
        <div className={`${styles.banner} ${styles.bannerOk}`}>Payment received — you’re on {usage.plan.name} now. Thank you! 🎉</div>
      )}
      {justPaid === true && (
        <div className={`${styles.banner} ${styles.bannerWarn}`}>Confirming your payment with Lemon Squeezy… this usually takes a few seconds.</div>
      )}
      {error && <div className={`${styles.banner} ${styles.bannerErr}`}>{error}</div>}
      {usage.limit_reached && (
        <div className={`${styles.banner} ${styles.bannerWarn}`}>
          You’ve used all {limit} clips this month, so auto-clipping is paused. Upgrade to keep clipping — it resumes instantly.
        </div>
      )}

      <div className={styles.card}>
        <div className={styles.row}>
          <div>
            <p className={styles.title}>{usage.plan.name} plan</p>
            <p className={styles.sub}>
              {usage.plan.unlimited
                ? `${usage.clips_used} clips this month · unlimited`
                : `${usage.clips_used} of ${limit} clips used this month`}
            </p>
          </div>
          {isPaid && subscription.portal_url && (
            <a className={`${styles.btn} ${styles.btnGhost}`} href={subscription.portal_url} target="_blank" rel="noreferrer">
              Manage subscription
            </a>
          )}
        </div>
        {!usage.plan.unlimited && (
          <div className={styles.usageBar} aria-label={`${pct}% of monthly clips used`}>
            <div className={`${styles.usageFill} ${pct >= 85 ? styles.usageFillWarn : ''}`} style={{ width: `${pct}%` }} />
          </div>
        )}
        {isPaid && (
          <p className={styles.muted}>
            {subscription.will_cancel
              ? `Cancelled — you keep ${usage.plan.name} until ${formatDate(subscription.ends_at) || 'the end of this billing period'}.`
              : subscription.renews_at
                ? `Renews ${formatDate(subscription.renews_at)}.`
                : null}
            {subscription.status === 'past_due' && ' Your last payment failed — update your card in Manage subscription.'}
          </p>
        )}
      </div>

      <div className={styles.plans}>
        {plans.map((plan) => {
          const current = plan.tier === currentTier;
          const featured = plan.tier === 'creator';
          return (
            <div key={plan.tier} className={`${styles.plan} ${current ? styles.planCurrent : ''} ${featured && !current ? styles.planFeatured : ''}`}>
              {featured && !current && <span className={styles.planBadge}>MOST POPULAR</span>}
              <p className={styles.planName}>{plan.name}</p>
              <p className={styles.planPrice}>
                ${plan.price_usd}
                <span>{plan.price_usd ? ' / month' : ' forever'}</span>
              </p>
              <ul className={styles.features}>
                {plan.features.map((f) => <li key={f}>{f}</li>)}
              </ul>
              {current ? (
                <button className={`${styles.btn} ${styles.btnGhost}`} disabled>Current plan</button>
              ) : plan.tier === 'free' ? (
                isPaid && subscription.portal_url ? (
                  <a className={`${styles.btn} ${styles.btnGhost}`} href={subscription.portal_url} target="_blank" rel="noreferrer" style={{ textAlign: 'center' }}>
                    Downgrade in portal
                  </a>
                ) : null
              ) : (
                <button
                  className={`${styles.btn} ${styles.btnPrimary}`}
                  onClick={() => choose(plan.tier)}
                  disabled={!configured || busyTier !== null}
                >
                  {busyTier === plan.tier ? 'Opening checkout…' : isPaid ? `Switch to ${plan.name}` : `Upgrade to ${plan.name}`}
                </button>
              )}
            </div>
          );
        })}
      </div>

      <p className={styles.muted}>
        Payments are handled securely by Lemon Squeezy (cards, PayPal and local methods; taxes included). Cancel anytime.
        {!configured && ' Checkout isn’t switched on for this server yet.'}
      </p>
    </div>
  );
}
