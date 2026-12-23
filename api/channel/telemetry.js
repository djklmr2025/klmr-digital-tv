/**
 * KLMR OFFICIAL CHANNEL HD - Playback & Error Telemetry Endpoint (Roku v1.1.3 / Web / APK)
 * Non-blocking event intake logged to Vercel Runtime Logs for audience and error tracking.
 */
module.exports = async (req, res) => {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, User-Agent');
  res.setHeader('Content-Type', 'application/json; charset=utf-8');

  if (req.method === 'OPTIONS') {
    res.status(204).end();
    return;
  }

  if (req.method !== 'POST') {
    res.status(405).json({ ok: false, error: 'Method not allowed' });
    return;
  }

  let body = req.body;
  if (typeof body === 'string') {
    try {
      body = JSON.parse(body);
    } catch {
      body = {};
    }
  } else if (!body || typeof body !== 'object') {
    body = {};
  }

  const country = req.headers['x-vercel-ip-country'] || null;
  const entry = {
    ts: new Date().toISOString(),
    event: String(body.event || 'unknown').slice(0, 40),
    trackId: body.trackId ? String(body.trackId).slice(0, 80) : null,
    title: body.title ? String(body.title).slice(0, 140) : null,
    device: String(body.device || 'unknown').slice(0, 40),
    appVersion: body.appVersion ? String(body.appVersion).slice(0, 24) : null,
    watchedSec: typeof body.watchedSec === 'number' ? Math.round(body.watchedSec) : null,
    errorCode: body.errorCode !== undefined && body.errorCode !== null ? String(body.errorCode).slice(0, 40) : null,
    errorMsg: body.errorMsg ? String(body.errorMsg).slice(0, 200) : null,
    country
  };

  console.log('[KLMR_TELEMETRY]', JSON.stringify(entry));
  res.status(200).json({ ok: true });
};
