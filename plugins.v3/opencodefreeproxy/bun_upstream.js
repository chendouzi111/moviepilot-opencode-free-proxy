// Tiny Bun helper that performs the actual OpenCode Zen fetch.
// Zen's free tier rejects requests whose TLS fingerprint is not Bun/OpenCode's
// (Python urllib/curl get 429 FreeUsageLimitError even with identical headers).
// The Python relay talks to this helper on localhost; the helper holds no logic
// beyond forwarding one JSON request and streaming the upstream response back.
const port = Number(process.env.OPENCODE_BUN_PORT || "8789");
const upstream = process.env.OPENCODE_UPSTREAM
  || "https://opencode.ai/inference/openai/v1/chat/completions";

const server = Bun.serve({
  hostname: "127.0.0.1",
  port,
  idleTimeout: 255,
  async fetch(req) {
    const url = new URL(req.url);
    if (url.pathname === "/healthz") {
      return Response.json({ ok: true, service: "bun-upstream-helper" });
    }
    if (req.method !== "POST" || url.pathname !== "/fetch") {
      return new Response("not found", { status: 404 });
    }
    let payload;
    try {
      payload = await req.json();
    } catch (e) {
      return Response.json({ error: { message: "bad json: " + e } }, { status: 400 });
    }
    const headers = payload.headers && typeof payload.headers === "object" ? payload.headers : {};
    const body = typeof payload.body === "string" ? payload.body : JSON.stringify(payload.body || {});
    try {
      const r = await fetch(payload.url || upstream, {
        method: "POST",
        headers,
        body,
      });
      const out = new Headers();
      out.set("Content-Type", r.headers.get("content-type") || "text/event-stream");
      if (r.status !== 200) {
        const text = await r.text();
        out.set("Content-Length", String(new TextEncoder().encode(text).length));
        return new Response(text, { status: r.status, headers: out });
      }
      return new Response(r.body, { status: r.status, headers: out });
    } catch (e) {
      return Response.json({ error: { message: "bun upstream failed: " + String(e) } }, { status: 502 });
    }
  },
});

console.log("bun upstream helper listening on 127.0.0.1:" + server.port);
