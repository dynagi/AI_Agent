import { Router } from 'express';
import { z } from 'zod';
import { requireAuth } from '../middleware/auth.js';
import { aiClient, AiServiceError } from '../services/aiClient.js';
import { ApiError } from '../middleware/errorHandler.js';

/**
 * YouTube video search for the phone ("play X on YouTube"): the AI service ranks YouTube Data API results and returns
 * the exact video to open. The API key lives only on the AI service. On 503 the phone searches inside the YouTube app.
 */
export const youtubeRouter = Router();

const searchSchema = z.object({
  query: z.string().min(1).max(200),
  latest: z.boolean().default(false),
});

youtubeRouter.post('/search', requireAuth, async (req, res, next) => {
  const parsed = searchSchema.safeParse(req.body);
  if (!parsed.success) {
    return next(new ApiError(400, parsed.error.issues.map((i) => `${i.path.join('.')}: ${i.message}`).join(', ')));
  }
  try {
    res.json(await aiClient.youtubeSearch(parsed.data));
  } catch (err) {
    if (err instanceof AiServiceError) return res.status(503).json({ error: 'YouTube search is temporarily unavailable.' });
    next(err);
  }
});
