const isDev = process.env.NODE_ENV !== "production";

// Origin of a cross-origin API (NEXT_PUBLIC_API_URL; empty in production = same origin).
function apiOrigin() {
  try {
    return process.env.NEXT_PUBLIC_API_URL ? new URL(process.env.NEXT_PUBLIC_API_URL).origin : "";
  } catch {
    return "";
  }
}

// Report-Only on purpose: it logs violations to the browser console without blocking anything.
// Switch the header name to "Content-Security-Policy" once the pages below have been exercised
// (incl. in the APK WebView) with no violations. Notes on the choices:
// - script-src needs 'unsafe-inline': Next.js emits inline bootstrap scripts, and layout.tsx injects
//   the storage/theme script and JSON-LD. A nonce would force every page to render dynamically.
//   ('unsafe-eval' is dev-only: React/webpack dev tooling.)
// - media-src/img-src allow any https host: Quran audio URLs come from the backend and span several
//   CDNs (cdn.islamic.network, everyayah.com, qurancdn, way2quran...), and reciters change.
// - fonts are self-hosted by next/font at build time; the embed route's WASM runs server-side.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob: https:",
  "media-src 'self' data: blob: https:",
  "font-src 'self' data:",
  `connect-src 'self' ${apiOrigin()}${isDev ? " ws://localhost:* http://localhost:*" : ""}`.trim(),
  "worker-src 'self' blob:",
  "manifest-src 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'self'",
].join("; ");

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Short commit id baked in at build time, so an error report says which deploy it came from.
  env: { NEXT_PUBLIC_BUILD_SHA: (process.env.VERCEL_GIT_COMMIT_SHA || "dev").slice(0, 7) },
  // Keep @xenova/transformers as a Node.js external — don't bundle ONNX/WASM through Turbopack
  serverExternalPackages: ["@huggingface/transformers", "onnxruntime-web"],
  // Acknowledge Turbopack (Next.js 16 default); no custom rules needed since
  // serverExternalPackages already excludes the package from bundling.
  turbopack: {},
  async redirects() {
    return [{ source: "/dhikr", destination: "/adhkar", permanent: true }];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "SAMEORIGIN" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          // Mic is needed by khutba/recite, geolocation by prayer times — same origin only.
          { key: "Permissions-Policy", value: "camera=(), microphone=(self), geolocation=(self)" },
          { key: "Strict-Transport-Security", value: "max-age=63072000; includeSubDomains" },
          { key: "Content-Security-Policy-Report-Only", value: csp },
        ],
      },
      {
        // Static datasets (question library, learn-quran course) — cache for an
        // hour, serve stale while revalidating so navigations stay instant.
        source: "/data/:path*",
        headers: [
          { key: "Cache-Control", value: "public, max-age=3600, stale-while-revalidate=86400" },
        ],
      },
    ];
  },
};

module.exports = nextConfig;
