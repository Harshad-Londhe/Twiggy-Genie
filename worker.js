import page from "./index.html";

const backend = "https://twiggy-genie-do4g.onrender.com";

function failure(status, detail) {
  return Response.json({ detail }, { status, headers: { "Cache-Control": "no-store" } });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/" && ["GET", "HEAD"].includes(request.method)) {
      return new Response(request.method === "HEAD" ? null : page, {
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache" },
      });
    }
    if (!url.pathname.startsWith("/api/") &&
        !["/mcp", "/health", "/docs", "/openapi.json"].includes(url.pathname))
      return failure(404, "Unknown endpoint.");

    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin)
      return failure(403, "Untrusted origin.");

    // Keep the destination fixed. Do not forward browser cookies or the Worker Host.
    const headers = new Headers();
    for (const name of ["Accept", "Authorization", "Content-Type", "MCP-Protocol-Version",
                        "Mcp-Session-Id", "Last-Event-ID"]) {
      if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    }
    if (origin) headers.set("Origin", backend);
    try {
      const response = await fetch(backend + url.pathname + url.search, {
        method: request.method,
        headers,
        body: request.body,
        redirect: "manual",
        cache: "no-store",
      });
      if (response.status >= 500 || (response.status >= 300 && response.status < 400))
        return failure(503, "Genie is temporarily unavailable. Please retry in a minute.");
      // Pass NDJSON chat, SSE tracking and MCP replies through without buffering.
      return response;
    } catch {
      return failure(502, "Could not reach Genie. Please retry in a minute.");
    }
  },
};
