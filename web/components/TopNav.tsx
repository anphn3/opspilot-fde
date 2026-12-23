"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { API_URL } from "@/lib/api";
import { humanize } from "@/lib/format";
import { useSession } from "@/lib/session";

import { Icon, Spinner } from "./Icon";
import { Button, Notice, controlClass } from "./ui";

const LINKS = [
  { href: "/console", label: "Live console" },
  { href: "/approvals", label: "HITL inbox" },
  { href: "/traces", label: "Traces & cost" },
  { href: "/simulator", label: "Policy simulator" },
  { href: "/evals", label: "Evals & routing" },
];

type Theme = "system" | "light" | "dark";
const THEME_KEY = "opspilot.theme";

function applyTheme(theme: Theme) {
  const root = document.documentElement;
  if (theme === "system") delete root.dataset.theme;
  else root.dataset.theme = theme;
}

function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>("system");
  useEffect(() => {
    const stored = window.localStorage.getItem(THEME_KEY);
    if (stored === "light" || stored === "dark") setTheme(stored);
  }, []);
  const next: Record<Theme, Theme> = { system: "light", light: "dark", dark: "system" };
  const icon = theme === "light" ? "sun" : theme === "dark" ? "moon" : "monitor";
  return (
    <button
      type="button"
      className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-ink-2 transition-colors hover:bg-subtle hover:text-ink"
      title={`Theme: ${theme} (click for ${next[theme]})`}
      aria-label={`Theme: ${theme}. Switch to ${next[theme]}.`}
      onClick={() => {
        const value = next[theme];
        setTheme(value);
        applyTheme(value);
        if (value === "system") window.localStorage.removeItem(THEME_KEY);
        else window.localStorage.setItem(THEME_KEY, value);
      }}
    >
      <Icon name={icon} size={15} />
    </button>
  );
}

/** The app icon (app/icon.svg) in ink: the same mark in the tab and in the header. */
function BrandMark() {
  return (
    <svg width="20" height="20" viewBox="0 0 32 32" aria-hidden="true" focusable="false">
      <rect width="32" height="32" rx="7" fill="currentColor" />
      <path d="M17.5 5 8 18h7l-1 9 9.5-13h-7l1-9z" fill="var(--page)" />
    </svg>
  );
}

function PersonaSwitcher() {
  const { catalog, session, signIn, signingIn, tenant } = useSession();
  const tenants = catalog?.tenants ?? [];
  const users = tenant?.users ?? [];
  const ready = catalog !== null;
  return (
    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2 sm:flex-none">
      <span className="hidden text-meta text-ink-2 2xl:inline" aria-hidden="true">
        Acting as
      </span>
      <label className="sr-only" htmlFor="tenant-select">
        Tenant
      </label>
      <select
        id="tenant-select"
        className={`${controlClass} w-full min-w-0 truncate text-meta sm:w-60 min-[90rem]:w-68`}
        value={session?.tenantId ?? ""}
        disabled={!ready || signingIn}
        onChange={(event) => {
          const next = tenants.find((t) => t.tenant_id === event.target.value);
          const first = next?.users[0];
          if (next && first) void signIn(next.tenant_id, first.user_id).catch(() => undefined);
        }}
      >
        {!session && <option value="">{ready ? "Tenant..." : "Loading tenants..."}</option>}
        {tenants.map((t) => (
          <option key={t.tenant_id} value={t.tenant_id}>
            {t.display_name}
          </option>
        ))}
      </select>
      <label className="sr-only" htmlFor="persona-select">
        Persona
      </label>
      <select
        id="persona-select"
        className={`${controlClass} w-full min-w-0 truncate text-meta sm:w-60 min-[90rem]:w-68`}
        value={session?.userId ?? ""}
        disabled={signingIn || !tenant}
        onChange={(event) => {
          if (tenant) void signIn(tenant.tenant_id, event.target.value).catch(() => undefined);
        }}
      >
        {!session && <option value="">{ready ? "Persona..." : "Loading personas..."}</option>}
        {users.map((u) => (
          <option key={u.user_id} value={u.user_id}>
            {u.display_name} - {humanize(u.role)}
          </option>
        ))}
      </select>
      {/* Reserved so the header does not shift while a token is issued. */}
      <span className="hidden w-4 text-ink-2 sm:inline-flex" aria-hidden={!signingIn}>
        {signingIn ? <Spinner size={14} /> : null}
      </span>
    </div>
  );
}

