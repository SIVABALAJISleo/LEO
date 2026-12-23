/**
 * Shared CORS allowlist, security headers, and constant-time equality helper
 * for Supabase Edge Functions.
 */

const DEFAULT_DEV_ORIGINS = [
  "http://localhost:3000",
  "http://localhost:5173",
  "http://localhost:8080",
  "http://127.0.0.1:5173",
];

export const SECURITY_HEADERS: Record<string, string> = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Strict-Transport-Security": "max-age=31536000; includeSubDomains; preload",
};

export function getAllowedOrigins(): string[] {
  const configured = (Deno.env.get("ALLOWED_ORIGINS") || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  if (configured.length > 0) return configured;
  return DEFAULT_DEV_ORIGINS;
}

export function buildCorsHeaders(
  req: Request,
  extraAllowHeaders = "",
  allowMethods = "GET, POST, OPTIONS",
): Record<string, string> {
  const origin = req.headers.get("Origin") || "";
  const allowed = getAllowedOrigins();
  const baseHeaders = [
    "authorization",
    "x-client-info",
    "apikey",
    "content-type",
    ...extraAllowHeaders
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean),
  ].join(", ");

  const headers: Record<string, string> = {
    ...SECURITY_HEADERS,
    "Access-Control-Allow-Headers": baseHeaders,
    "Access-Control-Allow-Methods": allowMethods,
    Vary: "Origin",
  };

  if (origin && allowed.includes(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
  }
  return headers;
}

export function timingSafeEqual(a: string, b: string): boolean {
  const encoder = new TextEncoder();
  const aBytes = encoder.encode(a);
  const bBytes = encoder.encode(b);
  const maxLen = Math.max(aBytes.length, bBytes.length);
  let diff = aBytes.length ^ bBytes.length;
  for (let i = 0; i < maxLen; i++) {
    diff |= (aBytes[i] ?? 0) ^ (bBytes[i] ?? 0);
  }
  return diff === 0;
}
