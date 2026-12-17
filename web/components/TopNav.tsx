"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";

import { API_URL } from "@/lib/api";
import { humanize } from "@/lib/format";
import { useSession } from "@/lib/session";

import { Icon, Spinner } from "./Icon";
import { Callout, Chip, inputClass } from "./ui";

const LINKS = [
  { href: "/console", label: "Live console" },
  { href: "/approvals", label: "HITL inbox" },
  { href: "/traces", label: "Traces & cost" },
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
      className="rounded-lg border border-line p-1.5 text-ink-2 hover:bg-surface-2 hover:text-ink"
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

function PersonaSwitcher() {
  const { catalog, session, signIn, signingIn, tenant, user } = useSession();
  if (!catalog) return null;
  const tenants = catalog.tenants;
  const users = tenant?.users ?? [];
  return (
    <div className="flex items-center gap-2">
      <label className="sr-only" htmlFor="tenant-select">
        Tenant
      </label>
      <select
        id="tenant-select"
        className={`${inputClass} w-44 py-1 text-xs`}
        value={session?.tenantId ?? ""}
        disabled={signingIn}
        onChange={(event) => {
          const next = tenants.find((t) => t.tenant_id === event.target.value);
          const first = next?.users[0];
          if (next && first) void signIn(next.tenant_id, first.user_id).catch(() => undefined);
        }}
      >
        {!session && <option value="">Tenant...</option>}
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
        className={`${inputClass} w-56 py-1 text-xs`}
        value={session?.userId ?? ""}
        disabled={signingIn || !tenant}
        onChange={(event) => {
          if (tenant) void signIn(tenant.tenant_id, event.target.value).catch(() => undefined);
        }}
      >
        {!session && <option value="">Persona...</option>}
        {users.map((u) => (
          <option key={u.user_id} value={u.user_id}>
            {u.display_name} - {humanize(u.role)}
          </option>
        ))}
      </select>
      {signingIn && (
        <span className="text-ink-2">
          <Spinner size={14} />
        </span>
      )}
      {user && (
        <span className="hidden items-center gap-1 xl:flex" title={user.role_description || user.role}>
          <Chip title="Clearance">{user.clearance}</Chip>
          {user.permissions.map((p) => (
            <Chip key={p} title="Permission">
              {p}
            </Chip>
          ))}
        </span>
      )}
    </div>
  );
}

export function TopNav() {
  const pathname = usePathname();
  const { catalog, catalogError, reloadCatalog, authError } = useSession();
  return (
    <>
      <header className="sticky top-0 z-30 border-b border-line bg-surface/95 backdrop-blur">
        <div className="mx-auto flex max-w-[1500px] flex-wrap items-center gap-x-6 gap-y-2 px-4 py-2.5">
          <Link href="/console" className="flex items-center gap-2 text-ink">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-accent text-white">
              <Icon name="bolt" size={15} />
            </span>
            <span className="text-sm font-semibold">OpsPilot</span>
            <span className="hidden text-xs text-ink-2 md:inline">Ops &amp; Observability</span>
          </Link>
          <nav className="flex items-center gap-1" aria-label="Main">
            {LINKS.map((link) => {
              const active = pathname === link.href || pathname.startsWith(`${link.href}/`);
              return (
                <Link
                  key={link.href}
                  href={link.href}
                  aria-current={active ? "page" : undefined}
                  className={`rounded-lg px-2.5 py-1.5 text-sm ${active ? "bg-accent-wash font-medium text-ink" : "text-ink-2 hover:bg-surface-2 hover:text-ink"}`}
                >
                  {link.label}
                </Link>
              );
            })}
          </nav>
          <div className="ml-auto flex items-center gap-2">
            <PersonaSwitcher />
            {catalog && (
              <span className="hidden lg:inline">
                <Chip title="LLM provider">
                  {catalog.llm_provider}
                  {catalog.mock_llm_behavior ? `:${catalog.mock_llm_behavior}` : ""}
                </Chip>
              </span>
            )}
            <ThemeToggle />
          </div>
        </div>
      </header>
      {catalogError && (
        <div className="mx-auto max-w-[1500px] px-4 pt-4">
          <Callout tone="critical" title="The dashboard cannot load its persona catalog">
            {catalogError.status === 404
              ? "The API at " + API_URL + " has dev auth disabled, so it serves no personas. Run it with ENABLE_DEV_AUTH=true (the default outside production)."
              : catalogError.message}{" "}
            <button type="button" className="font-medium text-accent-ink underline" onClick={reloadCatalog}>
              Retry
            </button>
          </Callout>
        </div>
      )}
      {authError && !catalogError && (
        <div className="mx-auto max-w-[1500px] px-4 pt-4">
          <Callout tone="critical" title="Could not sign in as that persona">
            {authError.message}
          </Callout>
        </div>
      )}
    </>
  );
}
