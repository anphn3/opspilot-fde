import type { Metadata } from "next";
import type { ReactNode } from "react";

import { TopNav } from "@/components/TopNav";
import { SessionProvider } from "@/lib/session";

import "./globals.css";

export const metadata: Metadata = {
  title: "OpsPilot - Ops & Observability",
  description: "Live agent console, HITL approvals, trace waterfall and eval benchmarks for the OpsPilot agent platform.",
};

// Applied before paint so a stored theme choice never flashes the other theme.
const THEME_BOOT = `try{var t=localStorage.getItem("opspilot.theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}`;

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_BOOT }} />
      </head>
      <body className="min-h-screen">
        <SessionProvider>
          <TopNav />
          <main className="mx-auto max-w-[1500px] px-4 py-5">{children}</main>
        </SessionProvider>
      </body>
    </html>
  );
}