export function TopNav() {
  const pathname = usePathname();
  const { catalog, catalogError, catalogLoading, reloadCatalog, authError, retrySignIn, signingIn } = useSession();
  // On a narrow screen the links scroll sideways: keep the current page's link in view, without scrolling the page.
  const nav = useRef<HTMLElement>(null);
  useEffect(() => {
    const row = nav.current;
    const current = row?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!row || !current || row.scrollWidth <= row.clientWidth) return;
    row.scrollTo({ left: current.offsetLeft + current.offsetWidth / 2 - row.clientWidth / 2 });
  }, [pathname]);
  return (
    <>
      <header className="border-b border-line bg-page lg:sticky lg:top-0 lg:z-30">
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center gap-x-6 px-4 sm:px-6">
          <Link href="/console" className="flex h-13 items-center gap-2 text-sm font-semibold text-ink">
            <BrandMark />
            OpsPilot
          </Link>
          <nav ref={nav} aria-label="Main" className="relative -mx-4 flex w-[calc(100%+2rem)] gap-5 overflow-x-auto px-4 sm:mx-0 sm:w-auto sm:px-0">
            {LINKS.map((link) => {
              const active = pathname === link.href || pathname.startsWith(`${link.href}/`);
              return (
                <Link
                  key={link.href}
                  href={link.href}
                  aria-current={active ? "page" : undefined}
                  className={`relative flex h-11 shrink-0 items-center text-sm transition-colors sm:h-13 ${
                    active ? "text-ink after:absolute after:inset-x-0 after:-bottom-px after:h-0.5 after:bg-ink" : "text-ink-2 hover:text-ink"
                  }`}
                >
                  {link.label}
                </Link>
              );
            })}
          </nav>
          <div className="flex w-full items-center gap-3 py-2 sm:ml-auto sm:w-auto">
            <PersonaSwitcher />
            {catalog && (
              <span className="hidden text-meta text-ink-2 min-[87.5rem]:inline" title="LLM provider (LLM_PROVIDER, MOCK_LLM_BEHAVIOR)">
                LLM: {catalog.llm_provider}
                {catalog.mock_llm_behavior && catalog.mock_llm_behavior !== "faithful" ? ` (${catalog.mock_llm_behavior})` : ""}
              </span>
            )}
            <ThemeToggle />
          </div>
        </div>
      </header>
      {catalogError && (
        <div className="mx-auto max-w-[1600px] px-4 pt-4 sm:px-6">
          <Notice
            tone="critical"
            title="The dashboard cannot load its persona catalog"
            actions={
              <Button size="sm" onClick={reloadCatalog} disabled={catalogLoading}>
                {catalogLoading ? <Spinner size={12} /> : <Icon name="refresh" size={12} />} {catalogLoading ? "Retrying" : "Retry"}
              </Button>
            }
          >
            {catalogError.status === 404
              ? `The API at ${API_URL} has dev auth disabled, so it serves no personas. Run it with ENABLE_DEV_AUTH=true (the default outside production).`
              : catalogError.message}
          </Notice>
        </div>
      )}
      {authError && !catalogError && (
        <div className="mx-auto max-w-[1600px] px-4 pt-4 sm:px-6">
          <Notice
            tone="critical"
            title="Could not sign in as that persona"
            actions={
              retrySignIn ? (
                <Button size="sm" onClick={retrySignIn} disabled={signingIn}>
                  {signingIn ? <Spinner size={12} /> : <Icon name="refresh" size={12} />} {signingIn ? "Retrying" : "Retry"}
                </Button>
              ) : undefined
            }
          >
            {authError.message}
          </Notice>
        </div>
      )}
    </>
  );
}
