// Thin fetch wrapper for the FastAPI engine. In dev, Vite proxies /api to
// uvicorn (see vite.config.js); in production, serve the built app behind the
// same origin as the API.
export class ApiError extends Error {
  constructor(path, status) {
    super(`${path} -> HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
  }
}

export async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { "content-type": "application/json" },
    ...opts,
    body: opts.body != null ? JSON.stringify(opts.body) : undefined,
  });
  if (!r.ok) throw new ApiError(path, r.status);
  return r.json();
}

// Must match ENCOUNTER_PAGE_MAX on the server: a shorter page is the last one.
export const ENCOUNTER_PAGE_SIZE = 50;

export async function listEncounters(opts = {}, request = api) {
  const seen = new Map();
  for (let offset = 0; ; offset += ENCOUNTER_PAGE_SIZE) {
    const page = await request(
      offset ? `/api/encounters?limit=${ENCOUNTER_PAGE_SIZE}&offset=${offset}` : "/api/encounters",
      opts,
    );
    if (!Array.isArray(page)) return page;
    for (const entry of page) if (!seen.has(entry?.id)) seen.set(entry?.id, entry);
    if (page.length < ENCOUNTER_PAGE_SIZE) return [...seen.values()];
  }
}
