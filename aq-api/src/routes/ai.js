/* ai.js - /api/v1/ai : "bring your own AI key" (connected providers and which AI does which task).

   What:  GET    /ai                          providers (+ connected/last4/status/serverKey) and tasks (+ ready)
          PUT    /ai/keys/:provider  {key}    test via the worker, then save encrypted   (heavy rate limit)
          POST   /ai/keys/:provider/test      re-test the saved key                      (heavy rate limit)
          DELETE /ai/keys/:provider           forget the key (204)
          PUT    /ai/tasks/:task  {provider}  choose the provider for a task (null = default)
   Safety: keys only travel in request bodies (never URLs) and are never sent back (only last4).
   How it fits: mounted in routes/index.js; the logic lives in services/ai-keys-service.js.
   Read next: services/ai-keys-service.js */
import { Router } from "express";

export function aiRoutes(ai, heavyLimiter) {
  const router = Router();
  // Responses here describe a user's credentials: never let anything cache them.
  router.use("/ai", (_req, res, next) => { res.set("Cache-Control", "no-store"); next(); });

  router.get("/ai", async (req, res) => {
    res.json(await ai.overview(req.user));
  });

  router.put("/ai/keys/:provider", heavyLimiter, async (req, res) => {
    res.json(await ai.saveKey(req.user, req.params.provider, req.body));
  });

  router.post("/ai/keys/:provider/test", heavyLimiter, async (req, res) => {
    res.json(await ai.retestKey(req.user, req.params.provider));
  });

  router.delete("/ai/keys/:provider", (req, res) => {
    ai.deleteKey(req.user, req.params.provider);
    res.status(204).end();
  });

  router.put("/ai/tasks/:task", async (req, res) => {
    res.json(await ai.setTaskProvider(req.user, req.params.task, req.body));
  });

  return router;
}
