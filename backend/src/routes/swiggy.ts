import { Router } from 'express';
import { z } from 'zod';
import { requireAuth, type AuthedRequest } from '../middleware/auth.js';
import { aiClient, AiServiceError } from '../services/aiClient.js';
import { ApiError } from '../middleware/errorHandler.js';

/**
 * Swiggy (official Builders Club MCP): connect a user's own Swiggy account and use search, carts, orders and tracking.
 * The OAuth callback is public (Swiggy's sign-in page redirects the browser here); everything else needs the AURA
 * session, and the user id always comes from the session, never from the request body. Ordering and payment tools
 * are blocked in the AI service.
 */
export const swiggyRouter = Router();

const bad = (e: z.ZodError) => new ApiError(400, e.issues.map((i) => `${i.path.join('.')}: ${i.message}`).join(', '));

function relay(err: unknown, res: import('express').Response, next: import('express').NextFunction) {
  if (err instanceof AiServiceError) {
    const m = /failed with (\d{3})/.exec(err.message);
    const code = m ? Number(m[1]) : 503;
    const status = [400, 401, 403, 429].includes(code) ? code : 503;
    return res.status(status).json({ error: status === 401 ? 'Swiggy is not connected.' : 'Swiggy is unavailable right now.' });
  }
  return next(err);
}

const esc = (s: string) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

swiggyRouter.get('/callback', async (req, res) => {
  const q = (k: string) => (typeof req.query[k] === 'string' ? (req.query[k] as string).slice(0, 2000) : '');
  let ok = false;
  let message = 'Swiggy sign-in did not finish. Please try again from AURA.';
  try {
    const r = await aiClient.swiggyCallback({ code: q('code'), state: q('state'), error: q('error') });
    ok = Boolean(r.ok);
    message = String(r.message ?? message);
  } catch {
    /* message above */
  }
  res
    .status(ok ? 200 : 400)
    .type('html')
    .send(
      `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">` +
        `<title>AURA × Swiggy</title><body style="font-family:system-ui;background:#0b1220;color:#e6edf7;` +
        `display:grid;place-items:center;min-height:100vh;margin:0;padding:16px;text-align:center">` +
        `<div><h2>${ok ? 'Swiggy connected' : 'Not connected'}</h2><p>${esc(message)}</p></div></body>`,
    );
});

swiggyRouter.get('/status', requireAuth, async (req: AuthedRequest, res, next) => {
  try {
    res.json(await aiClient.swiggyGet('/ai/swiggy/status', { userId: req.userId! }));
  } catch (err) {
    relay(err, res, next);
  }
});

swiggyRouter.post('/connect', requireAuth, async (req: AuthedRequest, res, next) => {
  try {
    res.json(await aiClient.swiggyPost('/ai/swiggy/connect', { userId: req.userId! }));
  } catch (err) {
    relay(err, res, next);
  }
});

swiggyRouter.post('/disconnect', requireAuth, async (req: AuthedRequest, res, next) => {
  try {
    res.json(await aiClient.swiggyPost('/ai/swiggy/disconnect', { userId: req.userId! }));
  } catch (err) {
    relay(err, res, next);
  }
});

const searchSchema = z.object({ query: z.string().min(1).max(200) });

for (const kind of ['food', 'instamart'] as const) {
  swiggyRouter.post(`/${kind}/search`, requireAuth, async (req: AuthedRequest, res, next) => {
    const parsed = searchSchema.safeParse(req.body);
    if (!parsed.success) return next(bad(parsed.error));
    try {
      res.json(await aiClient.swiggyPost(`/ai/swiggy/${kind}/search`, { userId: req.userId!, ...parsed.data }));
    } catch (err) {
      relay(err, res, next);
    }
  });
  swiggyRouter.get(`/${kind}/cart`, requireAuth, async (req: AuthedRequest, res, next) => {
    try {
      res.json(await aiClient.swiggyGet(`/ai/swiggy/${kind}/cart`, { userId: req.userId! }));
    } catch (err) {
      relay(err, res, next);
    }
  });
}

const cartSchema = z.object({
  items: z
    .array(z.object({ spinId: z.string().min(1).max(80), skuId: z.string().min(1).max(80), quantity: z.number().int().min(0).max(50) }))
    .min(1)
    .max(30),
  replace: z.boolean().default(false),
});

swiggyRouter.post('/instamart/cart', requireAuth, async (req: AuthedRequest, res, next) => {
  const parsed = cartSchema.safeParse(req.body);
  if (!parsed.success) return next(bad(parsed.error));
  try {
    res.json(await aiClient.swiggyPost('/ai/swiggy/instamart/cart', { userId: req.userId!, ...parsed.data }));
  } catch (err) {
    relay(err, res, next);
  }
});

swiggyRouter.get('/orders', requireAuth, async (req: AuthedRequest, res, next) => {
  const kind = req.query.kind === 'instamart' ? 'instamart' : 'food';
  try {
    res.json(await aiClient.swiggyGet('/ai/swiggy/orders', { userId: req.userId!, kind, activeOnly: String(req.query.activeOnly === 'true') }));
  } catch (err) {
    relay(err, res, next);
  }
});
