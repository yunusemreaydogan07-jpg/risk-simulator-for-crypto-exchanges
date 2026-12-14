import type { NextRequest } from "next/server";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: NextRequest): Promise<Response> {
  const apiInternalUrl = (
    process.env.API_INTERNAL_URL || "http://127.0.0.1:8000"
  ).replace(/\/+$/, "");
  const upstreamUrl = `${apiInternalUrl}/stream${request.nextUrl.search}`;

  const headers = new Headers();
  headers.set("Accept", "text/event-stream");
  const lastEventId = request.headers.get("last-event-id");
  if (lastEventId) {
    headers.set("Last-Event-ID", lastEventId);
  }

  try {
    const upstream = await fetch(upstreamUrl, {
      method: "GET",
      cache: "no-store",
      headers,
      signal: request.signal,
    });

    if (!upstream.ok || !upstream.body) {
      const detail = await upstream.text().catch(() => "");
      return Response.json(
        {
          error: "upstream_sse_error",
          status: upstream.status,
          detail: detail.slice(0, 300) || upstream.statusText,
        },
        { status: 502 },
      );
    }

    return new Response(upstream.body, {
      status: upstream.status,
      headers: {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        Connection: "keep-alive",
        "X-Accel-Buffering": "no",
      },
    });
  } catch (err) {
    if (request.signal.aborted) {
      return new Response(null, { status: 499 });
    }
    const message = err instanceof Error ? err.message : "Stream proxy connection failed";
    return Response.json(
      {
        error: "upstream_unreachable",
        detail: message,
      },
      { status: 502 },
    );
  }
}
