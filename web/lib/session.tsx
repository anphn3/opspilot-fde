"use client";

// The operator "is" one persona at a time: a tenant user with a dev token from POST /api/v1/auth/token.
// Switching persona re-issues the token, so every page sees exactly what that user's role allows.

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { ApiError, apiFetch, apiRequest, readJson } from "./api";
import { phrase } from "./format";
import type { Catalog, CatalogTenant, CatalogUser, Principal, TokenResponse } from "./types";

const STORAGE_KEY = "opspilot.session.v1";
const REFRESH_MARGIN_MS = 60_000;

export interface Session {
  tenantId: string;
  userId: string;
  token: string;
  principal: Principal;
  expiresAt: number;
}

interface CallInit {
  method?: "GET" | "POST";
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

/** loading: catalog or token on its way; ready: signed in; failed: the catalog or the sign-in failed (see TopNav). */
export type SessionStatus = "loading" | "ready" | "failed";

interface SessionContextValue {
  catalog: Catalog | null;
  catalogError: ApiError | null;
  catalogLoading: boolean;
  reloadCatalog: () => void;
  session: Session | null;
  sessionStatus: SessionStatus;
  signingIn: boolean;
  authError: ApiError | null;
  signIn: (tenantId: string, userId: string) => Promise<Session>;
  /** Repeats the last sign-in attempt (null before the first one). */
  retrySignIn: (() => void) | null;
  call: <T>(path: string, init?: CallInit) => Promise<T>;
  /** Like `call`, but hands over the response itself: event streams and file downloads. */
  request: (path: string, init?: CallInit) => Promise<Response>;
  tenant: CatalogTenant | null;
  user: CatalogUser | null;
  can: (permission: string) => boolean;
}

const SessionContext = createContext<SessionContextValue | null>(null);

function readStored(): Session | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as Session) : null;
  } catch {
    return null;
  }
}

function store(session: Session): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } catch {
    // storage may be unavailable (private mode); the session still lives in memory
  }
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [catalogError, setCatalogError] = useState<ApiError | null>(null);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogVersion, setCatalogVersion] = useState(0);
  const [session, setSession] = useState<Session | null>(null);
  const [signingIn, setSigningIn] = useState(false);
  const [authError, setAuthError] = useState<ApiError | null>(null);
  const [lastAttempt, setLastAttempt] = useState<{ tenantId: string; userId: string } | null>(null);
  const sessionRef = useRef<Session | null>(null);

  const signIn = useCallback(async (tenantId: string, userId: string): Promise<Session> => {
    setSigningIn(true);
    setAuthError(null);
    setLastAttempt({ tenantId, userId });
    try {
      const issued = await apiFetch<TokenResponse>("/api/v1/auth/token", {
        body: { tenant_id: tenantId, user_id: userId },
      });
      const next: Session = {
        tenantId,
        userId,
        token: issued.access_token,
        principal: issued.principal,
        expiresAt: Date.now() + issued.expires_in * 1000,
      };
      sessionRef.current = next;
      setSession(next);
      store(next);
      return next;
    } catch (error) {
      const failure = error instanceof ApiError ? error : new ApiError(0, "client_error", String(error));
      setAuthError(failure);
      throw failure;
    } finally {
      setSigningIn(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    setCatalogLoading(true);
    apiFetch<Catalog>("/api/v1/dev/catalog")
      .then((loaded) => {
        if (cancelled) return;
        setCatalog(loaded);
        setCatalogError(null);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setCatalogError(error instanceof ApiError ? error : new ApiError(0, "client_error", String(error)));
      })
      .finally(() => {
        if (!cancelled) setCatalogLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [catalogVersion]);

  // Restore the last persona (or start as the first preset's requester) once the catalog is known.
  useEffect(() => {
    if (!catalog || sessionRef.current) return;
    const stored = readStored();
    const known = (tenantId: string, userId: string) =>
      catalog.tenants.some((t) => t.tenant_id === tenantId && t.users.some((u) => u.user_id === userId));
    if (stored && known(stored.tenantId, stored.userId)) {
      if (stored.expiresAt - Date.now() > REFRESH_MARGIN_MS) {
        sessionRef.current = stored;
        setSession(stored);
        return;
      }
      void signIn(stored.tenantId, stored.userId).catch(() => undefined);
      return;
    }
    const preset = catalog.scenarios[0];
    const firstTenant = catalog.tenants[0];
    const tenantId = preset?.tenant_id ?? firstTenant?.tenant_id;
    const userId = preset?.user_id ?? firstTenant?.users[0]?.user_id;
    if (tenantId && userId) void signIn(tenantId, userId).catch(() => undefined);
  }, [catalog, signIn]);

  const request = useCallback(
    async (path: string, init: CallInit = {}): Promise<Response> => {
      let current = sessionRef.current;
      if (!current) throw new ApiError(401, "unauthenticated", "Pick a persona first.");
      if (current.expiresAt - Date.now() < REFRESH_MARGIN_MS) {
        current = await signIn(current.tenantId, current.userId);
      }
      try {
        return await apiRequest(path, { ...init, token: current.token });
      } catch (error) {
        // A token minted before an API restart with a new AUTH_SECRET: re-issue once and retry.
        if (error instanceof ApiError && error.status === 401) {
          const renewed = await signIn(current.tenantId, current.userId);
          return apiRequest(path, { ...init, token: renewed.token });
        }
        throw error;
      }
    },
    [signIn],
  );
  const call = useCallback(
    async <T,>(path: string, init: CallInit = {}): Promise<T> => readJson<T>(await request(path, init)),
    [request],
  );

  const tenant = useMemo(
    () => catalog?.tenants.find((t) => t.tenant_id === session?.tenantId) ?? null,
    [catalog, session?.tenantId],
  );
  const user = useMemo(
    () => tenant?.users.find((u) => u.user_id === session?.userId) ?? null,
    [tenant, session?.userId],
  );
  const can = useCallback(
    (permission: string) => Boolean(session?.principal.permissions.includes(permission)),
    [session],
  );

  const retrySignIn = useMemo(
    () => (lastAttempt ? () => void signIn(lastAttempt.tenantId, lastAttempt.userId).catch(() => undefined) : null),
    [lastAttempt, signIn],
  );
  const sessionStatus: SessionStatus = session
    ? "ready"
    : catalogError || (authError && !signingIn)
      ? "failed"
      : "loading";

  const value = useMemo<SessionContextValue>(
    () => ({
      catalog,
      catalogError,
      catalogLoading,
      reloadCatalog: () => setCatalogVersion((v) => v + 1),
      session,
      sessionStatus,
      signingIn,
      authError,
      signIn,
      retrySignIn,
      call,
      request,
      tenant,
      user,
      can,
    }),
    [catalog, catalogError, catalogLoading, session, sessionStatus, signingIn, authError, signIn, retrySignIn, call, request, tenant, user, can],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession must be used inside <SessionProvider>");
  return value;
}

export function displayName(catalog: Catalog | null, tenantId: string, userId: string | null): string {
  if (!userId) return "";
  const user = catalog?.tenants.find((t) => t.tenant_id === tenantId)?.users.find((u) => u.user_id === userId);
  return user ? `${user.display_name} (${phrase(user.role)})` : userId;
}
