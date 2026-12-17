import type { NextConfig } from "next";

// `standalone` bundles a minimal server for the Docker image (see web/Dockerfile).
// NEXT_PUBLIC_API_URL is inlined at build time; it defaults to http://localhost:8000 (lib/api.ts).
const nextConfig: NextConfig = {
  output: "standalone",
  reactStrictMode: true,
  poweredByHeader: false,
};

export default nextConfig;
