import { type NextRequest, NextResponse } from "next/server";

export function proxy(request: NextRequest) {
  const apiInternalUrl = (
    process.env.API_INTERNAL_URL || "http://127.0.0.1:8000"
  ).replace(/\/+$/, "");
  const suffix =
    request.nextUrl.pathname.replace(/^\/api\/backend/, "") || "/";
  const target = new URL(`${apiInternalUrl}${suffix}${request.nextUrl.search}`);
  return NextResponse.rewrite(target);
}

export const config = {
  matcher: ["/api/backend/:path*"],
};
